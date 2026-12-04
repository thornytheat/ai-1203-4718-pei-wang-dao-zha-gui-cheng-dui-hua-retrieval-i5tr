"""设备指代纠错服务（M8）。

实现题目要求的六类安全语义：

1. **认错设备可纠正**：``apply_correction`` 以会话+轮次为作用域登记
   ``old_device_tag -> new_device_tag`` 纠错事件，带会话内单调屏障世代。
2. **沿用旧指代的引证作废、台账不删原答复**：纠错只向 ``citation_voids``
   覆盖表写入作废记录；``switch_rag_journal`` 原行、原答复文本与原引证
   JSON 原样保留，导出快照仍包含原答复。
3. **并发追问以纠错生效点为界**：``ReferenceState.generation`` 是纠错屏障；
   追问在准备阶段快照世代，在答复发出（台账追加）前于会话锁内比对，
   世代前进则按新指代整轮重算，保证“纠错生效后才发出的答复不再用旧指代”。
4. **撤销纠错恢复原指代，但失效条款仍须重检**：``undo_correction`` 把纠错
   置为 UNDONE 并推进屏障，映射回到旧标签；其作废引证逐条交给
   ``StaleCitationReaper``（或内置等价核查）重检，通过才恢复，否则继续隔离。
5. **混合依赖答复的残存评估**：逐锚点解析条款设备标签与原文设备实体，
   判定每条证据句对“已确认设备 / 被撤旧设备”的依赖，输出
   ``SessionSalvageReport``（可用段数占比、字符占比、可复用文本与条款）。
6. **后续追问只携带残存依据**：``project_history_records`` /
   ``build_projection`` 把历史台账按当前指代映射投影，并只保留抢救可用
   条款；``gate_answer_against_reference`` 对新答复做最后一道设备依赖
   闸门，确保被撤依据不会被重新带回。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from grid_dispatch_rag.grounded_answer_synth import GroundedAnswer
from grid_dispatch_rag.grounded_answer_synth.service import render_anchor_lines
from grid_dispatch_rag.procedure_ver_index import ProcedureVersionIndex
from grid_dispatch_rag.procedure_ver_index.contracts import parse_iso_utc
from grid_dispatch_rag.stale_citation_reaper import (
    HistoricalCitation,
    StaleCitationReaper,
)
from grid_dispatch_rag.substation_acl_store import SubstationAclStore
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal
from grid_dispatch_rag.turn_context_resolver import (
    DialogTurnRecord,
    OffsetPreservingTokenizer,
    ResolvedQuery,
)

from grid_dispatch_rag.device_correction.contracts import (
    ANSWER_FULLY_USABLE,
    ANSWER_FULLY_WITHDRAWN,
    ANSWER_NO_ANCHORS,
    ANSWER_PARTIALLY_USABLE,
    CONFIRMATION_CONFIRMED,
    CORRECTION_APPLIED,
    CORRECTION_UNDONE,
    REASON_CITATION_VOIDED,
    REASON_CLAUSE_NOT_CURRENT,
    REASON_DEVICE_WITHDRAWN,
    REASON_MIXED_DEPENDENCY,
    REASON_RECHECK_FAILED,
    SEGMENT_QUARANTINED,
    SEGMENT_USABLE,
    VOID_RECHECK_FAILED,
    VOID_RECHECK_PASSED,
    VOID_VOID,
    CitationVoidRecord,
    CorrectionConflictError,
    CorrectionImpactReport,
    CorrectionNotFoundError,
    DeviceCorrection,
    DeviceConfirmation,
    DeviceCorrectionError,
    FollowupContextProjection,
    ReferenceState,
    SalvageSegment,
    AnswerSalvage,
    SessionSalvageReport,
    UndoCorrectionReport,
    VoidRecheckResult,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def remap_resolved_query(
    resolved: ResolvedQuery,
    state: ReferenceState,
    *,
    tokenizer: OffsetPreservingTokenizer | None = None,
) -> ResolvedQuery:
    """按当前生效纠错映射改写已解析查询（标签、原文表面、实体与指代锚点）。"""
    if not state.mappings:
        return resolved

    tokenizer = tokenizer or OffsetPreservingTokenizer()
    active = list(state.active_corrections)

    # 1) 改写查询文本中的旧表面文本 / 旧规范标签（长串优先，避免子串误伤）。
    rewritten = resolved.rewritten_query
    replacements: list[tuple[str, str]] = []
    for correction in active:
        if correction.old_surface_text and correction.new_surface_text:
            replacements.append((correction.old_surface_text, correction.new_surface_text))
        if correction.old_device_tag and correction.new_device_tag:
            replacements.append((correction.old_device_tag, correction.new_device_tag))
    for old, new in sorted(replacements, key=lambda item: -len(item[0])):
        if old and old != new and old in rewritten:
            rewritten = rewritten.replace(old, new)

    _, _, rewritten_spans = tokenizer.tokenize(rewritten)
    rewritten_tokens = tuple(span.token for span in rewritten_spans)
    equipment_tags = state.map_tags(resolved.equipment_tags)

    # 2) 实体规范标签与表面文本跟随映射。
    entities: list[Any] = []
    for entity in resolved.entities:
        canonical_tag = state.map_tag(entity.canonical_tag)
        surface_text = entity.surface_text
        for correction in active:
            if (
                correction.old_surface_text
                and correction.new_surface_text
                and surface_text == correction.old_surface_text
            ):
                surface_text = correction.new_surface_text
                break
        if canonical_tag != entity.canonical_tag or surface_text != entity.surface_text:
            entities.append(replace(entity, canonical_tag=canonical_tag, surface_text=surface_text))
        else:
            entities.append(entity)

    # 3) 指代消解结果可能是规范标签（历史投影锚点）或原文表面，逐一跟随。
    coreferences: list[Any] = []
    mapping = dict(state.mappings)
    for coref in resolved.coreferences:
        resolved_entity = coref.resolved_entity
        mapped = state.map_tag(resolved_entity) if resolved_entity in mapping else resolved_entity
        if mapped == resolved_entity:
            for correction in active:
                if (
                    correction.old_surface_text
                    and correction.new_surface_text
                    and resolved_entity == correction.old_surface_text
                ):
                    mapped = correction.new_surface_text
                    break
        if mapped != coref.resolved_entity:
            coreferences.append(replace(coref, resolved_entity=mapped))
        else:
            coreferences.append(coref)

    return replace(
        resolved,
        rewritten_query=rewritten,
        rewritten_tokens=rewritten_tokens,
        equipment_tags=equipment_tags,
        entities=tuple(entities),
        coreferences=tuple(coreferences),
    )


class DeviceCorrectionService:
    """设备指代纠错、引证作废覆盖、撤销重检与答复残存评估（M8）。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        journal: SwitchRagJournal,
        proc_index: ProcedureVersionIndex,
        acl_store: SubstationAclStore | None = None,
        reaper: StaleCitationReaper | None = None,
        tokenizer: OffsetPreservingTokenizer | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._journal = journal
        self._proc_index = proc_index
        self._acl_store = acl_store
        self._reaper = reaper
        self._tokenizer = tokenizer or OffsetPreservingTokenizer()
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.RLock] = {}
        self._init_schema()

    # ------------------------------------------------------------------ 存储

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS device_reference_barrier (
                    session_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS device_corrections (
                    correction_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    target_turn_no INTEGER NOT NULL,
                    operator_id TEXT NOT NULL DEFAULT '',
                    old_device_tag TEXT NOT NULL,
                    new_device_tag TEXT NOT NULL,
                    old_surface_text TEXT NOT NULL DEFAULT '',
                    new_surface_text TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    applied_at TEXT NOT NULL,
                    undone_at TEXT,
                    undo_reason TEXT NOT NULL DEFAULT '',
                    undo_generation INTEGER
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_device_corr_seq
                    ON device_corrections(session_id, seq);
                CREATE INDEX IF NOT EXISTS idx_device_corr_session
                    ON device_corrections(session_id, status);

                CREATE TABLE IF NOT EXISTS device_confirmations (
                    confirmation_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    device_tag TEXT NOT NULL,
                    surface_text TEXT NOT NULL DEFAULT '',
                    turn_no INTEGER,
                    operator_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_device_conf_active
                    ON device_confirmations(session_id, device_tag) WHERE status = 'CONFIRMED';

                CREATE TABLE IF NOT EXISTS citation_voids (
                    void_id TEXT PRIMARY KEY,
                    correction_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    entry_id TEXT NOT NULL,
                    turn_no INTEGER NOT NULL,
                    anchor_index INTEGER NOT NULL,
                    clause_id TEXT NOT NULL,
                    procedure_code TEXT NOT NULL DEFAULT '',
                    version_label TEXT NOT NULL DEFAULT '',
                    dependent_device_tags_json TEXT NOT NULL DEFAULT '[]',
                    withdrawn_tag TEXT NOT NULL,
                    void_code TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    rechecked_at TEXT,
                    recheck_reason TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_void_session_status
                    ON citation_voids(session_id, status);
                CREATE INDEX IF NOT EXISTS idx_void_correction
                    ON citation_voids(correction_id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_void_segment_unique
                    ON citation_voids(correction_id, entry_id, anchor_index, clause_id);
                """
            )

    def session_lock(self, session_id: str) -> threading.RLock:
        """同会话纠错提交与答复发出临界区的进程内串行锁。"""
        with self._locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.RLock()
                self._session_locks[session_id] = lock
            return lock

    # ----------------------------------------------------------- 屏障世代

    def snapshot_generation(self, session_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT generation FROM device_reference_barrier WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return int(row["generation"]) if row is not None else 0

    def _bump_generation(self, conn: sqlite3.Connection, session_id: str) -> int:
        now = _utc_now_iso()
        conn.execute(
            """
            INSERT INTO device_reference_barrier (session_id, generation, updated_at)
            VALUES (?, 1, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                generation = generation + 1,
                updated_at = excluded.updated_at
            """,
            (session_id, now),
        )
        row = conn.execute(
            "SELECT generation FROM device_reference_barrier WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["generation"])

    # ------------------------------------------------------------- 设备确认

    def confirm_devices(
        self,
        *,
        session_id: str,
        device_tags: Sequence[str],
        operator_id: str = "",
        turn_no: int | None = None,
        surface_by_tag: Mapping[str, str] | None = None,
    ) -> list[DeviceConfirmation]:
        """登记值班员已核对确认的设备；同会话同标签重复确认幂等返回原记录。"""
        tags = tuple(dict.fromkeys(str(tag).strip() for tag in device_tags if str(tag).strip()))
        if not tags:
            raise DeviceCorrectionError("确认设备标签不能为空")
        surface_by_tag = surface_by_tag or {}
        results: list[DeviceConfirmation] = []
        now = _utc_now_iso()
        with self._connect() as conn:
            for tag in tags:
                row = conn.execute(
                    """
                    SELECT * FROM device_confirmations
                    WHERE session_id = ? AND device_tag = ? AND status = 'CONFIRMED'
                    """,
                    (session_id, tag),
                ).fetchone()
                if row is not None:
                    results.append(self._row_to_confirmation(row))
                    continue
                confirmation = DeviceConfirmation(
                    confirmation_id=_new_id("CONF"),
                    session_id=session_id,
                    device_tag=tag,
                    surface_text=str(surface_by_tag.get(tag, "")),
                    turn_no=turn_no,
                    operator_id=operator_id,
                    status=CONFIRMATION_CONFIRMED,
                    created_at=now,
                )
                conn.execute(
                    """
                    INSERT INTO device_confirmations (
                        confirmation_id, session_id, device_tag, surface_text, turn_no,
                        operator_id, status, created_at, revoked_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        confirmation.confirmation_id,
                        confirmation.session_id,
                        confirmation.device_tag,
                        confirmation.surface_text,
                        confirmation.turn_no,
                        confirmation.operator_id,
                        confirmation.status,
                        confirmation.created_at,
                    ),
                )
                results.append(confirmation)
        return results

    def list_confirmations(self, session_id: str, *, active_only: bool = True) -> list[DeviceConfirmation]:
        sql = "SELECT * FROM device_confirmations WHERE session_id = ?"
        if active_only:
            sql += " AND status = 'CONFIRMED'"
        sql += " ORDER BY created_at ASC, confirmation_id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, (session_id,)).fetchall()
        return [self._row_to_confirmation(row) for row in rows]

    def confirmed_tags(self, session_id: str) -> tuple[str, ...]:
        return tuple(item.device_tag for item in self.list_confirmations(session_id))

    # ------------------------------------------------------------- 纠错事件

    def apply_correction(
        self,
        *,
        session_id: str,
        target_turn_no: int,
        old_device_tag: str,
        new_device_tag: str,
        operator_id: str = "",
        old_surface_text: str = "",
        new_surface_text: str = "",
        reason: str = "",
        expected_generation: int | None = None,
    ) -> CorrectionImpactReport:
        """对某一轮的设备认错登记纠正，并作废所有沿用旧指代的引证。

        台账答复与引证不删除、不改写；作废事实写入 ``citation_voids``。
        """
        old_tag = str(old_device_tag).strip()
        new_tag = str(new_device_tag).strip()
        if not old_tag or not new_tag:
            raise DeviceCorrectionError("旧设备标签与新设备标签均不能为空")
        if old_tag == new_tag:
            raise DeviceCorrectionError("纠错前后的设备指代不能相同")
        target_turn_no = int(target_turn_no)
        if target_turn_no < 1:
            raise DeviceCorrectionError("target_turn_no 必须 >= 1")

        with self.session_lock(session_id):
            current_gen = self.snapshot_generation(session_id)
            if expected_generation is not None and int(expected_generation) != current_gen:
                raise CorrectionConflictError(session_id, int(expected_generation), current_gen)

            entries = self._journal.list_entries(session_id=session_id)
            target_entry = next((entry for entry in entries if entry.turn_no == target_turn_no), None)
            if target_entry is None:
                raise DeviceCorrectionError(
                    f"会话 {session_id} 不存在第 {target_turn_no} 轮台账记录，无法对该轮设备纠错"
                )

            # 重复生效的同一纠错直接拒绝，避免重复作废覆盖。
            duplicate = self._find_active_duplicate(session_id, target_turn_no, old_tag, new_tag)
            if duplicate is not None:
                raise DeviceCorrectionError(
                    f"相同设备纠错已生效（{duplicate.correction_id}），请勿重复提交；"
                    "如需改判请先撤销原纠错"
                )

            now = _utc_now_iso()
            correction_id = _new_id("CORR")
            void_plan = self._build_void_plan(
                session_id=session_id,
                correction_id=correction_id,
                old_tag=old_tag,
                entries=entries,
            )

            with self._connect() as conn:
                generation = self._bump_generation(conn, session_id)
                correction = DeviceCorrection(
                    correction_id=correction_id,
                    session_id=session_id,
                    seq=generation,
                    target_turn_no=target_turn_no,
                    operator_id=operator_id,
                    old_device_tag=old_tag,
                    new_device_tag=new_tag,
                    old_surface_text=old_surface_text,
                    new_surface_text=new_surface_text,
                    reason=reason,
                    status=CORRECTION_APPLIED,
                    created_at=now,
                    applied_at=now,
                )
                conn.execute(
                    """
                    INSERT INTO device_corrections (
                        correction_id, session_id, seq, target_turn_no, operator_id,
                        old_device_tag, new_device_tag, old_surface_text, new_surface_text,
                        reason, status, created_at, applied_at, undone_at, undo_reason,
                        undo_generation
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '', NULL)
                    """,
                    (
                        correction.correction_id,
                        correction.session_id,
                        correction.seq,
                        correction.target_turn_no,
                        correction.operator_id,
                        correction.old_device_tag,
                        correction.new_device_tag,
                        correction.old_surface_text,
                        correction.new_surface_text,
                        correction.reason,
                        correction.status,
                        correction.created_at,
                        correction.applied_at,
                    ),
                )
                for record in void_plan:
                    conn.execute(
                        """
                        INSERT INTO citation_voids (
                            void_id, correction_id, session_id, entry_id, turn_no,
                            anchor_index, clause_id, procedure_code, version_label,
                            dependent_device_tags_json, withdrawn_tag, void_code,
                            status, detail, created_at, rechecked_at, recheck_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '')
                        """,
                        (
                            record.void_id,
                            record.correction_id,
                            record.session_id,
                            record.entry_id,
                            record.turn_no,
                            record.anchor_index,
                            record.clause_id,
                            record.procedure_code,
                            record.version_label,
                            json.dumps(list(record.dependent_device_tags), ensure_ascii=False),
                            record.withdrawn_tag,
                            record.void_code,
                            record.status,
                            record.detail,
                            record.created_at,
                        ),
                    )

            state = self.reference_state(session_id)
            salvage = self.build_salvage_report(
                session_id,
                operator_id=operator_id or target_entry.operator_id,
            )
            affected = tuple(dict.fromkeys(record.entry_id for record in void_plan))
            return CorrectionImpactReport(
                correction=correction,
                reference_state=state,
                voided_records=tuple(void_plan),
                affected_entry_ids=affected,
                ledger_entry_count=len(entries),
                ledger_preserved=True,
                salvage=salvage,
            )

    def undo_correction(
        self,
        correction_id: str,
        *,
        undo_reason: str = "值班员复核后撤销设备纠错，恢复原指代",
        operator_id: str = "",
        as_of: str | None = None,
    ) -> UndoCorrectionReport:
        """撤销纠错：恢复原指代映射；作废引证必须重检现行有效性后才可恢复。"""
        correction = self.get_correction(correction_id)
        if correction is None:
            raise CorrectionNotFoundError(correction_id)
        if correction.status == CORRECTION_UNDONE:
            raise DeviceCorrectionError(f"纠错 {correction_id} 已撤销，不能重复撤销")

        session_id = correction.session_id
        with self.session_lock(session_id):
            now = _utc_now_iso()
            with self._connect() as conn:
                generation = self._bump_generation(conn, session_id)
                cursor = conn.execute(
                    """
                    UPDATE device_corrections
                    SET status = ?, undone_at = ?, undo_reason = ?, undo_generation = ?
                    WHERE correction_id = ? AND status = ?
                    """,
                    (CORRECTION_UNDONE, now, undo_reason, generation, correction_id, CORRECTION_APPLIED),
                )
                if cursor.rowcount != 1:
                    raise DeviceCorrectionError(f"纠错 {correction_id} 状态已变化，撤销失败")
                # 必须在同一写事务内回读，避免新连接读到提交前的旧状态。
                row = conn.execute(
                    "SELECT * FROM device_corrections WHERE correction_id = ?",
                    (correction_id,),
                ).fetchone()
                updated = self._row_to_correction(row)

            recheck_results = self.recheck_voided_citations(
                session_id=session_id,
                correction_id=correction_id,
                operator_id=operator_id or correction.operator_id,
                as_of=as_of,
            )
            state = self.reference_state(session_id)
            salvage = self.build_salvage_report(
                session_id,
                operator_id=operator_id or correction.operator_id,
                as_of=as_of,
            )
            restored = (correction.old_device_tag,)
            return UndoCorrectionReport(
                correction=updated,
                reference_state=state,
                restored_reference_tags=restored,
                recheck_results=tuple(recheck_results),
                salvage=salvage,
            )

    def get_correction(self, correction_id: str) -> DeviceCorrection | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM device_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
        return self._row_to_correction(row) if row is not None else None

    def list_corrections(self, session_id: str) -> list[DeviceCorrection]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM device_corrections WHERE session_id = ? ORDER BY seq ASC, created_at ASC",
                (session_id,),
            ).fetchall()
        return [self._row_to_correction(row) for row in rows]

    def _find_active_duplicate(
        self,
        session_id: str,
        target_turn_no: int,
        old_tag: str,
        new_tag: str,
    ) -> DeviceCorrection | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM device_corrections
                WHERE session_id = ? AND target_turn_no = ?
                  AND old_device_tag = ? AND new_device_tag = ? AND status = 'APPLIED'
                LIMIT 1
                """,
                (session_id, target_turn_no, old_tag, new_tag),
            ).fetchone()
        return self._row_to_correction(row) if row is not None else None

    def reference_state(self, session_id: str) -> ReferenceState:
        corrections = tuple(c for c in self.list_corrections(session_id) if c.active)
        mappings = tuple((c.old_device_tag, c.new_device_tag) for c in corrections)
        return ReferenceState(
            session_id=session_id,
            generation=self.snapshot_generation(session_id),
            active_corrections=corrections,
            mappings=mappings,
        )

    # ------------------------------------------------------------- 作废覆盖

    def list_voids(
        self,
        session_id: str,
        *,
        correction_id: str | None = None,
        status: str | None = None,
    ) -> list[CitationVoidRecord]:
        sql = "SELECT * FROM citation_voids WHERE session_id = ?"
        params: list[object] = [session_id]
        if correction_id:
            sql += " AND correction_id = ?"
            params.append(correction_id)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at ASC, void_id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_void(row) for row in rows]

    def _build_void_plan(
        self,
        *,
        session_id: str,
        correction_id: str,
        old_tag: str,
        entries: Sequence[Any],
    ) -> list[CitationVoidRecord]:
        """扫描台账全部引证实例，找出设备依赖包含被撤旧标签的锚点。"""
        now = _utc_now_iso()
        plan: list[CitationVoidRecord] = []
        for entry in entries:
            for anchor_index, citation in enumerate(entry.citations):
                clause_id = str(citation.get("clause_id", "")).strip()
                if not clause_id:
                    continue
                sentence = str(citation.get("sentence", ""))
                tags = self.segment_device_tags(clause_id, sentence)
                if old_tag not in tags:
                    continue
                plan.append(
                    CitationVoidRecord(
                        void_id=_new_id("VOID"),
                        correction_id=correction_id,
                        session_id=session_id,
                        entry_id=entry.entry_id,
                        turn_no=entry.turn_no,
                        anchor_index=anchor_index,
                        clause_id=clause_id,
                        procedure_code=str(citation.get("procedure_code", "")),
                        version_label=str(citation.get("version_label", "")),
                        dependent_device_tags=tuple(tags),
                        withdrawn_tag=old_tag,
                        void_code=REASON_DEVICE_WITHDRAWN,
                        status=VOID_VOID,
                        detail=(
                            f"第{entry.turn_no}轮答复锚点#{anchor_index} 引用条款 {clause_id} "
                            f"的设备依赖包含被纠错撤掉的旧指代 {old_tag}，该引证作废；"
                            "原答复保留在审计台账中"
                        ),
                        created_at=now,
                    )
                )
        return plan

    def segment_device_tags(self, clause_id: str, sentence: str = "") -> tuple[str, ...]:
        """合并条款登记设备标签与证据原文中抽取出的设备规范标签。"""
        tags: list[str] = []
        clause_doc = self._proc_index.get_clause_document(clause_id)
        if clause_doc is not None:
            tags.extend(clause_doc.equipment_tags)
        if sentence:
            try:
                normalized, offsets, _ = self._tokenizer.normalize_with_offsets(sentence)
                entities = self._tokenizer.extract_entities(sentence, normalized, offsets)
                tags.extend(entity.canonical_tag for entity in entities)
            except Exception:  # 实体抽取失败不应阻断纠错裁决
                pass
        return tuple(dict.fromkeys(tag for tag in tags if tag))

    # ------------------------------------------------------------- 重检

    def recheck_voided_citations(
        self,
        *,
        session_id: str,
        correction_id: str | None = None,
        operator_id: str | None = None,
        as_of: str | None = None,
    ) -> list[VoidRecheckResult]:
        """对作废引证逐条重检现行版本/时间窗/授权/配置；通过才恢复为可用。"""
        with self.session_lock(session_id):
            voids = self.list_voids(session_id, correction_id=correction_id)
            results: list[VoidRecheckResult] = []
            for void in voids:
                entry = self._journal.get_entry(void.entry_id)
                if entry is None:
                    result = VoidRecheckResult(
                        void_id=void.void_id,
                        correction_id=void.correction_id,
                        clause_id=void.clause_id,
                        status=VOID_RECHECK_FAILED,
                        passed=False,
                        reasons=(f"台账答复 {void.entry_id} 已不存在",),
                    )
                    self._update_void_recheck(void.void_id, VOID_RECHECK_FAILED, result.reasons[0])
                    results.append(result)
                    continue

                hc = self._historical_citation_from_void(void, entry)
                op_id = operator_id or entry.operator_id
                passed, codes, reasons = self._inspect_citation(hc, op_id, as_of, entry.config_hash)
                status = VOID_RECHECK_PASSED if passed else VOID_RECHECK_FAILED
                reason_text = "；".join(reasons)
                self._update_void_recheck(void.void_id, status, reason_text)
                results.append(
                    VoidRecheckResult(
                        void_id=void.void_id,
                        correction_id=void.correction_id,
                        clause_id=void.clause_id,
                        status=status,
                        passed=passed,
                        reasons=tuple(reasons),
                        invalidation_codes=tuple(codes),
                    )
                )
            return results

    def _historical_citation_from_void(self, void: CitationVoidRecord, entry: Any) -> HistoricalCitation:
        status_row = self._proc_index.get_clause_status(void.clause_id)
        category = str(status_row["category"]) if status_row else "BUS_TRANSFER"
        clearance = str(status_row["clearance"]) if status_row else "STATION_OPS"
        substation = str(status_row["substation_id"]) if status_row else entry.substation_id
        return HistoricalCitation(
            clause_id=void.clause_id,
            procedure_code=void.procedure_code or str(status_row["procedure_code"] if status_row else ""),
            version_label=void.version_label or str(status_row["version_label"] if status_row else ""),
            substation_id=substation,
            category=category,
            clearance=clearance,
            cited_turn_no=void.turn_no,
            acl_generation=entry.acl_generation,
            index_generation=entry.index_generation,
            config_hash=entry.config_hash,
        )

    def _inspect_citation(
        self,
        citation: HistoricalCitation,
        operator_id: str,
        as_of: str | None,
        current_config_hash: str,
    ) -> tuple[bool, list[str], list[str]]:
        """优先复用 M5 重检器；未注入时执行等价的内置现行性核查。"""
        if self._reaper is not None:
            stale_notices, retained = self._reaper.inspect_historical_citations(
                [citation],
                operator_id=operator_id,
                current_config_hash=current_config_hash,
                as_of=as_of,
            )
            if citation.clause_id in retained:
                return True, [], []
            notice = next((n for n in stale_notices if n.clause_id == citation.clause_id), None)
            if notice is not None:
                return False, [notice.invalidation_code], [notice.detail]
            return False, ["RECHECK_UNRESOLVED"], ["重检未给出保留结论"]

        # 内置等价核查（无 M5 依赖时的轻量路径）。
        codes: list[str] = []
        reasons: list[str] = []
        status_row = self._proc_index.get_clause_status(citation.clause_id)
        if status_row is None:
            return False, ["CLAUSE_MISSING"], ["条款已从版本库移除"]
        proc_status = str(status_row["status"])
        if proc_status != "ACTIVE":
            codes.append(f"PROCEDURE_{proc_status}")
            reasons.append(f"规程状态为 {proc_status}")
        target_dt = parse_iso_utc(as_of) if as_of else datetime.now(timezone.utc)
        eff_from = parse_iso_utc(str(status_row["effective_from"]))
        eff_to = parse_iso_utc(status_row["effective_to"])
        if target_dt is not None and (
            (eff_from is not None and target_dt < eff_from)
            or (eff_to is not None and target_dt >= eff_to)
        ):
            codes.append("EFFECTIVE_WINDOW_EXPIRED")
            reasons.append("条款超出左闭右开有效时间窗")
        if self._acl_store is not None:
            decision = self._acl_store.evaluate_access(
                operator_id=operator_id,
                substation_id=str(status_row["substation_id"]),
                category=str(status_row["category"]),
                requested_clearance=str(status_row["clearance"]),
            )
            if not decision.allowed:
                codes.append("ACL_REVOKED")
                reasons.append(decision.reason)
        if citation.config_hash != current_config_hash:
            codes.append("CONFIG_DRIFT")
            reasons.append("检索配置哈希漂移")
        return (not codes), codes, reasons

    def _update_void_recheck(self, void_id: str, status: str, reason: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE citation_voids
                SET status = ?, rechecked_at = ?, recheck_reason = ?
                WHERE void_id = ?
                """,
                (status, _utc_now_iso(), reason, void_id),
            )

    # ------------------------------------------------------------- 残存评估

    def build_salvage_report(
        self,
        session_id: str,
        *,
        operator_id: str | None = None,
        as_of: str | None = None,
    ) -> SessionSalvageReport:
        """逐答复、逐锚点判定设备依赖，量化仍可用于后续追问的内容。"""
        state = self.reference_state(session_id)
        confirmed = tuple(item.device_tag for item in self.list_confirmations(session_id))
        confirm_set = set(confirmed)
        corrections = self.list_corrections(session_id)
        correction_status = {item.correction_id: item.status for item in corrections}
        voids = self.list_voids(session_id)
        voids_by_segment: dict[tuple[str, int], list[CitationVoidRecord]] = {}
        for void in voids:
            voids_by_segment.setdefault(void.segment_key(), []).append(void)

        answers: list[AnswerSalvage] = []
        total_segments = 0
        total_usable = 0
        total_chars = 0
        usable_chars = 0
        reusable_clause_ids: list[str] = []
        excluded_clause_ids: list[str] = []
        for entry in self._journal.list_entries(session_id=session_id):
            usable_segments: list[SalvageSegment] = []
            quarantined_segments: list[SalvageSegment] = []
            entry_chars = 0
            entry_usable_chars = 0

            for anchor_index, citation in enumerate(entry.citations):
                clause_id = str(citation.get("clause_id", "")).strip()
                sentence = str(citation.get("sentence", ""))
                tags = self.segment_device_tags(clause_id, sentence)
                withdrawn_hit = tuple(tag for tag in tags if state.is_withdrawn(tag))
                confirmed_hit = tuple(tag for tag in tags if tag in confirm_set)
                linked_voids = voids_by_segment.get((entry.entry_id, anchor_index), [])

                reasons: list[str] = []
                void_ids: list[str] = []
                for void in linked_voids:
                    void_ids.append(void.void_id)
                    correction_active = correction_status.get(void.correction_id) == CORRECTION_APPLIED
                    if void.status == VOID_VOID and correction_active:
                        reasons.append(REASON_CITATION_VOIDED)
                    elif void.status == VOID_RECHECK_FAILED:
                        reasons.append(REASON_RECHECK_FAILED)
                    # RECHECK_PASSED 的覆盖记录不再阻断（重检已恢复）。

                if withdrawn_hit:
                    if confirmed_hit:
                        reasons.append(REASON_MIXED_DEPENDENCY)
                    reasons.append(REASON_DEVICE_WITHDRAWN)

                if clause_id:
                    current, _codes, cur_reasons = self._clause_current(
                        clause_id, operator_id or entry.operator_id, as_of
                    )
                    if not current:
                        reasons.append(REASON_CLAUSE_NOT_CURRENT)
                        reasons.extend(cur_reasons)

                verdict = SEGMENT_QUARANTINED if reasons else SEGMENT_USABLE
                segment = SalvageSegment(
                    segment_id=f"{entry.entry_id}#anchor-{anchor_index}",
                    entry_id=entry.entry_id,
                    turn_no=entry.turn_no,
                    anchor_index=anchor_index,
                    clause_id=clause_id,
                    procedure_code=str(citation.get("procedure_code", "")),
                    version_label=str(citation.get("version_label", "")),
                    clause_no=str(citation.get("clause_no", "")),
                    sentence=sentence,
                    device_tags=tuple(tags),
                    confirmed_tags_hit=confirmed_hit,
                    withdrawn_tags_hit=withdrawn_hit,
                    verdict=verdict,
                    quarantine_reasons=tuple(dict.fromkeys(reasons)),
                    void_ids=tuple(void_ids),
                    char_length=len(sentence),
                )
                entry_chars += len(sentence)
                total_segments += 1
                if segment.usable:
                    usable_segments.append(segment)
                    entry_usable_chars += len(sentence)
                    total_usable += 1
                    if clause_id and clause_id not in reusable_clause_ids:
                        reusable_clause_ids.append(clause_id)
                else:
                    quarantined_segments.append(segment)
                    if clause_id and clause_id not in excluded_clause_ids:
                        excluded_clause_ids.append(clause_id)

            total_chars += entry_chars
            usable_chars += entry_usable_chars
            if not entry.citations:
                verdict = ANSWER_NO_ANCHORS
                segment_ratio = 0.0
                char_ratio = 0.0
                reusable_text = ""
            elif not quarantined_segments:
                verdict = ANSWER_FULLY_USABLE
                segment_ratio = 1.0
                char_ratio = (entry_usable_chars / entry_chars) if entry_chars else 1.0
                reusable_text = self._render_salvage_text(usable_segments)
            elif not usable_segments:
                verdict = ANSWER_FULLY_WITHDRAWN
                segment_ratio = 0.0
                char_ratio = 0.0
                reusable_text = ""
            else:
                verdict = ANSWER_PARTIALLY_USABLE
                segment_ratio = len(usable_segments) / len(entry.citations)
                char_ratio = (entry_usable_chars / entry_chars) if entry_chars else 0.0
                reusable_text = self._render_salvage_text(usable_segments)

            answers.append(
                AnswerSalvage(
                    entry_id=entry.entry_id,
                    session_id=session_id,
                    turn_no=entry.turn_no,
                    answer_status=entry.answer_status,
                    verdict=verdict,
                    total_segments=len(entry.citations),
                    usable_segments=tuple(usable_segments),
                    quarantined_segments=tuple(quarantined_segments),
                    usable_segment_ratio=segment_ratio,
                    usable_char_ratio=char_ratio,
                    reusable_clause_ids=tuple(dict.fromkeys(s.clause_id for s in usable_segments if s.clause_id)),
                    reusable_text=reusable_text,
                )
            )

        report = SessionSalvageReport(
            session_id=session_id,
            reference_generation=state.generation,
            active_corrections=state.active_corrections,
            withdrawn_tags=state.withdrawn_tags,
            confirmed_tags=confirmed,
            answers=tuple(answers),
            total_segments=total_segments,
            usable_segments=total_usable,
            quarantined_segments=total_segments - total_usable,
            usable_segment_ratio=(total_usable / total_segments) if total_segments else 0.0,
            usable_char_ratio=(usable_chars / total_chars) if total_chars else 0.0,
            reusable_clause_ids=tuple(reusable_clause_ids),
            excluded_clause_ids=tuple(excluded_clause_ids),
        )
        return report

    def _clause_current(
        self,
        clause_id: str,
        operator_id: str,
        as_of: str | None,
    ) -> tuple[bool, list[str], list[str]]:
        status_row = self._proc_index.get_clause_status(clause_id)
        if status_row is None:
            return False, ["CLAUSE_MISSING"], ["条款已从版本库移除"]
        codes: list[str] = []
        reasons: list[str] = []
        proc_status = str(status_row["status"])
        if proc_status != "ACTIVE":
            codes.append(f"PROCEDURE_{proc_status}")
            reasons.append(f"规程状态={proc_status}")
        target_dt = parse_iso_utc(as_of) if as_of else datetime.now(timezone.utc)
        eff_from = parse_iso_utc(str(status_row["effective_from"]))
        eff_to = parse_iso_utc(status_row["effective_to"])
        if target_dt is not None and (
            (eff_from is not None and target_dt < eff_from)
            or (eff_to is not None and target_dt >= eff_to)
        ):
            codes.append("EFFECTIVE_WINDOW_EXPIRED")
            reasons.append("超出有效时间窗")
        if self._acl_store is not None and operator_id:
            decision = self._acl_store.evaluate_access(
                operator_id=operator_id,
                substation_id=str(status_row["substation_id"]),
                category=str(status_row["category"]),
                requested_clearance=str(status_row["clearance"]),
            )
            if not decision.allowed:
                codes.append("ACL_REVOKED")
                reasons.append(decision.reason)
        return (not codes), codes, reasons

    @staticmethod
    def _render_salvage_text(segments: Sequence[SalvageSegment]) -> str:
        lines = [
            f"{idx}. {segment.sentence} [依据 {segment.procedure_code} "
            f"{segment.version_label} 第{segment.clause_no}条]"
            for idx, segment in enumerate(segments, start=1)
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------- 追问投影

    def project_history_records(
        self,
        session_id: str,
        *,
        operator_id: str | None = None,
        as_of: str | None = None,
    ) -> list[DialogTurnRecord]:
        """把台账历史投影为下一轮指代消解可用的 ``DialogTurnRecord`` 列表。

        设备标签按当前纠错映射改写；``cited_clause_ids`` 只保留抢救评估中
        仍可用的条款，撤掉的旧依据不会经由历史上下文重新进入消解。
        """
        state = self.reference_state(session_id)
        salvage = self.build_salvage_report(session_id, operator_id=operator_id, as_of=as_of)
        salvage_by_entry = {answer.entry_id: answer for answer in salvage.answers}
        records: list[DialogTurnRecord] = []
        for entry in self._journal.list_entries(session_id=session_id):
            answer_salvage = salvage_by_entry.get(entry.entry_id)
            tags = state.map_tags(entry.equipment_tags)
            if answer_salvage is not None and entry.citations:
                cited = answer_salvage.reusable_clause_ids
            else:
                cited = entry.cited_clause_ids
            records.append(
                DialogTurnRecord(
                    turn_no=entry.turn_no,
                    raw_query=entry.raw_query,
                    rewritten_query=entry.rewritten_query,
                    equipment_tags=tuple(tags),
                    cited_clause_ids=tuple(cited),
                )
            )
        return records

    def build_projection(
        self,
        session_id: str,
        *,
        operator_id: str | None = None,
        as_of: str | None = None,
    ) -> FollowupContextProjection:
        state = self.reference_state(session_id)
        salvage = self.build_salvage_report(session_id, operator_id=operator_id, as_of=as_of)
        history = self.project_history_records(session_id, operator_id=operator_id, as_of=as_of)
        carry_tags: list[str] = []
        for record in history:
            for tag in record.equipment_tags:
                if tag not in carry_tags:
                    carry_tags.append(tag)
        excluded_refs = [
            {
                "segment_id": segment.segment_id,
                "entry_id": segment.entry_id,
                "turn_no": segment.turn_no,
                "clause_id": segment.clause_id,
                "withdrawn_tags_hit": list(segment.withdrawn_tags_hit),
                "quarantine_reasons": list(segment.quarantine_reasons),
            }
            for answer in salvage.answers
            for segment in answer.quarantined_segments
        ]
        return FollowupContextProjection(
            session_id=session_id,
            reference_generation=state.generation,
            history=tuple(history),
            carry_forward_tags=tuple(carry_tags),
            reusable_clause_ids=salvage.reusable_clause_ids,
            excluded_segment_refs=tuple(excluded_refs),
            salvage=salvage,
        )

    # ------------------------------------------------------------- 答复闸门

    def apply_reference_overrides(
        self,
        resolved: ResolvedQuery,
        state: ReferenceState,
    ) -> ResolvedQuery:
        """按给定当前指代状态改写已解析查询（供管道在屏障重算时调用）。"""
        return remap_resolved_query(resolved, state, tokenizer=self._tokenizer)

    def gate_answer_against_reference(
        self,
        answer: GroundedAnswer,
        state: ReferenceState,
    ) -> GroundedAnswer:
        """新答复发出前的设备依赖闸门：剔除任何依赖被撤旧设备的锚点。

        若全部锚点都依赖被撤依据，则显式转为无依据拒答，绝不把旧指代
        对应的条款写进新台账答复。
        """
        if not state.mappings or not answer.anchors:
            return answer

        kept: list[Any] = []
        removed_count = 0
        for anchor in answer.anchors:
            tags = self.segment_device_tags(anchor.clause_id, anchor.sentence)
            if any(state.is_withdrawn(tag) for tag in tags):
                removed_count += 1
                continue
            kept.append(anchor)

        if removed_count == 0:
            return answer
        if not kept:
            return GroundedAnswer(
                answer_status="ABSTAIN_NO_EVIDENCE",
                answer_text=(
                    "设备指代纠错生效后，本次答复的全部证据句都依赖已被撤掉的旧设备指代，"
                    "按安全规范不沿用旧依据；请以纠正后的设备重新发起核查或触发重检。"
                ),
                anchors=(),
                raw_logit=answer.raw_logit,
                uncalibrated_confidence=answer.uncalibrated_confidence,
                calibrated_confidence=answer.calibrated_confidence,
                ood_energy=answer.ood_energy,
                ood_rejected=False,
                abstention_reason="ALL_ANCHORS_DEPEND_ON_CORRECTED_DEVICE",
                stale_warning=answer.stale_warning,
                cited_clause_ids=(),
            )

        lines = render_anchor_lines(tuple(kept), answer.stale_warning)
        return replace(
            answer,
            answer_text="\n".join(lines),
            anchors=tuple(kept),
            cited_clause_ids=tuple(anchor.clause_id for anchor in kept),
        )

    # ------------------------------------------------------------- 视图与映射

    def session_view(self, session_id: str) -> dict[str, Any]:
        state = self.reference_state(session_id)
        return {
            "session_id": session_id,
            "reference_state": state.to_dict(),
            "confirmations": [item.to_dict() for item in self.list_confirmations(session_id)],
            "corrections": [item.to_dict() for item in self.list_corrections(session_id)],
            "voids": [item.to_dict() for item in self.list_voids(session_id)],
            "salvage": self.build_salvage_report(session_id).to_dict(),
        }

    @staticmethod
    def _row_to_correction(row: sqlite3.Row) -> DeviceCorrection:
        return DeviceCorrection(
            correction_id=str(row["correction_id"]),
            session_id=str(row["session_id"]),
            seq=int(row["seq"]),
            target_turn_no=int(row["target_turn_no"]),
            operator_id=str(row["operator_id"]),
            old_device_tag=str(row["old_device_tag"]),
            new_device_tag=str(row["new_device_tag"]),
            old_surface_text=str(row["old_surface_text"]),
            new_surface_text=str(row["new_surface_text"]),
            reason=str(row["reason"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            applied_at=str(row["applied_at"]),
            undone_at=row["undone_at"],
            undo_reason=str(row["undo_reason"]),
            undo_generation=row["undo_generation"],
        )

    @staticmethod
    def _row_to_confirmation(row: sqlite3.Row) -> DeviceConfirmation:
        return DeviceConfirmation(
            confirmation_id=str(row["confirmation_id"]),
            session_id=str(row["session_id"]),
            device_tag=str(row["device_tag"]),
            surface_text=str(row["surface_text"]),
            turn_no=(int(row["turn_no"]) if row["turn_no"] is not None else None),
            operator_id=str(row["operator_id"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            revoked_at=row["revoked_at"],
        )

    @staticmethod
    def _row_to_void(row: sqlite3.Row) -> CitationVoidRecord:
        return CitationVoidRecord(
            void_id=str(row["void_id"]),
            correction_id=str(row["correction_id"]),
            session_id=str(row["session_id"]),
            entry_id=str(row["entry_id"]),
            turn_no=int(row["turn_no"]),
            anchor_index=int(row["anchor_index"]),
            clause_id=str(row["clause_id"]),
            procedure_code=str(row["procedure_code"]),
            version_label=str(row["version_label"]),
            dependent_device_tags=tuple(json.loads(row["dependent_device_tags_json"])),
            withdrawn_tag=str(row["withdrawn_tag"]),
            void_code=str(row["void_code"]),
            status=str(row["status"]),
            detail=str(row["detail"]),
            created_at=str(row["created_at"]),
            rechecked_at=row["rechecked_at"],
            recheck_reason=str(row["recheck_reason"]),
        )

    # ------------------------------------------------------- 语义化别名

    correct_device = apply_correction
    undo_device_correction = undo_correction
    record_device_confirmations = confirm_devices
    analyze_salvage = build_salvage_report
    assess_reusable_content = build_salvage_report
    recheck_voids = recheck_voided_citations
    get_reference_state = reference_state
    project_followup_context = build_projection


# 对外的类型别名，兼容“设备纠错重检器/存储”等命名习惯。
DeviceReferenceCorrector = DeviceCorrectionService
DeviceCorrectionReaper = DeviceCorrectionService
DeviceCorrectionStore = DeviceCorrectionService
