"""Tests for evidence-gated substitute adjudication, blocking credentials, basis invalidation, and retry idempotency."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from braze_alloy_query.alloy_sqlite_db import AlloyLedgerStorage
from braze_alloy_query.cadmium_ban_gate import BrazingContext
from braze_alloy_query.pipeline import BrazeQueryPipeline
from braze_alloy_query.server import create_server
from braze_alloy_query.substitute_adjudicator import (
    EvidencePolicy,
    RecommendationRecord,
    RecommendationStatus,
    SubstituteRecommendationLedger,
)

ROOT = Path(__file__).resolve().parents[1]

VAC_SS_GAP06 = {
    "vacuum_brazing": True,
    "rohs_required": True,
    "aviation_spec": True,
    "base_metal": "stainless_steel",
    "joint_gap_mm": 0.06,
}
CD_FULL_QUERY = "45银低熔 HL302 Ag45Cu15Zn16Cd24 618℃"
CD_NAME_QUERY = "45银低熔 HL302"


def ctx(**overrides: object) -> BrazingContext:
    params = dict(VAC_SS_GAP06)
    params.update(overrides)
    return BrazingContext(**params)  # type: ignore[arg-type]


class TestEvidencePolicy(unittest.TestCase):
    def test_defaults_and_partial_override(self) -> None:
        policy = EvidencePolicy.from_dict({"min_evidence_score": 0.8})
        self.assertEqual(policy.min_evidence_score, 0.8)
        self.assertEqual(policy.max_liquidus_delta_c, 120.0)
        self.assertAlmostEqual(sum(policy.weights.values()), 1.0, places=9)
        self.assertAlmostEqual(sum(policy.thermal_weights.values()), 1.0, places=9)
        self.assertIn("ROHS_CADMIUM_EXCEEDED", policy.hard_block_reason_codes)

    def test_invalid_weights_rejected(self) -> None:
        with self.assertRaises(ValueError):
            EvidencePolicy.from_dict({"weights": {"thermal": 0.0, "gap": 0.0, "compliance": 0.0}})

    def test_policy_serializes_thresholds(self) -> None:
        doc = EvidencePolicy.from_dict({}).to_dict()
        self.assertEqual(doc["policy_version"], "substitute-evidence-2026.1")
        self.assertGreater(doc["min_evidence_score"], 0.0)


class TestSubstituteAdjudicationPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.pipe = BrazeQueryPipeline(db_path=":memory:")

    def tearDown(self) -> None:
        self.pipe.close()

    def _adjudicate(self, query: str, operator: str = "OP-TEST", context: BrazingContext | None = None) -> dict[str, object]:
        result = self.pipe.process_query(query, operator_id=operator, context=context or ctx())
        return result  # type: ignore[return-value]

    def test_cadmium_legacy_recommends_thermally_close_compliant_bag18(self) -> None:
        result = self._adjudicate(CD_FULL_QUERY, operator="OP-SUB-01")
        adj = result["substitute_adjudication"]
        self.assertTrue(adj["triggered"])
        self.assertEqual(adj["verdict"], "RECOMMEND_SUBSTITUTE")
        self.assertEqual(adj["reason_code"], "SUBSTITUTE_EVIDENCE_SUFFICIENT")
        self.assertEqual(adj["source"]["alloy_id"], "BAg-1")  # type: ignore[index]

        substitutes = adj["substitutes"]  # type: ignore[index]
        self.assertTrue(substitutes)
        self.assertEqual(substitutes[0]["alloy_id"], "BAg-18")  # type: ignore[index]
        self.assertEqual(substitutes[0]["rank"], 1)  # type: ignore[index]
        for item in substitutes:
            self.assertEqual(item["gate_outcome"], "ALLOW")  # type: ignore[index]
            self.assertGreaterEqual(item["evidence_score"], adj["policy"]["min_evidence_score"])  # type: ignore[index]
            self.assertNotIn(item["alloy_id"], {"BAg-1", "BAg-7"})  # type: ignore[index]

        sub_ids = {item["alloy_id"] for item in substitutes}  # type: ignore[index]
        self.assertFalse({"BAg-1", "BAg-7"} & sub_ids)
        # Blocked grades carry zero mass in the compliant-only pool.
        self.assertNotIn("BAg-1", adj["compliant_probabilities"])  # type: ignore[index]
        self.assertNotIn("BAg-7", adj["compliant_probabilities"])  # type: ignore[index]
        pool_sum = sum(adj["compliant_probabilities"].values())  # type: ignore[index]
        self.assertAlmostEqual(pool_sum, 1.0, delta=1e-5)
        top = substitutes[0]
        self.assertGreater(top["probability"], top["global_probability"])  # type: ignore[index]
        # Thermal evidence is the dominant declared dimension and is recorded transparently.
        thermal = top["evidence"]["thermal"]  # type: ignore[index]
        self.assertLessEqual(thermal["liquidus_delta_c"], adj["policy"]["max_liquidus_delta_c"])  # type: ignore[index]
        self.assertGreaterEqual(thermal["score"], adj["policy"]["min_thermal_score"])  # type: ignore[index]

        # Blocking credential for the cadmium source matches the top-level gate voucher.
        credential = adj["source"]["blocking_credential"]  # type: ignore[index]
        self.assertEqual(credential["alloy_id"], "BAg-1")
        self.assertEqual(credential["ban_class"], "CADMIUM")
        self.assertTrue(str(credential["block_voucher_id"]).startswith("BLK-BAg-1-"))
        self.assertEqual(credential["block_voucher_id"], result["gate_decision"]["block_voucher_id"])
        voucher_ids = {c["block_voucher_id"] for c in adj["blocking_credentials"]}  # type: ignore[index]
        self.assertIn(credential["block_voucher_id"], voucher_ids)
        # The vacuum-prohibited high-zinc BAg-7 also leaves a credential.
        zinc_cred = next(c for c in adj["blocking_credentials"] if c["alloy_id"] == "BAg-7")  # type: ignore[index]
        self.assertEqual(zinc_cred["ban_class"], "VACUUM_PROHIBITED_ZINC")
        self.assertTrue(zinc_cred["block_voucher_id"])

        receipt_detail = result["audit_receipt"]["payload"]["detail"]
        self.assertEqual(receipt_detail["substitute_verdict"], "RECOMMEND_SUBSTITUTE")
        self.assertIn(credential["block_voucher_id"], receipt_detail["blocking_voucher_ids"])
        self.assertTrue(self.pipe.audit_journal.verify_chain().valid)

        record = self.pipe.get_substitute_recommendation(adj["recommendation_id"])  # type: ignore[index]
        self.assertIsNotNone(record)
        self.assertEqual(record["status"], RecommendationStatus.ACTIVE.value)
        self.assertEqual(record["source_alloy_id"], "BAg-1")

    def test_name_only_legacy_grade_uses_catalog_thermal_window(self) -> None:
        result = self._adjudicate(CD_NAME_QUERY, operator="OP-SUB-02")
        adj = result["substitute_adjudication"]
        self.assertEqual(adj["verdict"], "RECOMMEND_SUBSTITUTE")
        self.assertEqual(adj["source"]["alloy_id"], "BAg-1")  # type: ignore[index]
        self.assertEqual(adj["substitutes"][0]["alloy_id"], "BAg-18")  # type: ignore[index]
        thermal = adj["substitutes"][0]["evidence"]["thermal"]  # type: ignore[index]
        self.assertEqual(thermal["source_liquidus_c"], 618.0)
        self.assertEqual(thermal["candidate_liquidus_c"], 718.0)
        self.assertEqual(thermal["liquidus_delta_c"], 100.0)

    def test_precise_old_grade_graph_edge_cannot_fabricate_substitute_credibility(self) -> None:
        # A dictionary update adds a high-weight alias edge from the banned grade to a
        # thermally distant compliant flagship alloy. Name-match precision must not count
        # as substitute evidence.
        pub = self.pipe.publish_canary_edition(
            expected_version=1,
            canary_percent=100,
            notes="Adversarial legacy->BAg-8 edge",
            extra_edges=[{"src": "HL302", "dst": "BAg-8", "weight": 0.99}],
        )
        self.assertEqual(pub["active_version"], 2)

        result = self._adjudicate(CD_NAME_QUERY, operator="OP-SUB-03")
        adj = result["substitute_adjudication"]
        self.assertEqual(adj["verdict"], "RECOMMEND_SUBSTITUTE")
        self.assertEqual(adj["substitutes"][0]["alloy_id"], "BAg-18")  # type: ignore[index]
        bag8 = next(c for c in adj["evaluated_candidates"] if c["alloy_id"] == "BAg-8")  # type: ignore[index]
        self.assertFalse(bag8["qualified"])
        self.assertTrue(any("THERMAL" in reason for reason in bag8["disqualify_reasons"]))
        # The response still reports the blocked legacy source as the compliance decision.
        self.assertEqual(result["gate_decision"]["outcome"], "BLOCK")
        self.assertEqual(result["gate_decision"]["alloy_id"], "BAg-1")

    def test_excessive_gap_triggers_reject_with_blocking_credential(self) -> None:
        result = self._adjudicate(CD_NAME_QUERY, operator="OP-SUB-04", context=ctx(joint_gap_mm=0.30))
        adj = result["substitute_adjudication"]
        self.assertEqual(adj["verdict"], "REJECT")
        self.assertEqual(adj["reason_code"], "CLEARANCE_COMPATIBLE_SUBSTITUTE_UNAVAILABLE")
        self.assertEqual(adj["substitutes"], [])
        self.assertEqual(adj["recommendations"], [])
        self.assertTrue(adj["evidence_gaps"])
        self.assertIsNotNone(adj["source"]["blocking_credential"]["block_voucher_id"])  # type: ignore[index]
        record = self.pipe.get_substitute_recommendation(adj["recommendation_id"])  # type: ignore[index]
        self.assertEqual(record["verdict"], "REJECT")
        self.assertEqual(record["status"], "ACTIVE")

    def test_tight_gap_thermal_evidence_insufficient_rejects(self) -> None:
        result = self._adjudicate(
            CD_NAME_QUERY,
            operator="OP-SUB-04B",
            context=ctx(base_metal="titanium", joint_gap_mm=0.04),
        )
        adj = result["substitute_adjudication"]
        self.assertEqual(adj["verdict"], "REJECT")
        self.assertEqual(adj["substitutes"], [])

    def test_vacuum_prohibited_zinc_grade_is_adjudicated_with_credential(self) -> None:
        query = "56银无镉焊料 HL309 Ag56Cu22Zn17Sn5 618-652℃"
        result = self._adjudicate(
            query,
            operator="OP-SUB-03",
            context=ctx(aviation_spec=False, base_metal="copper", joint_gap_mm=0.07),
        )
        adj = result["substitute_adjudication"]
        self.assertEqual(adj["verdict"], "RECOMMEND_SUBSTITUTE")
        self.assertEqual(adj["source"]["alloy_id"], "BAg-7")  # type: ignore[index]
        self.assertEqual(adj["source"]["blocking_credential"]["ban_class"], "VACUUM_PROHIBITED_ZINC")  # type: ignore[index]
        self.assertEqual(adj["substitutes"][0]["alloy_id"], "BAg-18")  # type: ignore[index]
        self.assertNotIn("BAg-7", {s["alloy_id"] for s in adj["substitutes"]})  # type: ignore[index]

    def test_compliant_eutectic_query_is_not_triggered(self) -> None:
        query = "🔥​ＢＡｇ－８　银铜共晶72 1434℉ 间隙0.05mm"
        result = self._adjudicate(
            query,
            operator="OP-SUB-05",
            context=ctx(joint_gap_mm=0.05),
        )
        adj = result["substitute_adjudication"]
        self.assertFalse(adj["triggered"])
        self.assertEqual(adj["verdict"], "NOT_TRIGGERED")
        self.assertIsNone(adj["source"])
        self.assertEqual(adj["blocking_credentials"], [])
        self.assertEqual(result["calibration"]["top_label"], "BAg-8")
        self.assertEqual(result["gate_decision"]["outcome"], "ALLOW")

    def test_publish_and_rollback_immediately_invalidate_old_recommendations(self) -> None:
        r1 = self._adjudicate(CD_FULL_QUERY, operator="OP-INV")
        rec_id = r1["substitute_adjudication"]["recommendation_id"]
        self.assertEqual(self.pipe.get_substitute_recommendation(rec_id)["status"], "ACTIVE")

        pub = self.pipe.publish_canary_edition(
            expected_version=1,
            canary_percent=100,
            notes="Dictionary rule update",
        )
        self.assertEqual(pub["invalidated_recommendation_count"], 1)
        old = self.pipe.get_substitute_recommendation(rec_id)
        self.assertEqual(old["status"], RecommendationStatus.INVALIDATED.value)
        self.assertIn("EDITION_RULES_UPDATED", old["invalidation_reason"])
        self.assertEqual(self.pipe.list_substitute_records(status="ACTIVE"), [])

        # A fresh query under the new dictionary produces a new active ruling + receipt.
        r2 = self._adjudicate(CD_FULL_QUERY, operator="OP-INV")
        self.assertFalse(r2["idempotent_replay"])
        self.assertEqual(r2["substitute_adjudication"]["record_status"], "ACTIVE")
        self.assertNotEqual(r2["substitute_adjudication"]["recommendation_id"], rec_id)

        rb = self.pipe.rollback_edition(target_version=1, expected_version=2, notes="Rollback rules")
        self.assertGreaterEqual(rb["invalidated_recommendation_count"], 1)
        records = self.pipe.list_substitute_records()
        self.assertTrue(records)
        self.assertTrue(all(r["status"] == RecommendationStatus.INVALIDATED.value for r in records))

    def test_same_query_retry_reuses_receipt_and_keeps_chain_append_only(self) -> None:
        r1 = self._adjudicate(CD_FULL_QUERY, operator="OP-RETRY")
        r2 = self._adjudicate(CD_FULL_QUERY, operator="OP-RETRY")
        self.assertFalse(r1["idempotent_replay"])
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(r2["audit_receipt"]["seq_no"], r1["audit_receipt"]["seq_no"])
        self.assertEqual(r2["audit_receipt"]["receipt_id"], r1["audit_receipt"]["receipt_id"])
        self.assertEqual(
            r2["substitute_adjudication"]["recommendation_id"],
            r1["substitute_adjudication"]["recommendation_id"],
        )
        self.assertEqual(len(self.pipe.audit_journal.list_receipts()), 1)
        self.assertTrue(self.pipe.audit_journal.verify_chain().valid)

        k1 = self.pipe.process_query(
            CD_NAME_QUERY, operator_id="OP-KEY", context=ctx(), idempotency_key="attempt-key-1"
        )
        k2 = self.pipe.process_query(
            CD_NAME_QUERY, operator_id="OP-KEY", context=ctx(), idempotency_key="attempt-key-1"
        )
        k3 = self.pipe.process_query(
            CD_NAME_QUERY, operator_id="OP-KEY", context=ctx(), idempotency_key="attempt-key-2"
        )
        self.assertEqual(k1["audit_receipt"]["receipt_id"], k2["audit_receipt"]["receipt_id"])
        self.assertTrue(k2["idempotent_replay"])
        self.assertNotEqual(k1["audit_receipt"]["receipt_id"], k3["audit_receipt"]["receipt_id"])
        self.assertEqual(len(self.pipe.audit_journal.list_receipts()), 3)

    def test_implicit_retry_dedupe_survives_pipeline_reopen_with_file_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "persist.sqlite"
            pipe1 = BrazeQueryPipeline(db_path=db_path)
            try:
                first = pipe1.process_query(CD_NAME_QUERY, operator_id="OP-PERSIST", context=ctx())
                first_seq = first["audit_receipt"]["seq_no"]
            finally:
                pipe1.close()

            pipe2 = BrazeQueryPipeline(db_path=db_path)
            try:
                retry = pipe2.process_query(CD_NAME_QUERY, operator_id="OP-PERSIST", context=ctx())
                self.assertTrue(retry["idempotent_replay"])
                self.assertEqual(retry["audit_receipt"]["seq_no"], first_seq)
                self.assertEqual(len(pipe2.audit_journal.list_receipts()), 1)
            finally:
                pipe2.close()

    def test_sample_adjudication_cases_file(self) -> None:
        cases = json.loads((ROOT / "sample_data" / "substitute_adjudication_cases.json").read_text(encoding="utf-8"))
        for case in cases:
            c = case["context"]
            context = BrazingContext(
                vacuum_brazing=c["vacuum_brazing"],
                rohs_required=c["rohs_required"],
                aviation_spec=c["aviation_spec"],
                base_metal=c["base_metal"],
                joint_gap_mm=c["joint_gap_mm"],
            )
            result = self.pipe.process_query(case["raw_query"], operator_id=case["operator_id"], context=context)
            adj = result["substitute_adjudication"]
            self.assertEqual(adj["verdict"], case["expected_verdict"], msg=case["case_id"])
            if case["expected_source"] is None:
                self.assertIsNone(adj["source"], msg=case["case_id"])
            else:
                self.assertEqual(adj["source"]["alloy_id"], case["expected_source"], msg=case["case_id"])
                self.assertEqual(
                    adj["source"]["blocking_credential"]["ban_class"],
                    case["expected_source_ban_class"],
                    msg=case["case_id"],
                )
            top = adj["substitutes"][0]["alloy_id"] if adj["substitutes"] else None
            self.assertEqual(top, case["expected_top_substitute"], msg=case["case_id"])
            present = {s["alloy_id"] for s in adj["substitutes"]}
            for forbidden in case["forbidden_substitute_ids"]:
                self.assertNotIn(forbidden, present, msg=case["case_id"])


class TestSubstituteRecommendationLedger(unittest.TestCase):
    def test_save_get_list_and_basis_invalidation(self) -> None:
        storage = AlloyLedgerStorage(":memory:")
        try:
            ledger = SubstituteRecommendationLedger(storage)
            record = RecommendationRecord(
                rec_id="SUB-TEST-001",
                query_digest="d" * 64,
                operator_id="OP-1",
                verdict="RECOMMEND_SUBSTITUTE",
                reason_code="SUBSTITUTE_EVIDENCE_SUFFICIENT",
                basis_config_hash="cfg-1",
                decision={"verdict": "RECOMMEND_SUBSTITUTE"},
                created_at="2026-12-08T00:00:00Z",
                source_alloy_id="BAg-1",
                status=RecommendationStatus.ACTIVE.value,
            )
            saved = ledger.save(record)
            self.assertEqual(saved.rec_id, "SUB-TEST-001")
            fetched = ledger.get("SUB-TEST-001")
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched.decision["verdict"], "RECOMMEND_SUBSTITUTE")
            self.assertEqual(len(ledger.list_records()), 1)

            invalidated = ledger.invalidate_by_config("cfg-2")
            self.assertEqual(invalidated, 1)
            self.assertEqual(ledger.get("SUB-TEST-001").status, RecommendationStatus.INVALIDATED.value)  # type: ignore[union-attr]
            self.assertEqual(ledger.list_records(status="ACTIVE"), [])
            self.assertEqual(len(ledger.list_records(status="INVALIDATED")), 1)
            # Second broadcast has no active rows to expire.
            self.assertEqual(ledger.invalidate_by_config("cfg-3"), 0)
            self.assertEqual(ledger.invalidation_count, 2)
        finally:
            storage.close()


class TestSubstituteHTTPEndpoints(unittest.TestCase):
    def test_http_retry_idempotency_and_substitutions_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            server = create_server(host="127.0.0.1", port=0, db_path=str(Path(tmpdir) / "sub_http.sqlite"))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                with urllib.request.urlopen(f"{base}/routes", timeout=5) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))["routes"]
                self.assertIn("/api/substitutions", [r["path"] for r in routes])

                body = json.dumps(
                    {
                        "query": CD_NAME_QUERY,
                        "operator_id": "OP-HTTP-RETRY",
                        "context": {"vacuum_brazing": True, "base_metal": "stainless_steel", "joint_gap_mm": 0.06},
                    }
                ).encode("utf-8")

                def post(payload: bytes = body, headers: dict[str, str] | None = None) -> dict[str, object]:
                    req = urllib.request.Request(
                        f"{base}/api/query/resolve",
                        data=payload,
                        headers={"Content-Type": "application/json", **(headers or {})},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                first = post()
                second = post()
                self.assertEqual(first["audit_receipt"]["seq_no"], 1)
                self.assertEqual(second["audit_receipt"]["receipt_id"], first["audit_receipt"]["receipt_id"])
                self.assertTrue(second["idempotent_replay"])
                self.assertEqual(
                    first["substitute_adjudication"]["substitutes"][0]["alloy_id"],  # type: ignore[index]
                    "BAg-18",
                )

                # Explicit Idempotency-Key header gives the same dedupe contract.
                keyed = post(
                    json.dumps({"query": CD_FULL_QUERY, "operator_id": "OP-HTTP-KEY"}).encode("utf-8"),
                    {"Idempotency-Key": "http-retry-token-001"},
                )
                keyed_retry = post(
                    json.dumps({"query": CD_FULL_QUERY, "operator_id": "OP-HTTP-KEY"}).encode("utf-8"),
                    {"Idempotency-Key": "http-retry-token-001"},
                )
                self.assertEqual(keyed["audit_receipt"]["receipt_id"], keyed_retry["audit_receipt"]["receipt_id"])
                self.assertTrue(keyed_retry["idempotent_replay"])

                with urllib.request.urlopen(f"{base}/api/substitutions", timeout=5) as resp:
                    subs = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(subs["count"], 2)
                self.assertTrue(all(r["status"] == "ACTIVE" for r in subs["records"]))

                with urllib.request.urlopen(f"{base}/api/journal/verify", timeout=5) as resp:
                    chain = json.loads(resp.read().decode("utf-8"))
                # Two distinct first-decision requests (implicit CD_NAME + keyed CD_FULL);
                # both retries reused their receipts.
                self.assertEqual(chain["total_entries"], 2)
                self.assertTrue(chain["valid"])

                bad_filter = urllib.request.Request(f"{base}/api/substitutions?status=BOGUS")
                with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                    urllib.request.urlopen(bad_filter, timeout=5)
                self.assertEqual(err_ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.pipeline.close()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
