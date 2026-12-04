from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from grid_dispatch_rag.grounded_answer_synth import GroundedAnswer
from grid_dispatch_rag.procedure_ver_index import ProcedureVersionIndex
from grid_dispatch_rag.stale_citation_reaper import HistoricalCitation, ReapAndRefreshResult
from grid_dispatch_rag.substation_acl_store import SubstationAclStore
from grid_dispatch_rag.switch_rag_journal.contracts import (
    CurrencyCheckResult,
    JournalEntry,
    JournalExportManifest,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SwitchRagJournal:
    """绑定权限世代与规程世代的倒闸问答依据单台账（SQLite WAL + 原子 JSON 导出）。"""

    def __init__(
        self,
        db_path: str | Path,
        acl_store: SubstationAclStore,
        proc_index: ProcedureVersionIndex,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._acl_store = acl_store
        self._proc_index = proc_index
        self._init_schema()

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
                CREATE TABLE IF NOT EXISTS switch_rag_journal (
                    entry_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    turn_no INTEGER NOT NULL,
                    operator_id TEXT NOT NULL,
                    substation_id TEXT NOT NULL,
                    raw_query TEXT NOT NULL,
                    rewritten_query TEXT NOT NULL,
                    answer_status TEXT NOT NULL,
                    answer_text TEXT NOT NULL,
                    calibrated_confidence REAL NOT NULL,
                    ood_rejected INTEGER NOT NULL,
                    acl_generation INTEGER NOT NULL,
                    index_generation INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    code_version TEXT NOT NULL,
                    cache_status TEXT NOT NULL,
                    reaped_count INTEGER NOT NULL,
                    cited_clause_ids_json TEXT NOT NULL,
                    citations_json TEXT NOT NULL,
                    equipment_tags_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_journal_session ON switch_rag_journal(session_id, turn_no);
                CREATE INDEX IF NOT EXISTS idx_journal_substation ON switch_rag_journal(substation_id, created_at);
                """
            )

    def append_turn(
        self,
        *,
        session_id: str,
        turn_no: int,
        operator_id: str,
        substation_id: str,
        raw_query: str,
        rewritten_query: str,
        equipment_tags: tuple[str, ...],
        answer: GroundedAnswer,
        reap_result: ReapAndRefreshResult,
        metadata: dict[str, Any] | None = None,
    ) -> JournalEntry:
        entry_id = f"JRN-{uuid.uuid4().hex[:12].upper()}"
        created_at = _utc_now_iso()
        citations = tuple(anchor.to_dict() for anchor in answer.anchors)
        entry = JournalEntry(
            entry_id=entry_id,
            session_id=session_id,
            turn_no=turn_no,
            operator_id=operator_id,
            substation_id=substation_id,
            raw_query=raw_query,
            rewritten_query=rewritten_query,
            answer_status=answer.answer_status,
            answer_text=answer.answer_text,
            calibrated_confidence=answer.calibrated_confidence,
            ood_rejected=answer.ood_rejected,
            acl_generation=reap_result.fingerprint.acl_generation,
            index_generation=reap_result.fingerprint.index_generation,
            config_hash=reap_result.fingerprint.config_hash,
            code_version=reap_result.fingerprint.code_version,
            cache_status=reap_result.cache_status,
            reaped_count=len(reap_result.stale_notices),
            cited_clause_ids=answer.cited_clause_ids,
            citations=citations,
            equipment_tags=equipment_tags,
            created_at=created_at,
            metadata=dict(metadata or {}),
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO switch_rag_journal (
                    entry_id, session_id, turn_no, operator_id, substation_id,
                    raw_query, rewritten_query, answer_status, answer_text,
                    calibrated_confidence, ood_rejected, acl_generation,
                    index_generation, config_hash, code_version, cache_status,
                    reaped_count, cited_clause_ids_json, citations_json,
                    equipment_tags_json, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.entry_id,
                    entry.session_id,
                    entry.turn_no,
                    entry.operator_id,
                    entry.substation_id,
                    entry.raw_query,
                    entry.rewritten_query,
                    entry.answer_status,
                    entry.answer_text,
                    entry.calibrated_confidence,
                    1 if entry.ood_rejected else 0,
                    entry.acl_generation,
                    entry.index_generation,
                    entry.config_hash,
                    entry.code_version,
                    entry.cache_status,
                    entry.reaped_count,
                    json.dumps(list(entry.cited_clause_ids), ensure_ascii=False),
                    json.dumps(list(entry.citations), ensure_ascii=False),
                    json.dumps(list(entry.equipment_tags), ensure_ascii=False),
                    json.dumps(entry.metadata, ensure_ascii=False),
                    entry.created_at,
                ),
            )
        return entry

    def list_entries(
        self,
        *,
        session_id: str | None = None,
        substation_id: str | None = None,
        operator_id: str | None = None,
    ) -> list[JournalEntry]:
        filters: list[str] = []
        params: list[object] = []
        if session_id:
            filters.append("session_id = ?")
            params.append(session_id)
        if substation_id:
            filters.append("substation_id = ?")
            params.append(substation_id)
        if operator_id:
            filters.append("operator_id = ?")
            params.append(operator_id)
        where_sql = f" WHERE {' AND '.join(filters)}" if filters else ""
        sql = f"SELECT * FROM switch_rag_journal{where_sql} ORDER BY session_id ASC, turn_no ASC, created_at ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def get_entry(self, entry_id: str) -> JournalEntry | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM switch_rag_journal WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
        return self._row_to_entry(row) if row is not None else None

    def load_session_citations(self, session_id: str) -> list[HistoricalCitation]:
        entries = self.list_entries(session_id=session_id)
        citations: list[HistoricalCitation] = []
        for entry in entries:
            for item in entry.citations:
                clause_id = str(item.get("clause_id", "")).strip()
                if not clause_id:
                    continue
                status_row = self._proc_index.get_clause_status(clause_id)
                category = str(status_row["category"]) if status_row else "BUS_TRANSFER"
                clearance = str(status_row["clearance"]) if status_row else "STATION_OPS"
                substation = str(status_row["substation_id"]) if status_row else entry.substation_id
                citations.append(
                    HistoricalCitation(
                        clause_id=clause_id,
                        procedure_code=str(item.get("procedure_code", "")),
                        version_label=str(item.get("version_label", "")),
                        substation_id=substation,
                        category=category,
                        clearance=clearance,
                        cited_turn_no=entry.turn_no,
                        acl_generation=entry.acl_generation,
                        index_generation=entry.index_generation,
                        config_hash=entry.config_hash,
                    )
                )
        return citations

    def verify_entry_currency(self, entry_id: str) -> CurrencyCheckResult:
        entry = self.get_entry(entry_id)
        if entry is None:
            raise KeyError(f"未找到台账记录: {entry_id}")
        current_acl = self._acl_store.get_generation()
        current_idx = self._proc_index.get_generation()
        stale_clauses: list[str] = []
        reasons: list[str] = []

        if entry.acl_generation != current_acl:
            reasons.append(f"ACL世代变更({entry.acl_generation}->{current_acl})")
        if entry.index_generation != current_idx:
            reasons.append(f"规程世代变更({entry.index_generation}->{current_idx})")

        for clause_id in entry.cited_clause_ids:
            row = self._proc_index.get_clause_status(clause_id)
            if row is None or str(row["status"]) != "ACTIVE":
                stale_clauses.append(clause_id)
                reasons.append(f"条款 {clause_id} 非现行有效状态")
                continue
            decision = self._acl_store.evaluate_access(
                operator_id=entry.operator_id,
                substation_id=str(row["substation_id"]),
                category=str(row["category"]),
                requested_clearance=str(row["clearance"]),
            )
            if not decision.allowed:
                stale_clauses.append(clause_id)
                reasons.append(f"条款 {clause_id} 授权已失效")

        is_current = (not stale_clauses) and (entry.acl_generation == current_acl) and (entry.index_generation == current_idx)
        return CurrencyCheckResult(
            entry_id=entry.entry_id,
            is_current=is_current,
            recorded_acl_generation=entry.acl_generation,
            current_acl_generation=current_acl,
            recorded_index_generation=entry.index_generation,
            current_index_generation=current_idx,
            stale_clause_ids=tuple(stale_clauses),
            reasons=tuple(dict.fromkeys(reasons)),
        )

    def export_atomic_json(
        self,
        output_path: str | Path,
        *,
        session_id: str | None = None,
    ) -> JournalExportManifest:
        """通过同目录临时文件 + fsync + os.replace 原子导出审计 JSON 快照。"""
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        entries = self.list_entries(session_id=session_id)
        exported_at = _utc_now_iso()
        acl_gen = self._acl_store.get_generation()
        idx_gen = self._proc_index.get_generation()
        payload = {
            "schema": "grid_dispatch_rag.journal.v1",
            "exported_at": exported_at,
            "acl_generation": acl_gen,
            "index_generation": idx_gen,
            "entry_count": len(entries),
            "entries": [entry.to_dict() for entry in entries],
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(serialized).hexdigest()

        fd, tmp_name = tempfile.mkstemp(prefix=".journal_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return JournalExportManifest(
            output_path=str(target),
            entry_count=len(entries),
            sha256_digest=digest,
            exported_at=exported_at,
            acl_generation=acl_gen,
            index_generation=idx_gen,
        )

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> JournalEntry:
        return JournalEntry(
            entry_id=str(row["entry_id"]),
            session_id=str(row["session_id"]),
            turn_no=int(row["turn_no"]),
            operator_id=str(row["operator_id"]),
            substation_id=str(row["substation_id"]),
            raw_query=str(row["raw_query"]),
            rewritten_query=str(row["rewritten_query"]),
            answer_status=str(row["answer_status"]),
            answer_text=str(row["answer_text"]),
            calibrated_confidence=float(row["calibrated_confidence"]),
            ood_rejected=bool(int(row["ood_rejected"])),
            acl_generation=int(row["acl_generation"]),
            index_generation=int(row["index_generation"]),
            config_hash=str(row["config_hash"]),
            code_version=str(row["code_version"]),
            cache_status=str(row["cache_status"]),
            reaped_count=int(row["reaped_count"]),
            cited_clause_ids=tuple(json.loads(row["cited_clause_ids_json"])),
            citations=tuple(json.loads(row["citations_json"])),
            equipment_tags=tuple(json.loads(row["equipment_tags_json"])),
            created_at=str(row["created_at"]),
            metadata=json.loads(row["metadata_json"]),
        )
