"""Data contracts for evidence-gated legacy cadmium grade substitute adjudication."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


ADJUDICATION_SCHEMA = "substitute_adjudication/v1"

# Hard-ban reason codes that identify a legacy grade which must never be offered as a substitute.
HARD_BAN_REASON_CODES: tuple[str, ...] = (
    "ROHS_CADMIUM_EXCEEDED",
    "AVIATION_CADMIUM_ZERO_TOLERANCE",
    "VACUUM_ZINC_VOLATILIZATION_RISK",
)

# Verdict reason codes emitted by the evidence sufficiency policy.
REASON_EVIDENCE_SUFFICIENT = "SUBSTITUTE_EVIDENCE_SUFFICIENT"
REASON_THERMAL_INSUFFICIENT = "SUBSTITUTE_THERMAL_MATCH_INSUFFICIENT"
REASON_EVIDENCE_INSUFFICIENT = "SUBSTITUTE_EVIDENCE_INSUFFICIENT"
REASON_NO_COMPLIANT = "NO_COMPLIANT_SUBSTITUTE_AVAILABLE"
REASON_CLEARANCE_UNAVAILABLE = "CLEARANCE_COMPATIBLE_SUBSTITUTE_UNAVAILABLE"
REASON_NOT_TRIGGERED = "NO_HARD_BLOCKED_LEGACY_SOURCE"


class SubstituteVerdict(str, Enum):
    """Binary ruling for a cadmium / vacuum-prohibited legacy grade query."""

    RECOMMEND_SUBSTITUTE = "RECOMMEND_SUBSTITUTE"
    REJECT = "REJECT"
    NOT_TRIGGERED = "NOT_TRIGGERED"


class RecommendationStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INVALIDATED = "INVALIDATED"


DEFAULT_POLICY: dict[str, object] = {
    "policy_version": "substitute-evidence-2026.1",
    # Evidence weights sum to 1.0. The legacy grade alias/graph match is deliberately
    # absent: precise old-grade identification only establishes the blocking source.
    "weights": {"thermal": 0.65, "gap": 0.20, "compliance": 0.15},
    "thermal_weights": {"liquidus": 0.45, "solidus": 0.25, "window_overlap": 0.30},
    "thermal_tau_liquidus_c": 75.0,
    "thermal_tau_solidus_c": 45.0,
    "max_liquidus_delta_c": 120.0,
    "min_thermal_score": 0.55,
    "min_evidence_score": 0.70,
    "require_gap_compatible": True,
    "require_gate_allow": True,
    "hard_block_reason_codes": list(HARD_BAN_REASON_CODES),
}


@dataclass(frozen=True)
class EvidencePolicy:
    """Declares which evidence is sufficient to recommend a compliant substitute."""

    policy_version: str = str(DEFAULT_POLICY["policy_version"])
    weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_POLICY["weights"])  # type: ignore[arg-type]
    )
    thermal_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_POLICY["thermal_weights"])  # type: ignore[arg-type]
    )
    thermal_tau_liquidus_c: float = 75.0
    thermal_tau_solidus_c: float = 45.0
    max_liquidus_delta_c: float = 120.0
    min_thermal_score: float = 0.55
    min_evidence_score: float = 0.70
    require_gap_compatible: bool = True
    require_gate_allow: bool = True
    hard_block_reason_codes: tuple[str, ...] = HARD_BAN_REASON_CODES

    @classmethod
    def from_dict(cls, raw: dict[str, object] | None) -> "EvidencePolicy":
        data: dict[str, object] = dict(DEFAULT_POLICY)
        if isinstance(raw, dict):
            for key, value in raw.items():
                if value is not None:
                    data[key] = value

        weights_raw = data.get("weights") if isinstance(data.get("weights"), dict) else DEFAULT_POLICY["weights"]
        tw_raw = (
            data.get("thermal_weights")
            if isinstance(data.get("thermal_weights"), dict)
            else DEFAULT_POLICY["thermal_weights"]
        )
        weights = {
            "thermal": float(weights_raw.get("thermal", 0.65)),  # type: ignore[attr-defined]
            "gap": float(weights_raw.get("gap", 0.20)),  # type: ignore[attr-defined]
            "compliance": float(weights_raw.get("compliance", 0.15)),  # type: ignore[attr-defined]
        }
        w_sum = sum(weights.values())
        if w_sum <= 0:
            raise ValueError("evidence weights must sum to a positive value")
        weights = {k: v / w_sum for k, v in weights.items()}

        thermal_weights = {
            "liquidus": float(tw_raw.get("liquidus", 0.45)),  # type: ignore[attr-defined]
            "solidus": float(tw_raw.get("solidus", 0.25)),  # type: ignore[attr-defined]
            "window_overlap": float(tw_raw.get("window_overlap", 0.30)),  # type: ignore[attr-defined]
        }
        tw_sum = sum(thermal_weights.values())
        if tw_sum <= 0:
            raise ValueError("thermal weights must sum to a positive value")
        thermal_weights = {k: v / tw_sum for k, v in thermal_weights.items()}

        reasons = data.get("hard_block_reason_codes")
        reason_tuple = tuple(str(r) for r in reasons) if isinstance(reasons, list) else HARD_BAN_REASON_CODES

        return cls(
            policy_version=str(data.get("policy_version", DEFAULT_POLICY["policy_version"])),
            weights=weights,
            thermal_weights=thermal_weights,
            thermal_tau_liquidus_c=float(data.get("thermal_tau_liquidus_c", 75.0)),
            thermal_tau_solidus_c=float(data.get("thermal_tau_solidus_c", 45.0)),
            max_liquidus_delta_c=float(data.get("max_liquidus_delta_c", 120.0)),
            min_thermal_score=float(data.get("min_thermal_score", 0.55)),
            min_evidence_score=float(data.get("min_evidence_score", 0.70)),
            require_gap_compatible=bool(data.get("require_gap_compatible", True)),
            require_gate_allow=bool(data.get("require_gate_allow", True)),
            hard_block_reason_codes=reason_tuple,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_version": self.policy_version,
            "weights": {k: round(v, 6) for k, v in self.weights.items()},
            "thermal_weights": {k: round(v, 6) for k, v in self.thermal_weights.items()},
            "thermal_tau_liquidus_c": self.thermal_tau_liquidus_c,
            "thermal_tau_solidus_c": self.thermal_tau_solidus_c,
            "max_liquidus_delta_c": self.max_liquidus_delta_c,
            "min_thermal_score": self.min_thermal_score,
            "min_evidence_score": self.min_evidence_score,
            "require_gap_compatible": self.require_gap_compatible,
            "require_gate_allow": self.require_gate_allow,
            "hard_block_reason_codes": list(self.hard_block_reason_codes),
        }


@dataclass(frozen=True)
class RecommendationRecord:
    """Persistent substitute ruling with the config basis it was derived from."""

    rec_id: str
    query_digest: str
    operator_id: str
    verdict: str
    reason_code: str
    basis_config_hash: str
    decision: dict[str, object]
    created_at: str
    idempotency_key: str | None = None
    source_alloy_id: str | None = None
    lane: str | None = None
    top_substitute_id: str | None = None
    status: str = RecommendationStatus.ACTIVE.value
    invalidated_at: str | None = None
    invalidation_reason: str | None = None
    receipt_seq: int | None = None
    receipt_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "rec_id": self.rec_id,
            "idempotency_key": self.idempotency_key,
            "query_digest": self.query_digest,
            "operator_id": self.operator_id,
            "source_alloy_id": self.source_alloy_id,
            "verdict": self.verdict,
            "reason_code": self.reason_code,
            "basis_config_hash": self.basis_config_hash,
            "lane": self.lane,
            "top_substitute_id": self.top_substitute_id,
            "status": self.status,
            "invalidated_at": self.invalidated_at,
            "invalidation_reason": self.invalidation_reason,
            "receipt_seq": self.receipt_seq,
            "receipt_id": self.receipt_id,
            "created_at": self.created_at,
            "decision": self.decision,
        }

    @classmethod
    def from_row(cls, row: object) -> "RecommendationRecord":
        import json

        return cls(
            rec_id=str(row["rec_id"]),  # type: ignore[index]
            idempotency_key=str(row["idempotency_key"]) if row["idempotency_key"] is not None else None,  # type: ignore[index]
            query_digest=str(row["query_digest"]),  # type: ignore[index]
            operator_id=str(row["operator_id"]),  # type: ignore[index]
            source_alloy_id=str(row["source_alloy_id"]) if row["source_alloy_id"] is not None else None,  # type: ignore[index]
            verdict=str(row["verdict"]),  # type: ignore[index]
            reason_code=str(row["reason_code"]),  # type: ignore[index]
            basis_config_hash=str(row["basis_config_hash"]),  # type: ignore[index]
            lane=str(row["lane"]) if row["lane"] is not None else None,  # type: ignore[index]
            top_substitute_id=str(row["top_substitute_id"]) if row["top_substitute_id"] is not None else None,  # type: ignore[index]
            decision=json.loads(str(row["decision_json"])),  # type: ignore[index]
            status=str(row["status"]),  # type: ignore[index]
            invalidated_at=str(row["invalidated_at"]) if row["invalidated_at"] is not None else None,  # type: ignore[index]
            invalidation_reason=str(row["invalidation_reason"]) if row["invalidation_reason"] is not None else None,  # type: ignore[index]
            receipt_seq=int(row["receipt_seq"]) if row["receipt_seq"] is not None else None,  # type: ignore[index]
            receipt_id=str(row["receipt_id"]) if row["receipt_id"] is not None else None,  # type: ignore[index]
            created_at=str(row["created_at"]),  # type: ignore[index]
        )
