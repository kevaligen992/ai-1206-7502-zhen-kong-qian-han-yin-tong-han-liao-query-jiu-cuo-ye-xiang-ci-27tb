"""Public facade for the evidence-gated substitute adjudication subpackage."""

from .contracts import (
    ADJUDICATION_SCHEMA,
    DEFAULT_POLICY,
    EvidencePolicy,
    RecommendationRecord,
    RecommendationStatus,
    SubstituteVerdict,
)
from .service import (
    SubstituteAdjudicatorService,
    SubstituteRecommendationLedger,
    digest_query,
)

__all__ = [
    "ADJUDICATION_SCHEMA",
    "DEFAULT_POLICY",
    "EvidencePolicy",
    "RecommendationRecord",
    "RecommendationStatus",
    "SubstituteAdjudicatorService",
    "SubstituteRecommendationLedger",
    "SubstituteVerdict",
    "digest_query",
]
