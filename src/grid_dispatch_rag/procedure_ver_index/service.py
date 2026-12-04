from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from grid_dispatch_rag.procedure_ver_index.contracts import (
    ClauseDocument,
    EffectiveOverlapError,
    OverlapConflict,
    ProcedureValidationError,
    ProcedureVersion,
    StaleProcedureVersionError,
    parse_iso_utc,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def intervals_overlap(
    start_a: datetime,
    end_a: datetime | None,
    start_b: datetime,
    end_b: datetime | None,
) -> tuple[bool, datetime | None, datetime | None]:
    """左闭右开区间 [start, end) 重叠判定；首尾相接 [T1, T2) 与 [T2, T3) 视为不重叠。"""
    overlap_start = max(start_a, start_b)
    if end_a is None and end_b is None:
        return True, overlap_start, None
    if end_a is None:
        return overlap_start < end_b, overlap_start, end_b
    if end_b is None:
        return overlap_start < end_a, overlap_start, end_a
    overlap_end = min(end_a, end_b)
    return overlap_start < overlap_end, overlap_start, overlap_end


class ProcedureVersionIndex:
    """配网倒闸规程修订版本库与条款索引（SQLite WAL + 时间窗重叠检测 + 世代递增）。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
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
                CREATE TABLE IF NOT EXISTS index_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO index_meta (meta_key, meta_value) VALUES ('index_generation', 1);

                CREATE TABLE IF NOT EXISTS procedure_versions (
                    procedure_code TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    substation_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    clearance TEXT NOT NULL,
                    status TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    title TEXT NOT NULL,
                    lock_revision INTEGER NOT NULL DEFAULT 1,
                    overlap_flag INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (procedure_code, version_label)
                );

                CREATE TABLE IF NOT EXISTS procedure_clauses (
                    clause_id TEXT PRIMARY KEY,
                    procedure_code TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    clause_no TEXT NOT NULL,
                    text TEXT NOT NULL,
                    equipment_tags_json TEXT NOT NULL,
                    exposure_rank INTEGER NOT NULL DEFAULT 1,
                    FOREIGN KEY (procedure_code, version_label)
                        REFERENCES procedure_versions(procedure_code, version_label)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_proc_sub_status ON procedure_versions(substation_id, status);
                """
            )

    def get_generation(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT meta_value FROM index_meta WHERE meta_key = 'index_generation'"
            ).fetchone()
            return int(row["meta_value"]) if row else 1

    def _bump_generation(self, conn: sqlite3.Connection) -> int:
        conn.execute(
            "UPDATE index_meta SET meta_value = meta_value + 1 WHERE meta_key = 'index_generation'"
        )
        row = conn.execute(
            "SELECT meta_value FROM index_meta WHERE meta_key = 'index_generation'"
        ).fetchone()
        return int(row["meta_value"])

    def compute_corpus_digest(self) -> str:
        versions = self.list_versions(active_only=False)
        canonical = [item.to_dict() for item in sorted(versions, key=lambda v: (v.procedure_code, v.version_label))]
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def detect_overlaps(self, candidate: ProcedureVersion) -> list[OverlapConflict]:
        """检测同规程编码与已有 ACTIVE 版本在 [effective_from, effective_to) 上是否重叠（TRAP-25）。"""
        cand_start = parse_iso_utc(candidate.effective_from)
        cand_end = parse_iso_utc(candidate.effective_to)
        if cand_start is None:
            raise ProcedureValidationError("candidate.effective_from 非法")

        existing_versions = self.list_versions(
            procedure_code=candidate.procedure_code,
            active_only=True,
        )
        conflicts: list[OverlapConflict] = []
        for existing in existing_versions:
            if existing.version_label == candidate.version_label:
                continue
            ex_start = parse_iso_utc(existing.effective_from)
            ex_end = parse_iso_utc(existing.effective_to)
            if ex_start is None:
                continue
            overlapped, ov_start, ov_end = intervals_overlap(ex_start, ex_end, cand_start, cand_end)
            if overlapped and ov_start is not None:
                conflicts.append(
                    OverlapConflict(
                        procedure_code=candidate.procedure_code,
                        existing_version=existing.version_label,
                        candidate_version=candidate.version_label,
                        overlap_start=_format_utc(ov_start) or candidate.effective_from,
                        overlap_end=_format_utc(ov_end),
                    )
                )
        return conflicts

    def register_version(
        self,
        procedure: ProcedureVersion,
        *,
        strict_overlap: bool = True,
    ) -> tuple[ProcedureVersion, list[OverlapConflict]]:
        """登记规程版本；若与现行版本时间窗重叠，严格模式拒绝，非严格模式标记 OVERLAP_CONFLICT。"""
        procedure.validate()
        conflicts: list[OverlapConflict] = []
        effective_status = procedure.status
        if procedure.status == "ACTIVE":
            conflicts = self.detect_overlaps(procedure)
            if conflicts:
                if strict_overlap:
                    raise EffectiveOverlapError(tuple(conflicts))
                effective_status = "OVERLAP_CONFLICT"

        now = _utc_now_iso()
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (procedure.procedure_code, procedure.version_label),
            ).fetchone()
            if exists is not None:
                raise ProcedureValidationError(
                    f"规程版本已存在: {procedure.procedure_code}@{procedure.version_label}"
                )
            conn.execute(
                """
                INSERT INTO procedure_versions (
                    procedure_code, version_label, substation_id, category,
                    clearance, status, effective_from, effective_to, title,
                    lock_revision, overlap_flag, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    procedure.procedure_code,
                    procedure.version_label,
                    procedure.substation_id,
                    procedure.category,
                    procedure.clearance,
                    effective_status,
                    procedure.effective_from,
                    procedure.effective_to,
                    procedure.title,
                    procedure.lock_revision,
                    1 if conflicts else 0,
                    now,
                ),
            )
            for clause in procedure.clauses:
                conn.execute(
                    """
                    INSERT INTO procedure_clauses (
                        clause_id, procedure_code, version_label, clause_no,
                        text, equipment_tags_json, exposure_rank
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clause.clause_id,
                        procedure.procedure_code,
                        procedure.version_label,
                        clause.clause_no,
                        clause.text,
                        json.dumps(list(clause.equipment_tags), ensure_ascii=False),
                        clause.exposure_rank,
                    ),
                )
            self._bump_generation(conn)

        stored = self.get_version(procedure.procedure_code, procedure.version_label)
        assert stored is not None
        return stored, conflicts

    def seed_procedures(self, procedures: Iterable[ProcedureVersion]) -> int:
        count = 0
        for proc in procedures:
            if self.get_version(proc.procedure_code, proc.version_label) is None:
                self.register_version(proc, strict_overlap=True)
                count += 1
        return count

    def supersede_and_publish(
        self,
        old_version_label: str,
        expected_old_lock_rev: int,
        new_procedure: ProcedureVersion,
    ) -> tuple[ProcedureVersion, int]:
        """以原子事务将旧规程截断至新版本生效时刻并置为 SUPERSEDED，随后发布新版本并递增世代。"""
        new_procedure.validate()
        new_start = parse_iso_utc(new_procedure.effective_from)
        if new_start is None:
            raise ProcedureValidationError("新规程生效时间非法")
        now = _utc_now_iso()
        with self._connect() as conn:
            old_row = conn.execute(
                "SELECT * FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (new_procedure.procedure_code, old_version_label),
            ).fetchone()
            if old_row is None:
                raise StaleProcedureVersionError(
                    new_procedure.procedure_code, old_version_label, expected_old_lock_rev, None
                )
            actual_rev = int(old_row["lock_revision"])
            if actual_rev != expected_old_lock_rev:
                raise StaleProcedureVersionError(
                    new_procedure.procedure_code, old_version_label, expected_old_lock_rev, actual_rev
                )
            old_start = parse_iso_utc(str(old_row["effective_from"]))
            if old_start is not None and new_start <= old_start:
                raise ProcedureValidationError("新版本生效时间必须晚于旧版本生效时间")
            cursor = conn.execute(
                """
                UPDATE procedure_versions
                SET status = 'SUPERSEDED', effective_to = ?, lock_revision = lock_revision + 1, updated_at = ?
                WHERE procedure_code = ? AND version_label = ? AND lock_revision = ?
                """,
                (
                    new_procedure.effective_from,
                    now,
                    new_procedure.procedure_code,
                    old_version_label,
                    expected_old_lock_rev,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleProcedureVersionError(
                    new_procedure.procedure_code, old_version_label, expected_old_lock_rev, actual_rev
                )
            conn.execute(
                """
                INSERT INTO procedure_versions (
                    procedure_code, version_label, substation_id, category,
                    clearance, status, effective_from, effective_to, title,
                    lock_revision, overlap_flag, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    new_procedure.procedure_code,
                    new_procedure.version_label,
                    new_procedure.substation_id,
                    new_procedure.category,
                    new_procedure.clearance,
                    "ACTIVE",
                    new_procedure.effective_from,
                    new_procedure.effective_to,
                    new_procedure.title,
                    1,
                    now,
                ),
            )
            for clause in new_procedure.clauses:
                conn.execute(
                    """
                    INSERT INTO procedure_clauses (
                        clause_id, procedure_code, version_label, clause_no,
                        text, equipment_tags_json, exposure_rank
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clause.clause_id,
                        new_procedure.procedure_code,
                        new_procedure.version_label,
                        clause.clause_no,
                        clause.text,
                        json.dumps(list(clause.equipment_tags), ensure_ascii=False),
                        clause.exposure_rank,
                    ),
                )
            generation = self._bump_generation(conn)
        published = self.get_version(new_procedure.procedure_code, new_procedure.version_label)
        assert published is not None
        return published, generation

    def revoke_version(
        self,
        procedure_code: str,
        version_label: str,
        expected_lock_rev: int,
    ) -> tuple[ProcedureVersion, int]:
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT lock_revision FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (procedure_code, version_label),
            ).fetchone()
            if row is None:
                raise StaleProcedureVersionError(procedure_code, version_label, expected_lock_rev, None)
            actual_rev = int(row["lock_revision"])
            if actual_rev != expected_lock_rev:
                raise StaleProcedureVersionError(procedure_code, version_label, expected_lock_rev, actual_rev)
            cursor = conn.execute(
                """
                UPDATE procedure_versions
                SET status = 'REVOKED', lock_revision = lock_revision + 1, updated_at = ?
                WHERE procedure_code = ? AND version_label = ? AND lock_revision = ?
                """,
                (now, procedure_code, version_label, expected_lock_rev),
            )
            if cursor.rowcount != 1:
                raise StaleProcedureVersionError(procedure_code, version_label, expected_lock_rev, actual_rev)
            generation = self._bump_generation(conn)
        revoked = self.get_version(procedure_code, version_label)
        assert revoked is not None
        return revoked, generation

    def get_version(self, procedure_code: str, version_label: str) -> ProcedureVersion | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (procedure_code, version_label),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_version(conn, row)

    def list_versions(
        self,
        *,
        procedure_code: str | None = None,
        substation_id: str | None = None,
        active_only: bool = True,
    ) -> list[ProcedureVersion]:
        clauses_sql: list[str] = []
        params: list[object] = []
        if procedure_code:
            clauses_sql.append("procedure_code = ?")
            params.append(procedure_code)
        if substation_id:
            clauses_sql.append("substation_id = ?")
            params.append(substation_id)
        if active_only:
            clauses_sql.append("status = 'ACTIVE'")
        where_part = f" WHERE {' AND '.join(clauses_sql)}" if clauses_sql else ""
        sql = f"SELECT * FROM procedure_versions{where_part} ORDER BY procedure_code ASC, effective_from ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._hydrate_version(conn, row) for row in rows]

    def query_active_clauses(
        self,
        *,
        substation_id: str | None = None,
        as_of: str | None = None,
    ) -> list[ClauseDocument]:
        """返回在给定时刻 as_of 处于左闭右开有效窗内的全部现行 ACTIVE 条款。"""
        target_dt = parse_iso_utc(as_of) if as_of else datetime.now(timezone.utc)
        versions = self.list_versions(substation_id=substation_id, active_only=True)
        results: list[ClauseDocument] = []
        for proc in versions:
            start_dt = parse_iso_utc(proc.effective_from)
            end_dt = parse_iso_utc(proc.effective_to)
            if start_dt is None or target_dt is None:
                continue
            if target_dt < start_dt:
                continue
            if end_dt is not None and target_dt >= end_dt:
                continue
            results.extend(proc.clauses)
        return results

    def get_clause_status(self, clause_id: str) -> dict[str, object] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT c.clause_id, c.clause_no, c.procedure_code, c.version_label,
                       v.status, v.substation_id, v.category, v.clearance,
                       v.effective_from, v.effective_to
                FROM procedure_clauses c
                JOIN procedure_versions v
                  ON c.procedure_code = v.procedure_code AND c.version_label = v.version_label
                WHERE c.clause_id = ?
                """,
                (clause_id,),
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    def get_clause_document(self, clause_id: str) -> ClauseDocument | None:
        """按 clause_id 取回完整条款文档（含 equipment_tags 与曝光位次）。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT c.clause_id, c.procedure_code, c.version_label, c.clause_no,
                       c.text, c.equipment_tags_json, c.exposure_rank,
                       v.status, v.substation_id, v.category, v.clearance
                FROM procedure_clauses c
                JOIN procedure_versions v
                  ON c.procedure_code = v.procedure_code AND c.version_label = v.version_label
                WHERE c.clause_id = ?
                """,
                (clause_id,),
            ).fetchone()
            if row is None:
                return None
            return ClauseDocument(
                clause_id=str(row["clause_id"]),
                procedure_code=str(row["procedure_code"]),
                version_label=str(row["version_label"]),
                substation_id=str(row["substation_id"]),
                category=str(row["category"]),
                clearance=str(row["clearance"]),
                clause_no=str(row["clause_no"]),
                text=str(row["text"]),
                equipment_tags=tuple(json.loads(row["equipment_tags_json"])),
                exposure_rank=int(row["exposure_rank"]),
                status=str(row["status"]),
            )

    @staticmethod
    def _hydrate_version(conn: sqlite3.Connection, row: sqlite3.Row) -> ProcedureVersion:
        clause_rows = conn.execute(
            """
            SELECT * FROM procedure_clauses
            WHERE procedure_code = ? AND version_label = ?
            ORDER BY clause_no ASC, clause_id ASC
            """,
            (row["procedure_code"], row["version_label"]),
        ).fetchall()
        clauses = tuple(
            ClauseDocument(
                clause_id=str(crow["clause_id"]),
                procedure_code=str(row["procedure_code"]),
                version_label=str(row["version_label"]),
                substation_id=str(row["substation_id"]),
                category=str(row["category"]),
                clearance=str(row["clearance"]),
                clause_no=str(crow["clause_no"]),
                text=str(crow["text"]),
                equipment_tags=tuple(json.loads(crow["equipment_tags_json"])),
                exposure_rank=int(crow["exposure_rank"]),
                status=str(row["status"]),
            )
            for crow in clause_rows
        )
        return ProcedureVersion(
            procedure_code=str(row["procedure_code"]),
            version_label=str(row["version_label"]),
            substation_id=str(row["substation_id"]),
            category=str(row["category"]),
            clearance=str(row["clearance"]),
            status=str(row["status"]),
            effective_from=str(row["effective_from"]),
            effective_to=row["effective_to"],
            title=str(row["title"]),
            clauses=clauses,
            lock_revision=int(row["lock_revision"]),
        )
