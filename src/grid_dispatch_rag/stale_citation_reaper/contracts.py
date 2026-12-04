from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


class CyclicStageDependencyError(ValueError):
    """多阶段计算图存在环依赖时抛出（TRAP-54）。"""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        super().__init__("检测到阶段计算图环依赖: " + " -> ".join(cycle_path))


@dataclass(frozen=True)
class CacheFingerprint:
    code_version: str
    config_hash: str
    upstream_digest: str
    acl_generation: int
    index_generation: int

    def composite_key(self, scope_key: str) -> str:
        payload = {
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "upstream_digest": self.upstream_digest,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
            "scope_key": scope_key,
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "upstream_digest": self.upstream_digest,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
        }


@dataclass(frozen=True)
class HistoricalCitation:
    clause_id: str
    procedure_code: str
    version_label: str
    substation_id: str
    category: str
    clearance: str
    cited_turn_no: int
    acl_generation: int
    index_generation: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "cited_turn_no": self.cited_turn_no,
            "acl_generation": self.acl_generation,
            "index_generation": self.index_generation,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class StaleCitationNotice:
    clause_id: str
    procedure_code: str
    old_version_label: str
    invalidation_code: str
    detail: str
    cited_turn_no: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "old_version_label": self.old_version_label,
            "invalidation_code": self.invalidation_code,
            "detail": self.detail,
            "cited_turn_no": self.cited_turn_no,
        }


@dataclass(frozen=True)
class ReapAndRefreshResult:
    cache_status: str
    cache_key: str
    retriggered_recall: bool
    stage_order: tuple[str, ...]
    fingerprint: CacheFingerprint
    stale_notices: tuple[StaleCitationNotice, ...]
    retained_clause_ids: tuple[str, ...]
    refreshed_clause_ids: tuple[str, ...] = field(default_factory=tuple)
    invalidation_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_status": self.cache_status,
            "cache_key": self.cache_key,
            "retriggered_recall": self.retriggered_recall,
            "stage_order": list(self.stage_order),
            "fingerprint": self.fingerprint.to_dict(),
            "stale_notices": [item.to_dict() for item in self.stale_notices],
            "retained_clause_ids": list(self.retained_clause_ids),
            "refreshed_clause_ids": list(self.refreshed_clause_ids),
            "invalidation_reasons": list(self.invalidation_reasons),
        }
