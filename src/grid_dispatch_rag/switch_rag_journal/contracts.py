from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class JournalEntry:
    entry_id: str
    session_id: str
    turn_no: int
    operator_id: str
    substation_id: str
    raw_query: str
    rewritten_query: str
    answer_status: str
    answer_text: str
    calibrated_confidence: float
    ood_rejected: bool
    acl_generation: int
    index_generation: int
    config_hash: str
    code_version: str
    cache_status: str
    reaped_count: int
    cited_clause_ids: tuple[str, ...]
    citations: tuple[dict[str, Any], ...]
    equipment_tags: tuple[str, ...]
    created_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "operator_id": self.operator_id,
            "substation_id": self.substation_id,
            "raw_query": self.raw_query,
            "rewritten_query": self.rewritten_query,
            "answer_status": self.answer_status,
            "answer_text": self.answer_text,
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "ood_rejected": self.ood_rejected,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
            "config_hash": self.config_hash,
            "code_version": self.code_version,
            "cache_status": self.cache_status,
            "reaped_count": self.reaped_count,
            "cited_clause_ids": list(self.cited_clause_ids),
            "citations": list(self.citations),
            "equipment_tags": list(self.equipment_tags),
            "created_at": self.created_at,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class CurrencyCheckResult:
    entry_id: str
    is_current: bool
    recorded_acl_generation: int
    current_acl_generation: int
    recorded_index_generation: int
    current_index_generation: int
    stale_clause_ids: tuple[str, ...]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "is_current": self.is_current,
            "recorded_acl_generation": self.recorded_acl_generation,
            "current_acl_generation": self.current_acl_generation,
            "recorded_index_generation": self.recorded_index_generation,
            "current_index_generation": self.current_index_generation,
            "stale_clause_ids": list(self.stale_clause_ids),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class JournalExportManifest:
    output_path: str
    entry_count: int
    sha256_digest: str
    exported_at: str
    acl_generation: int
    index_generation: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "entry_count": self.entry_count,
            "sha256_digest": self.sha256_digest,
            "exported_at": self.exported_at,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
        }
