"""Evidence-gated substitute adjudication for cadmium / vacuum-prohibited legacy grades.

Design invariants
-----------------
* Old-grade synonym / alias matching is **source identification only**: it proves which
  prohibited grade the shop query refers to and produces the blocking credential. It never
  contributes to substitute credibility.
* A substitute is recommended only when physical, process-relevant evidence is sufficient:
  melting-zone proximity to the source window, joint-clearance compatibility, and a
  non-blocking compliance gate under the active context.
* Blocked alloys are never scored as substitutes and are excluded from the compliant-only
  probability renormalization, so banned grades cannot absorb recommendation probability mass.
* The recommendation ledger is bound to ``config_hash`` and is invalidated wholesale by the
  edition hub on publish / rollback broadcasts.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone

from braze_alloy_query.alloy_score_cal import AlloyScoreCalService
from braze_alloy_query.alloy_sqlite_db import AlloyLedgerStorage
from braze_alloy_query.cadmium_ban_gate import BrazingContext, GateDecision, GateOutcome

from .contracts import (
    ADJUDICATION_SCHEMA,
    EvidencePolicy,
    RecommendationRecord,
    RecommendationStatus,
    REASON_CLEARANCE_UNAVAILABLE,
    REASON_EVIDENCE_INSUFFICIENT,
    REASON_EVIDENCE_SUFFICIENT,
    REASON_NO_COMPLIANT,
    REASON_NOT_TRIGGERED,
    REASON_THERMAL_INSUFFICIENT,
    SubstituteVerdict,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def digest_query(
    raw_query: str,
    operator_id: str,
    context: BrazingContext,
    config_hash: str,
) -> str:
    """Stable fingerprint of one query attempt under one dictionary generation."""
    canonical = json.dumps(
        {
            "raw_query": raw_query,
            "operator_id": operator_id,
            "context_key": context.context_key(),
            "config_hash": config_hash,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SubstituteAdjudicatorService:
    """Pure evidence scoring and verdict policy for legacy prohibited-grade queries."""

    def __init__(
        self,
        policy: dict[str, object] | EvidencePolicy | None = None,
        config_hash: str = "bootstrap",
    ) -> None:
        self._config_hash = config_hash
        if isinstance(policy, EvidencePolicy):
            self._policy = policy
        else:
            self._policy = EvidencePolicy.from_dict(policy)

    def reload_policy(self, policy: dict[str, object] | None, config_hash: str) -> None:
        self._policy = EvidencePolicy.from_dict(policy or {})
        self._config_hash = config_hash

    @property
    def policy(self) -> EvidencePolicy:
        return self._policy

    @property
    def config_hash(self) -> str:
        return self._config_hash

    # A catalog match at/above this score is a near-exact composition+thermal identity
    # (exact formula + matching liquidus scores ~4.0); weak similarity must not trigger.
    STRONG_CATALOG_IDENTITY_SCORE = 2.0

    def identify_source(
        self,
        alloys: list[dict[str, object]],
        gates: dict[str, GateDecision],
        graph_bonus: dict[str, float],
        catalog_scores: dict[str, float],
        probabilities: dict[str, float],
        primary_alloy_id: str | None = None,
    ) -> dict[str, object] | None:
        """Locate the hard-banned legacy grade the query actually points at.

        Identification is evidence-ordered:
        1. the calibrated primary subject, when the active gate hard-blocks it;
        2. a hard-blocked grade reached by the synonym rewrite beam (strong graph identity);
        3. a hard-blocked grade with near-exact composition/thermal catalog identity.
        Weak catalog similarity to unrelated blocked entries never triggers adjudication.
        """
        reason_set = set(self._policy.hard_block_reason_codes)

        def hard_gate(aid: str) -> GateDecision | None:
            gate = gates.get(aid)
            if gate is not None and gate.outcome == GateOutcome.BLOCK and gate.reason_code in reason_set:
                return gate
            return None

        def build(aid: str, gate: GateDecision, channels: list[str]) -> dict[str, object]:
            return {
                "alloy_id": aid,
                "identification_score": round(
                    float(graph_bonus.get(aid, 0.0))
                    + float(catalog_scores.get(aid, 0.0))
                    + 0.01 * float(probabilities.get(aid, 0.0)),
                    6,
                ),
                "calibrated_probability": round(float(probabilities.get(aid, 0.0)), 6),
                "match_channels": tuple(channels),
                "gate": gate,
            }

        if primary_alloy_id is not None:
            primary_id = str(primary_alloy_id)
            gate = hard_gate(primary_id)
            if gate is not None:
                channels = ["calibrated_primary_subject"]
                if float(graph_bonus.get(primary_id, 0.0)) > 0.0:
                    channels.append("synonym_graph_legacy_alias")
                if float(catalog_scores.get(primary_id, 0.0)) > 0.0:
                    channels.append("composition_thermal_catalog_match")
                return build(primary_id, gate, channels)

        graph_hits: list[tuple[float, float, str, GateDecision]] = []
        catalog_hits: list[tuple[float, str, GateDecision]] = []
        for alloy in alloys:
            aid = str(alloy["alloy_id"])
            gate = hard_gate(aid)
            if gate is None:
                continue
            graph_score = float(graph_bonus.get(aid, 0.0))
            catalog_score = float(catalog_scores.get(aid, 0.0))
            prob = float(probabilities.get(aid, 0.0))
            if graph_score > 0.0:
                graph_hits.append((graph_score + catalog_score, prob, aid, gate))
            if catalog_score >= self.STRONG_CATALOG_IDENTITY_SCORE:
                catalog_hits.append((catalog_score, aid, gate))

        if graph_hits:
            graph_hits.sort(key=lambda item: (-item[0], -item[1], item[2]))
            _score, _prob, aid, gate = graph_hits[0]
            channels = ["synonym_graph_legacy_alias"]
            if float(catalog_scores.get(aid, 0.0)) > 0.0:
                channels.append("composition_thermal_catalog_match")
            return build(aid, gate, channels)

        if catalog_hits:
            catalog_hits.sort(key=lambda item: (-item[0], item[1]))
            _score, aid, gate = catalog_hits[0]
            return build(aid, gate, ["composition_thermal_catalog_match"])

        return None

    def _thermal_evidence(
        self,
        source: dict[str, object],
        candidate: dict[str, object],
    ) -> dict[str, object]:
        src_sol = float(source.get("solidus_c", source.get("liquidus_c", 0.0)))
        src_liq = float(source.get("liquidus_c", src_sol))
        cand_sol = float(candidate.get("solidus_c", candidate.get("liquidus_c", 0.0)))
        cand_liq = float(candidate.get("liquidus_c", cand_sol))

        liquidus_delta = abs(cand_liq - src_liq)
        solidus_delta = abs(cand_sol - src_sol)
        overlap = max(0.0, min(cand_liq, src_liq) - max(cand_sol, src_sol))
        source_width = src_liq - src_sol
        if source_width > 1e-9:
            overlap_ratio = min(1.0, overlap / source_width)
        elif liquidus_delta <= 1.0 and solidus_delta <= 1.0:
            overlap_ratio = 1.0
        else:
            overlap_ratio = 0.0

        tw = self._policy.thermal_weights
        liquidus_sim = math.exp(-liquidus_delta / max(self._policy.thermal_tau_liquidus_c, 1e-9))
        solidus_sim = math.exp(-solidus_delta / max(self._policy.thermal_tau_solidus_c, 1e-9))
        score = (
            tw["liquidus"] * liquidus_sim
            + tw["solidus"] * solidus_sim
            + tw["window_overlap"] * overlap_ratio
        )
        return {
            "source_solidus_c": round(src_sol, 3),
            "source_liquidus_c": round(src_liq, 3),
            "candidate_solidus_c": round(cand_sol, 3),
            "candidate_liquidus_c": round(cand_liq, 3),
            "liquidus_delta_c": round(liquidus_delta, 3),
            "solidus_delta_c": round(solidus_delta, 3),
            "window_overlap_c": round(overlap, 3),
            "overlap_ratio": round(overlap_ratio, 6),
            "liquidus_similarity": round(liquidus_sim, 6),
            "solidus_similarity": round(solidus_sim, 6),
            "score": round(min(1.0, max(0.0, score)), 6),
        }

    @staticmethod
    def _gap_evidence(alloy: dict[str, object], gap_mm: float | None) -> dict[str, object]:
        lo = float(alloy.get("min_gap_mm", 0.01))
        hi = float(alloy.get("max_gap_mm", 0.25))
        if gap_mm is None:
            return {
                "gap_mm": None,
                "min_gap_mm": lo,
                "max_gap_mm": hi,
                "in_range": True,
                "unspecified": True,
                "score": 1.0,
            }
        in_range = lo <= float(gap_mm) <= hi
        return {
            "gap_mm": round(float(gap_mm), 5),
            "min_gap_mm": lo,
            "max_gap_mm": hi,
            "in_range": in_range,
            "unspecified": False,
            "score": 1.0 if in_range else 0.0,
        }

    @staticmethod
    def _credential(
        alloy: dict[str, object],
        gate: GateDecision,
        config_hash: str,
        *,
        is_query_source: bool,
    ) -> dict[str, object]:
        comp = alloy.get("composition", {})
        comp_dict = comp if isinstance(comp, dict) else {}
        cd_pct = float(comp_dict.get("Cd", 0.0))
        zn_pct = float(comp_dict.get("Zn", 0.0))
        if gate.reason_code in {"ROHS_CADMIUM_EXCEEDED", "AVIATION_CADMIUM_ZERO_TOLERANCE"} or cd_pct > 0.0:
            ban_class = "CADMIUM"
        elif gate.reason_code == "VACUUM_ZINC_VOLATILIZATION_RISK" or zn_pct > 1.0:
            ban_class = "VACUUM_PROHIBITED_ZINC"
        elif gate.reason_code == "BRITTLE_PHOSPHIDE_INTERFACE":
            ban_class = "PHOSPHIDE_INTERFACE"
        else:
            ban_class = "OTHER_HARD_BLOCK"
        return {
            "alloy_id": str(alloy["alloy_id"]),
            "gb_code": alloy.get("gb_code"),
            "ban_class": ban_class,
            "outcome": gate.outcome.value,
            "primary_rule_id": gate.primary_rule_id,
            "reason_code": gate.reason_code,
            "block_voucher_id": gate.block_voucher_id,
            "config_hash": gate.config_hash or config_hash,
            "is_query_source": is_query_source,
            "matched_rules": list(gate.matched_rules),
            "conflicts": [conflict.to_dict() for conflict in gate.conflicts],
        }

    def adjudicate(
        self,
        *,
        context: BrazingContext,
        config_hash: str,
        lane: str,
        alloys: list[dict[str, object]],
        alloy_by_id: dict[str, dict[str, object]],
        gates: dict[str, GateDecision],
        logits_by_id: dict[str, float],
        temperature: float,
        probabilities: dict[str, float],
        graph_bonus: dict[str, float],
        catalog_scores: dict[str, float],
        query_digest: str | None = None,
        source_terms: tuple[str, ...] | list[str] = (),
        primary_alloy_id: str | None = None,
    ) -> dict[str, object]:
        policy = self._policy
        not_triggered: dict[str, object] = {
            "schema": ADJUDICATION_SCHEMA,
            "config_hash": config_hash,
            "lane": lane,
            "policy": policy.to_dict(),
            "triggered": False,
            "verdict": SubstituteVerdict.NOT_TRIGGERED.value,
            "decision": SubstituteVerdict.NOT_TRIGGERED.value,
            "recommended": False,
            "reason_code": REASON_NOT_TRIGGERED,
            "summary": "Query does not identify a cadmium or vacuum-prohibited hard-blocked legacy grade.",
            "source": None,
            "blocking_credentials": [],
            "substitutes": [],
            "recommendations": [],
            "evaluated_candidates": [],
            "blocked_candidates": [],
            "compliant_probabilities": {},
            "evidence_gaps": [],
            "recommendation_id": None,
            "record_status": None,
            "idempotent_replay": False,
        }

        source_idn = self.identify_source(
            alloys,
            gates,
            graph_bonus,
            catalog_scores,
            probabilities,
            primary_alloy_id=primary_alloy_id,
        )
        if source_idn is None:
            return not_triggered

        source_id = str(source_idn["alloy_id"])  # type: ignore[arg-type]
        source_alloy = alloy_by_id[source_id]
        source_gate: GateDecision = source_idn["gate"]  # type: ignore[assignment]
        rec_id = f"SUB-{query_digest[:16].upper()}" if query_digest else None

        # Every BLOCK grade in the catalog leaves a blocking credential; the query source
        # is flagged so callers can surface the primary voucher.
        credentials: list[dict[str, object]] = []
        blocked_summary: list[dict[str, object]] = []
        for alloy in alloys:
            aid = str(alloy["alloy_id"])
            gate = gates.get(aid)
            if gate is None or gate.outcome != GateOutcome.BLOCK:
                continue
            credentials.append(
                self._credential(alloy, gate, config_hash, is_query_source=(aid == source_id))
            )
            blocked_summary.append(
                {
                    "alloy_id": aid,
                    "gb_code": alloy.get("gb_code"),
                    "ban_class": credentials[-1]["ban_class"],
                    "reason_code": gate.reason_code,
                    "primary_rule_id": gate.primary_rule_id,
                    "block_voucher_id": gate.block_voucher_id,
                    "is_query_source": aid == source_id,
                }
            )

        # Compliant-only probability pool: blocked grades are masked out before the
        # temperature-scaled softmax so banned material cannot absorb recommendation mass.
        pool_ids = [
            str(alloy["alloy_id"])
            for alloy in alloys
            if (gates.get(str(alloy["alloy_id"])) is not None
                and gates[str(alloy["alloy_id"])].outcome != GateOutcome.BLOCK)
        ]
        pool_logits = [float(logits_by_id.get(aid, -1.5)) for aid in pool_ids]
        compliant_probability: dict[str, float] = {}
        if pool_logits:
            pool_probs = AlloyScoreCalService.shifted_softmax(pool_logits, temperature=temperature)
            compliant_probability = dict(zip(pool_ids, pool_probs))

        evaluated: list[dict[str, object]] = []
        qualified: list[dict[str, object]] = []
        thermal_failure_count = 0
        for alloy in alloys:
            aid = str(alloy["alloy_id"])
            if aid == source_id:
                continue
            gate = gates.get(aid)
            if gate is None or gate.outcome == GateOutcome.BLOCK:
                continue

            thermal = self._thermal_evidence(source_alloy, alloy)
            gap = self._gap_evidence(alloy, context.joint_gap_mm)
            compliance_score = {
                GateOutcome.ALLOW.value: 1.0,
                GateOutcome.CONDITIONAL.value: 0.4,
                GateOutcome.BLOCK.value: 0.0,
            }[gate.outcome.value]
            evidence_score = (
                policy.weights["thermal"] * float(thermal["score"])
                + policy.weights["gap"] * float(gap["score"])
                + policy.weights["compliance"] * compliance_score
            )

            disqualify: list[str] = []
            if policy.require_gate_allow and gate.outcome != GateOutcome.ALLOW:
                disqualify.append(f"GATE_{gate.outcome.value}:{gate.reason_code}")
            if policy.require_gap_compatible and context.joint_gap_mm is not None and not gap["in_range"]:
                disqualify.append("GAP_OUT_OF_RANGE")
            if float(thermal["liquidus_delta_c"]) > policy.max_liquidus_delta_c:
                disqualify.append(
                    f"THERMAL_LIQUIDUS_DELTA_EXCEEDED:"
                    f"{thermal['liquidus_delta_c']}>{policy.max_liquidus_delta_c}"
                )
                thermal_failure_count += 1
            if float(thermal["score"]) < policy.min_thermal_score:
                disqualify.append(
                    f"THERMAL_SCORE_BELOW_MIN:{float(thermal['score']):.3f}<{policy.min_thermal_score}"
                )
                thermal_failure_count += 1
            if evidence_score < policy.min_evidence_score:
                disqualify.append(
                    f"EVIDENCE_SCORE_BELOW_MIN:{evidence_score:.3f}<{policy.min_evidence_score}"
                )

            item: dict[str, object] = {
                "alloy_id": aid,
                "gb_code": alloy.get("gb_code"),
                "qualified": not disqualify,
                "recommended": not disqualify,
                "evidence_score": round(evidence_score, 6),
                "evidence": {
                    "thermal_score": float(thermal["score"]),
                    "gap_score": float(gap["score"]),
                    "compliance_score": compliance_score,
                    "thermal": thermal,
                    "gap": gap,
                    "compliance": {
                        "outcome": gate.outcome.value,
                        "primary_rule_id": gate.primary_rule_id,
                        "reason_code": gate.reason_code,
                    },
                },
                "probability": round(float(compliant_probability.get(aid, 0.0)), 6),
                "compliant_pool_probability": round(float(compliant_probability.get(aid, 0.0)), 6),
                "global_probability": round(float(probabilities.get(aid, 0.0)), 6),
                "gate_outcome": gate.outcome.value,
                "reason_code": gate.reason_code,
                "disqualify_reasons": disqualify,
            }
            evaluated.append(item)
            if not disqualify:
                qualified.append(item)

        qualified.sort(key=lambda item: (-float(item["evidence_score"]), -float(item["probability"]), str(item["alloy_id"])))
        for rank, item in enumerate(qualified, start=1):
            item["rank"] = rank

        source_credential = next(
            (cred for cred in credentials if cred["alloy_id"] == source_id), None
        )
        source_dict: dict[str, object] = {
            "alloy_id": source_id,
            "gb_code": source_alloy.get("gb_code"),
            "query_source_terms": list(source_terms),
            "identification": {
                "identification_score": source_idn["identification_score"],
                "match_channels": list(source_idn["match_channels"]),
                "graph_match_score": round(float(graph_bonus.get(source_id, 0.0)), 6),
                "catalog_match_score": round(float(catalog_scores.get(source_id, 0.0)), 6),
                "calibrated_probability": source_idn["calibrated_probability"],
                "policy_note": (
                    "Legacy grade name/graph precision identifies the blocked source only; "
                    "it is excluded from substitute evidence scoring."
                ),
            },
            "thermal_window_c": {
                "solidus_c": float(source_alloy.get("solidus_c", source_alloy.get("liquidus_c", 0.0))),
                "liquidus_c": float(source_alloy.get("liquidus_c", 0.0)),
            },
            "gate_decision": source_gate.to_dict(),
            "blocking_credential": source_credential,
        }

        evidence_gaps: list[str] = []
        for item in evaluated:
            for reason in item["disqualify_reasons"]:
                if reason not in evidence_gaps:
                    evidence_gaps.append(f"{item['alloy_id']}:{reason}")
        evidence_gaps = evidence_gaps[:12]

        if qualified:
            verdict = SubstituteVerdict.RECOMMEND_SUBSTITUTE.value
            reason_code = REASON_EVIDENCE_SUFFICIENT
            top = qualified[0]
            summary = (
                f"Blocked legacy source {source_id} ({source_alloy.get('gb_code')}) carries "
                f"voucher {source_gate.block_voucher_id}; {len(qualified)} compliant "
                f"substitute(s) satisfy the evidence policy, top pick {top['alloy_id']} "
                f"(evidence_score={top['evidence_score']})."
            )
            top_substitute_id = str(top["alloy_id"])
        else:
            verdict = SubstituteVerdict.REJECT.value
            top_substitute_id = None
            if not evaluated:
                reason_code = REASON_NO_COMPLIANT
            elif evaluated and all(
                any("GAP_OUT_OF_RANGE" in reason for reason in item["disqualify_reasons"])
                for item in evaluated
            ):
                reason_code = REASON_CLEARANCE_UNAVAILABLE
            elif thermal_failure_count > 0:
                reason_code = REASON_THERMAL_INSUFFICIENT
            else:
                reason_code = REASON_EVIDENCE_INSUFFICIENT
            summary = (
                f"Legacy source {source_id} is blocked with voucher "
                f"{source_gate.block_voucher_id}, but no compliant candidate meets the "
                f"declared evidence sufficiency policy ({reason_code}); the query is "
                f"rejected for substitute recommendation rather than forcing an unsupported pick."
            )

        return {
            "schema": ADJUDICATION_SCHEMA,
            "config_hash": config_hash,
            "lane": lane,
            "policy": policy.to_dict(),
            "triggered": True,
            "verdict": verdict,
            "decision": verdict,
            "recommended": verdict == SubstituteVerdict.RECOMMEND_SUBSTITUTE.value,
            "reason_code": reason_code,
            "summary": summary,
            "source": source_dict,
            "blocking_credentials": credentials,
            "substitutes": qualified,
            # Alias kept for callers that name the result list "recommendations".
            "recommendations": qualified,
            "evaluated_candidates": evaluated,
            "blocked_candidates": blocked_summary,
            "compliant_probabilities": {
                aid: round(prob, 6) for aid, prob in sorted(compliant_probability.items())
            },
            "evidence_gaps": evidence_gaps,
            "recommendation_id": rec_id,
            "top_substitute_id": top_substitute_id,
            "record_status": RecommendationStatus.ACTIVE.value,
            "idempotent_replay": False,
        }


class SubstituteRecommendationLedger:
    """SQLite-backed registry of substitute rulings with basis-hash invalidation."""

    def __init__(self, storage: AlloyLedgerStorage) -> None:
        self._storage = storage
        self._invalidation_broadcasts = 0
        self._last_invalidated_count = 0

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_broadcasts

    @property
    def last_invalidated_count(self) -> int:
        return self._last_invalidated_count

    def save(self, record: RecommendationRecord) -> RecommendationRecord:
        """Insert a ruling once; a deterministic rec_id makes retries idempotent."""
        with self._storage.immediate_write() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO substitute_recommendations (
                    rec_id, idempotency_key, query_digest, operator_id, source_alloy_id,
                    verdict, reason_code, basis_config_hash, lane, top_substitute_id,
                    decision_json, status, invalidated_at, invalidation_reason,
                    receipt_seq, receipt_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.rec_id,
                    record.idempotency_key,
                    record.query_digest,
                    record.operator_id,
                    record.source_alloy_id,
                    record.verdict,
                    record.reason_code,
                    record.basis_config_hash,
                    record.lane,
                    record.top_substitute_id,
                    json.dumps(record.decision, ensure_ascii=False, sort_keys=True),
                    record.status,
                    record.invalidated_at,
                    record.invalidation_reason,
                    record.receipt_seq,
                    record.receipt_id,
                    record.created_at,
                ),
            )
        existing = self.get(record.rec_id)
        return existing if existing is not None else record

    def bind_receipt(self, rec_id: str, receipt_seq: int, receipt_id: str) -> None:
        with self._storage.immediate_write() as conn:
            conn.execute(
                "UPDATE substitute_recommendations SET receipt_seq = ?, receipt_id = ? WHERE rec_id = ?",
                (receipt_seq, receipt_id, rec_id),
            )

    def get(self, rec_id: str) -> RecommendationRecord | None:
        with self._storage.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM substitute_recommendations WHERE rec_id = ?",
                (rec_id,),
            ).fetchone()
        return RecommendationRecord.from_row(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> RecommendationRecord | None:
        with self._storage.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM substitute_recommendations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return RecommendationRecord.from_row(row) if row is not None else None

    def list_records(self, status: str | None = None, limit: int = 500) -> list[dict[str, object]]:
        sql = "SELECT * FROM substitute_recommendations"
        params: list[object] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(int(limit))
        with self._storage.read_session() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [RecommendationRecord.from_row(row).to_dict() for row in rows]

    def invalidate_by_config(self, new_config_hash: str) -> int:
        """Edition-hub listener: expire every ACTIVE ruling whose dictionary basis moved."""
        self._invalidation_broadcasts += 1
        now = _utc_now()
        reason = f"EDITION_RULES_UPDATED:{new_config_hash}"
        with self._storage.immediate_write() as conn:
            cursor = conn.execute(
                """
                UPDATE substitute_recommendations
                SET status = ?, invalidated_at = ?, invalidation_reason = ?
                WHERE status = ?
                """,
                (
                    RecommendationStatus.INVALIDATED.value,
                    now,
                    reason,
                    RecommendationStatus.ACTIVE.value,
                ),
            )
            count = int(cursor.rowcount)
        self._last_invalidated_count = count
        return count
