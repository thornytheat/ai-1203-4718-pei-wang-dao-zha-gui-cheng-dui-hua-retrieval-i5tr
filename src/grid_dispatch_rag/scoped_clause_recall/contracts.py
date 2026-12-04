from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RecallPolicy:
    bm25_k1: float = 1.4
    bm25_b: float = 0.75
    rrf_k: int = 45
    weight_bm25: float = 0.45
    weight_semantic: float = 0.35
    weight_structural: float = 0.20
    ips_clip_min: float = 0.22
    ips_enabled: bool = True
    top_k: int = 5
    min_recall_score: float = 0.04

    def to_dict(self) -> dict[str, Any]:
        return {
            "bm25_k1": self.bm25_k1,
            "bm25_b": self.bm25_b,
            "rrf_k": self.rrf_k,
            "weight_bm25": self.weight_bm25,
            "weight_semantic": self.weight_semantic,
            "weight_structural": self.weight_structural,
            "ips_clip_min": self.ips_clip_min,
            "ips_enabled": self.ips_enabled,
            "top_k": self.top_k,
            "min_recall_score": self.min_recall_score,
        }


@dataclass(frozen=True)
class RecallHit:
    clause_id: str
    procedure_code: str
    version_label: str
    clause_no: str
    substation_id: str
    category: str
    clearance: str
    text: str
    equipment_tags: tuple[str, ...]
    exposure_rank: int
    bm25_raw: float
    semantic_raw: float
    structural_raw: float
    fused_score: float
    ips_factor: float
    final_score: float
    matched_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "clause_no": self.clause_no,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "text": self.text,
            "equipment_tags": list(self.equipment_tags),
            "exposure_rank": self.exposure_rank,
            "bm25_raw": round(self.bm25_raw, 6),
            "semantic_raw": round(self.semantic_raw, 6),
            "structural_raw": round(self.structural_raw, 6),
            "fused_score": round(self.fused_score, 6),
            "ips_factor": round(self.ips_factor, 6),
            "final_score": round(self.final_score, 6),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class RecallOutcome:
    status_code: str
    operator_id: str
    substation_id: str
    acl_generation: int
    index_generation: int
    total_active_clauses: int
    authorized_clause_count: int
    blocked_by_acl_count: int
    hits: tuple[RecallHit, ...]
    blocked_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "operator_id": self.operator_id,
            "substation_id": self.substation_id,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
            "total_active_clauses": self.total_active_clauses,
            "authorized_clause_count": self.authorized_clause_count,
            "blocked_by_acl_count": self.blocked_by_acl_count,
            "hits": [item.to_dict() for item in self.hits],
            "blocked_reasons": list(self.blocked_reasons),
        }


@dataclass(frozen=True)
class EvaluationSummary:
    status_code: str
    query_count: int
    empty_positive_count: int
    metrics_valid: bool
    mean_ndcg_at_k: float
    mean_pr_auc: float
    macro_f1: float
    micro_f1: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "query_count": self.query_count,
            "empty_positive_count": self.empty_positive_count,
            "metrics_valid": self.metrics_valid,
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "mean_pr_auc": round(self.mean_pr_auc, 6),
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
        }
