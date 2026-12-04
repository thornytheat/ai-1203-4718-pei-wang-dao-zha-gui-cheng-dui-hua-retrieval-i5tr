"""设备指代纠错（M8）数据契约。

围绕值班员对某一轮认错设备的纠正动作，定义：

- ``DeviceCorrection``：一次设备指代纠错事件（旧规范标签 -> 新规范标签），
  带会话内单调递增的屏障世代 ``seq``，可撤销（``APPLIED`` -> ``UNDONE``）。
- ``DeviceConfirmation``：值班员已经核对确认的设备台账。
- ``CitationVoidRecord``：因纠错而作废的“引证实例”覆盖记录。台账原答复与
  原引证行保持只读留痕，作废状态只落在本模块的覆盖表中。
- ``SalvageSegment`` / ``AnswerSalvage`` / ``SessionSalvageReport``：
  逐句（逐锚点）设备依赖判定与“可用于后续追问的残存内容”量化报告。
- ``ReferenceState``：某会话当前生效的指代映射与纠错屏障世代，供并发追问
  在答复发出前做世代比对。
- ``FollowupContextProjection``：把历史台账按当前指代状态投影成下一轮
  指代消解可安全使用的对话上下文（撤掉的依据不会被重新带回）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

# ---- 纠错 / 确认 / 作废状态机 -------------------------------------------------

CORRECTION_APPLIED = "APPLIED"
CORRECTION_UNDONE = "UNDONE"

CONFIRMATION_CONFIRMED = "CONFIRMED"
CONFIRMATION_REVOKED = "REVOKED"

#: 引证作废覆盖状态：因生效中的纠错而作废；撤销后必须重检才能恢复。
VOID_VOID = "VOID"
#: 撤销纠错（或显式重检）后，条款仍为现行有效且授权正常，引证恢复可用。
VOID_RECHECK_PASSED = "RECHECK_PASSED"
#: 重检发现条款缺失/作废/超窗/授权撤销/配置漂移，引证继续隔离。
VOID_RECHECK_FAILED = "RECHECK_FAILED"

# ---- 逐段抢救判定 -------------------------------------------------------------

SEGMENT_USABLE = "USABLE"
SEGMENT_QUARANTINED = "QUARANTINED"

ANSWER_FULLY_USABLE = "FULLY_USABLE"
ANSWER_PARTIALLY_USABLE = "PARTIALLY_USABLE"
ANSWER_FULLY_WITHDRAWN = "FULLY_WITHDRAWN"
ANSWER_NO_ANCHORS = "NO_ANCHORS"

#: 隔离原因码（与 stale_citation_reaper 的失效码风格保持一致）。
REASON_DEVICE_WITHDRAWN = "DEVICE_REFERENCE_CORRECTED"
REASON_MIXED_DEPENDENCY = "MIXED_CONFIRMED_AND_CORRECTED_DEVICE"
REASON_CITATION_VOIDED = "CITATION_VOIDED_BY_CORRECTION"
REASON_RECHECK_FAILED = "VOIDED_CITATION_RECHECK_FAILED"
REASON_CLAUSE_NOT_CURRENT = "CLAUSE_NOT_CURRENT"


class DeviceCorrectionError(ValueError):
    """设备纠错请求不合法（目标轮次不存在、新旧设备相同、重复生效等）。"""


class CorrectionNotFoundError(KeyError):
    """纠错记录不存在。"""

    def __init__(self, correction_id: str) -> None:
        self.correction_id = correction_id
        super().__init__(f"未找到设备纠错记录: {correction_id}")


class CorrectionConflictError(RuntimeError):
    """并发纠错屏障乐观校验失败（预期世代与当前世代不一致）。"""

    def __init__(self, session_id: str, expected_generation: int, actual_generation: int) -> None:
        self.session_id = session_id
        self.expected_generation = expected_generation
        self.actual_generation = actual_generation
        super().__init__(
            f"会话 {session_id} 纠错屏障冲突: 期望世代={expected_generation}, "
            f"当前世代={actual_generation}"
        )


@dataclass(frozen=True)
class DeviceCorrection:
    """一次“某轮设备认错”的纠正事件（追加留痕，可撤销）。"""

    correction_id: str
    session_id: str
    seq: int
    target_turn_no: int
    operator_id: str
    old_device_tag: str
    new_device_tag: str
    old_surface_text: str = ""
    new_surface_text: str = ""
    reason: str = ""
    status: str = CORRECTION_APPLIED
    created_at: str = ""
    applied_at: str = ""
    undone_at: str | None = None
    undo_reason: str = ""
    undo_generation: int | None = None

    @property
    def active(self) -> bool:
        return self.status == CORRECTION_APPLIED

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction_id": self.correction_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "target_turn_no": self.target_turn_no,
            "operator_id": self.operator_id,
            "old_device_tag": self.old_device_tag,
            "new_device_tag": self.new_device_tag,
            "old_surface_text": self.old_surface_text,
            "new_surface_text": self.new_surface_text,
            "reason": self.reason,
            "status": self.status,
            "active": self.active,
            "created_at": self.created_at,
            "applied_at": self.applied_at,
            "undone_at": self.undone_at,
            "undo_reason": self.undo_reason,
            "undo_generation": self.undo_generation,
        }


@dataclass(frozen=True)
class DeviceConfirmation:
    """值班员已经核对确认的设备（同一 Session + 规范标签唯一有效）。"""

    confirmation_id: str
    session_id: str
    device_tag: str
    surface_text: str = ""
    turn_no: int | None = None
    operator_id: str = ""
    status: str = CONFIRMATION_CONFIRMED
    created_at: str = ""
    revoked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.confirmation_id,
            "session_id": self.session_id,
            "device_tag": self.device_tag,
            "surface_text": self.surface_text,
            "turn_no": self.turn_no,
            "operator_id": self.operator_id,
            "status": self.status,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class CitationVoidRecord:
    """单条引证实例（台账某答复的某个锚点）被设备纠错作废的覆盖记录。

    台账 ``switch_rag_journal`` 中的原行与原引证 JSON 永不删除、永不改写；
    本记录是“引证是否仍可用于后续追问”的独立裁决层。
    """

    void_id: str
    correction_id: str
    session_id: str
    entry_id: str
    turn_no: int
    anchor_index: int
    clause_id: str
    procedure_code: str
    version_label: str
    dependent_device_tags: tuple[str, ...]
    withdrawn_tag: str
    void_code: str
    status: str = VOID_VOID
    detail: str = ""
    created_at: str = ""
    rechecked_at: str | None = None
    recheck_reason: str = ""

    def segment_key(self) -> tuple[str, int]:
        return (self.entry_id, self.anchor_index)

    def to_dict(self) -> dict[str, Any]:
        return {
            "void_id": self.void_id,
            "correction_id": self.correction_id,
            "session_id": self.session_id,
            "entry_id": self.entry_id,
            "turn_no": self.turn_no,
            "anchor_index": self.anchor_index,
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "dependent_device_tags": list(self.dependent_device_tags),
            "withdrawn_tag": self.withdrawn_tag,
            "void_code": self.void_code,
            "status": self.status,
            "detail": self.detail,
            "created_at": self.created_at,
            "rechecked_at": self.rechecked_at,
            "recheck_reason": self.recheck_reason,
        }


@dataclass(frozen=True)
class VoidRecheckResult:
    """撤销纠错 / 显式重检后，单条作废引证的重检结论。"""

    void_id: str
    correction_id: str
    clause_id: str
    status: str
    passed: bool
    reasons: tuple[str, ...] = field(default_factory=tuple)
    invalidation_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "void_id": self.void_id,
            "correction_id": self.correction_id,
            "clause_id": self.clause_id,
            "status": self.status,
            "passed": self.passed,
            "reasons": list(self.reasons),
            "invalidation_codes": list(self.invalidation_codes),
        }


@dataclass(frozen=True)
class ReferenceState:
    """某会话当前生效的设备指代映射与纠错屏障世代。"""

    session_id: str
    generation: int
    active_corrections: tuple[DeviceCorrection, ...]
    mappings: tuple[tuple[str, str], ...] = ()

    @property
    def withdrawn_tags(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(old for old, _ in self.mappings))

    @property
    def corrected_tags(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(new for _, new in self.mappings))

    def map_tag(self, tag: str) -> str:
        """把旧规范标签沿当前生效纠错链解析到当前指代（带环保护）。"""
        current = str(tag)
        seen: set[str] = set()
        mapping = dict(self.mappings)
        while current in mapping and current not in seen:
            seen.add(current)
            current = mapping[current]
        return current

    def map_tags(self, tags: Any) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.map_tag(str(tag)) for tag in tags if str(tag).strip()))

    def is_withdrawn(self, tag: str) -> bool:
        return str(tag) in dict(self.mappings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "generation": self.generation,
            "active_corrections": [item.to_dict() for item in self.active_corrections],
            "mappings": [{"old_device_tag": old, "new_device_tag": new} for old, new in self.mappings],
            "withdrawn_tags": list(self.withdrawn_tags),
            "corrected_tags": list(self.corrected_tags),
        }


@dataclass(frozen=True)
class SalvageSegment:
    """一条答复中单个证据句（锚点）的设备依赖与可复用裁决。"""

    segment_id: str
    entry_id: str
    turn_no: int
    anchor_index: int
    clause_id: str
    procedure_code: str
    version_label: str
    clause_no: str
    sentence: str
    device_tags: tuple[str, ...]
    confirmed_tags_hit: tuple[str, ...]
    withdrawn_tags_hit: tuple[str, ...]
    verdict: str
    quarantine_reasons: tuple[str, ...]
    void_ids: tuple[str, ...] = ()
    char_length: int = 0

    @property
    def usable(self) -> bool:
        return self.verdict == SEGMENT_USABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "entry_id": self.entry_id,
            "turn_no": self.turn_no,
            "anchor_index": self.anchor_index,
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "clause_no": self.clause_no,
            "sentence": self.sentence,
            "device_tags": list(self.device_tags),
            "confirmed_tags_hit": list(self.confirmed_tags_hit),
            "withdrawn_tags_hit": list(self.withdrawn_tags_hit),
            "verdict": self.verdict,
            "usable": self.usable,
            "quarantine_reasons": list(self.quarantine_reasons),
            "void_ids": list(self.void_ids),
            "char_length": self.char_length,
        }


@dataclass(frozen=True)
class AnswerSalvage:
    """单条台账答复的残存内容评估。"""

    entry_id: str
    session_id: str
    turn_no: int
    answer_status: str
    verdict: str
    total_segments: int
    usable_segments: tuple[SalvageSegment, ...]
    quarantined_segments: tuple[SalvageSegment, ...]
    usable_segment_ratio: float
    usable_char_ratio: float
    reusable_clause_ids: tuple[str, ...]
    reusable_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "answer_status": self.answer_status,
            "verdict": self.verdict,
            "total_segments": self.total_segments,
            "usable_segment_count": len(self.usable_segments),
            "quarantined_segment_count": len(self.quarantined_segments),
            "usable_segment_ratio": round(self.usable_segment_ratio, 4),
            "usable_char_ratio": round(self.usable_char_ratio, 4),
            "reusable_clause_ids": list(self.reusable_clause_ids),
            "reusable_text": self.reusable_text,
            "usable_segments": [item.to_dict() for item in self.usable_segments],
            "quarantined_segments": [item.to_dict() for item in self.quarantined_segments],
        }


@dataclass(frozen=True)
class SessionSalvageReport:
    """整个会话在当前纠错状态下，历史答复还有多少内容可用于后续追问。"""

    session_id: str
    reference_generation: int
    active_corrections: tuple[DeviceCorrection, ...]
    withdrawn_tags: tuple[str, ...]
    confirmed_tags: tuple[str, ...]
    answers: tuple[AnswerSalvage, ...]
    total_segments: int
    usable_segments: int
    quarantined_segments: int
    usable_segment_ratio: float
    usable_char_ratio: float
    reusable_clause_ids: tuple[str, ...]
    excluded_clause_ids: tuple[str, ...]

    def answer_for_entry(self, entry_id: str) -> AnswerSalvage | None:
        for answer in self.answers:
            if answer.entry_id == entry_id:
                return answer
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "reference_generation": self.reference_generation,
            "active_corrections": [item.to_dict() for item in self.active_corrections],
            "withdrawn_tags": list(self.withdrawn_tags),
            "confirmed_tags": list(self.confirmed_tags),
            "answers": [item.to_dict() for item in self.answers],
            "total_segments": self.total_segments,
            "usable_segments": self.usable_segments,
            "quarantined_segments": self.quarantined_segments,
            "usable_segment_ratio": round(self.usable_segment_ratio, 4),
            "usable_char_ratio": round(self.usable_char_ratio, 4),
            "reusable_clause_ids": list(self.reusable_clause_ids),
            "excluded_clause_ids": list(self.excluded_clause_ids),
        }


@dataclass(frozen=True)
class CorrectionImpactReport:
    """应用一次设备纠错后的完整影响面报告。"""

    correction: DeviceCorrection
    reference_state: ReferenceState
    voided_records: tuple[CitationVoidRecord, ...]
    affected_entry_ids: tuple[str, ...]
    ledger_entry_count: int
    ledger_preserved: bool
    salvage: SessionSalvageReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction": self.correction.to_dict(),
            "reference_state": self.reference_state.to_dict(),
            "voided_records": [item.to_dict() for item in self.voided_records],
            "voided_count": len(self.voided_records),
            "affected_entry_ids": list(self.affected_entry_ids),
            "ledger_entry_count": self.ledger_entry_count,
            "ledger_preserved": self.ledger_preserved,
            "salvage": self.salvage.to_dict(),
        }


@dataclass(frozen=True)
class UndoCorrectionReport:
    """撤销纠错后的指代恢复与作废引证重检报告。"""

    correction: DeviceCorrection
    reference_state: ReferenceState
    restored_reference_tags: tuple[str, ...]
    recheck_results: tuple[VoidRecheckResult, ...]
    salvage: SessionSalvageReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "correction": self.correction.to_dict(),
            "reference_state": self.reference_state.to_dict(),
            "restored_reference_tags": list(self.restored_reference_tags),
            "recheck_results": [item.to_dict() for item in self.recheck_results],
            "recheck_passed_count": sum(1 for item in self.recheck_results if item.passed),
            "recheck_failed_count": sum(1 for item in self.recheck_results if not item.passed),
            "salvage": self.salvage.to_dict(),
        }


@dataclass(frozen=True)
class FollowupContextProjection:
    """按当前指代状态投影后的后续追问上下文。"""

    session_id: str
    reference_generation: int
    history: tuple[Any, ...]
    carry_forward_tags: tuple[str, ...]
    reusable_clause_ids: tuple[str, ...]
    excluded_segment_refs: tuple[dict[str, Any], ...]
    salvage: SessionSalvageReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "reference_generation": self.reference_generation,
            "history": [record.to_dict() for record in self.history],
            "carry_forward_tags": list(self.carry_forward_tags),
            "reusable_clause_ids": list(self.reusable_clause_ids),
            "excluded_segment_refs": list(self.excluded_segment_refs),
            "salvage": self.salvage.to_dict(),
        }
