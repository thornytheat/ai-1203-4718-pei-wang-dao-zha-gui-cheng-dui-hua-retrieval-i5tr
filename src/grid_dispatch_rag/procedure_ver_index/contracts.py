from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

VALID_PROC_STATUSES: frozenset[str] = frozenset(
    {"ACTIVE", "SUPERSEDED", "REVOKED", "OVERLAP_CONFLICT"}
)


def parse_iso_utc(raw: str | None) -> datetime | None:
    if raw is None or not str(raw).strip():
        return None
    normalized = str(raw).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class ProcedureValidationError(ValueError):
    """规程版本或条款结构不合法时抛出。"""


class EffectiveOverlapError(ValueError):
    """同规程编码在半开生效时间窗 [start, end) 出现重叠时抛出（TRAP-25）。"""

    def __init__(self, conflicts: tuple[OverlapConflict, ...]) -> None:
        self.conflicts = conflicts
        summary = ", ".join(
            f"{item.procedure_code}:{item.existing_version} vs {item.candidate_version}"
            for item in conflicts
        )
        super().__init__(f"检测到规程生效时间窗重叠冲突: {summary}")


class StaleProcedureVersionError(RuntimeError):
    """规程修订乐观锁版本号冲突（TRAP-26）。"""

    def __init__(self, procedure_code: str, version_label: str, expected_rev: int, actual_rev: int | None) -> None:
        self.procedure_code = procedure_code
        self.version_label = version_label
        self.expected_rev = expected_rev
        self.actual_rev = actual_rev
        super().__init__(
            f"规程 {procedure_code}@{version_label} 乐观锁不匹配: 期望={expected_rev}, 当前={actual_rev}"
        )


@dataclass(frozen=True)
class OverlapConflict:
    procedure_code: str
    existing_version: str
    candidate_version: str
    overlap_start: str
    overlap_end: str | None
    interval_notation: str = "[effective_from, effective_to)"

    def to_dict(self) -> dict[str, Any]:
        return {
            "procedure_code": self.procedure_code,
            "existing_version": self.existing_version,
            "candidate_version": self.candidate_version,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
            "interval_notation": self.interval_notation,
        }


@dataclass(frozen=True)
class ClauseDocument:
    clause_id: str
    procedure_code: str
    version_label: str
    substation_id: str
    category: str
    clearance: str
    clause_no: str
    text: str
    equipment_tags: tuple[str, ...]
    exposure_rank: int = 1
    status: str = "ACTIVE"

    def validate(self) -> None:
        if not self.clause_id.strip() or not self.text.strip():
            raise ProcedureValidationError("clause_id 与条款正文均不能为空")
        if self.exposure_rank < 1:
            raise ProcedureValidationError("exposure_rank 必须 >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "clause_no": self.clause_no,
            "text": self.text,
            "equipment_tags": list(self.equipment_tags),
            "exposure_rank": self.exposure_rank,
            "status": self.status,
        }


@dataclass(frozen=True)
class ProcedureVersion:
    procedure_code: str
    version_label: str
    substation_id: str
    category: str
    clearance: str
    status: str
    effective_from: str
    effective_to: str | None
    title: str
    clauses: tuple[ClauseDocument, ...]
    lock_revision: int = 1
    interval_notation: str = "[effective_from, effective_to)"

    def validate(self) -> None:
        if not self.procedure_code.strip() or not self.version_label.strip():
            raise ProcedureValidationError("procedure_code 与 version_label 不能为空")
        if self.status not in VALID_PROC_STATUSES:
            raise ProcedureValidationError(f"非法规程状态: {self.status}")
        start_dt = parse_iso_utc(self.effective_from)
        end_dt = parse_iso_utc(self.effective_to)
        if start_dt is None:
            raise ProcedureValidationError("effective_from 必须为合法 ISO-8601 时间")
        if end_dt is not None and end_dt <= start_dt:
            raise ProcedureValidationError(
                f"半开区间 [effective_from, effective_to) 要求 effective_to > effective_from"
            )
        if not self.clauses:
            raise ProcedureValidationError("规程版本至少包含 1 条正文条款")
        for clause in self.clauses:
            clause.validate()

    def to_dict(self) -> dict[str, Any]:
        return {
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "status": self.status,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "title": self.title,
            "lock_revision": self.lock_revision,
            "interval_notation": self.interval_notation,
            "clauses": [clause.to_dict() for clause in self.clauses],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ProcedureVersion:
        code = str(payload["procedure_code"]).strip()
        ver = str(payload["version_label"]).strip()
        substation_id = str(payload["substation_id"]).strip()
        category = str(payload["category"]).strip()
        clearance = str(payload["clearance"]).strip()
        status = str(payload.get("status", "ACTIVE")).strip().upper()
        clauses = tuple(
            ClauseDocument(
                clause_id=str(item["clause_id"]).strip(),
                procedure_code=code,
                version_label=ver,
                substation_id=substation_id,
                category=category,
                clearance=clearance,
                clause_no=str(item.get("clause_no", "1.0")).strip(),
                text=str(item["text"]).strip(),
                equipment_tags=tuple(str(tag).strip() for tag in item.get("equipment_tags", [])),
                exposure_rank=int(item.get("exposure_rank", 1)),
                status=status,
            )
            for item in payload.get("clauses", [])
        )
        proc = cls(
            procedure_code=code,
            version_label=ver,
            substation_id=substation_id,
            category=category,
            clearance=clearance,
            status=status,
            effective_from=str(payload["effective_from"]).strip(),
            effective_to=payload.get("effective_to"),
            title=str(payload.get("title", "")).strip(),
            clauses=clauses,
            lock_revision=int(payload.get("lock_revision", 1)),
        )
        proc.validate()
        return proc
