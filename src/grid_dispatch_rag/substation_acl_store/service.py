from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from grid_dispatch_rag.substation_acl_store.contracts import (
    CLEARANCE_RANK,
    AclConflictReport,
    AclDecision,
    AclRule,
    AclValidationError,
    StaleAclVersionError,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rule_sort_key(rule: AclRule) -> tuple[int, int, int, str]:
    effect_rank = 0 if rule.effect == "DENY" else 1
    return (-rule.priority, -rule.specificity_score(), effect_rank, rule.rule_id)


class SubstationAclStore:
    """变电站分级权限矩阵存储与裁决服务（SQLite WAL + 显式优先级 + 乐观锁）。"""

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
                CREATE TABLE IF NOT EXISTS acl_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO acl_meta (meta_key, meta_value) VALUES ('acl_generation', 1);

                CREATE TABLE IF NOT EXISTS acl_rules (
                    rule_id TEXT PRIMARY KEY,
                    operator_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    substation_id TEXT NOT NULL,
                    region TEXT NOT NULL,
                    max_clearance TEXT NOT NULL,
                    allowed_categories_json TEXT NOT NULL,
                    effect TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_acl_op_sub ON acl_rules(operator_id, substation_id, active);
                """
            )

    def get_generation(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT meta_value FROM acl_meta WHERE meta_key = 'acl_generation'"
            ).fetchone()
            return int(row["meta_value"]) if row else 1

    def _bump_generation(self, conn: sqlite3.Connection) -> int:
        conn.execute(
            "UPDATE acl_meta SET meta_value = meta_value + 1 WHERE meta_key = 'acl_generation'"
        )
        row = conn.execute(
            "SELECT meta_value FROM acl_meta WHERE meta_key = 'acl_generation'"
        ).fetchone()
        return int(row["meta_value"])

    def compute_matrix_digest(self) -> str:
        rules = self.list_rules(active_only=False)
        canonical = [rule.to_dict() for rule in sorted(rules, key=lambda item: item.rule_id)]
        encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    def create_rule(self, rule: AclRule) -> AclRule:
        rule.validate()
        now = _utc_now_iso()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT version FROM acl_rules WHERE rule_id = ?",
                (rule.rule_id,),
            ).fetchone()
            if existing is not None:
                raise AclValidationError(f"规则已存在: {rule.rule_id}，请使用乐观锁更新接口")
            conn.execute(
                """
                INSERT INTO acl_rules (
                    rule_id, operator_id, role, substation_id, region,
                    max_clearance, allowed_categories_json, effect, priority,
                    version, active, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule.rule_id,
                    rule.operator_id,
                    rule.role,
                    rule.substation_id,
                    rule.region,
                    rule.max_clearance,
                    json.dumps(list(rule.allowed_categories), ensure_ascii=False),
                    rule.effect,
                    rule.priority,
                    rule.version,
                    1 if rule.active else 0,
                    rule.note,
                    now,
                ),
            )
            self._bump_generation(conn)
        return rule

    def seed_rules(self, rules: Iterable[AclRule]) -> int:
        inserted = 0
        for rule in rules:
            if self.get_rule(rule.rule_id) is None:
                self.create_rule(rule)
                inserted += 1
        return inserted

    def update_rule_optimistic(
        self,
        rule_id: str,
        expected_version: int,
        *,
        priority: int | None = None,
        effect: str | None = None,
        max_clearance: str | None = None,
        allowed_categories: tuple[str, ...] | None = None,
        active: bool | None = None,
        note: str | None = None,
    ) -> AclRule:
        """基于版本号乐观锁更新规则，陈旧版本直接拒绝（TRAP-26）。"""
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM acl_rules WHERE rule_id = ?", (rule_id,)).fetchone()
            if row is None:
                raise StaleAclVersionError(rule_id, expected_version, None)
            current = self._row_to_rule(row)
            if current.version != expected_version:
                raise StaleAclVersionError(rule_id, expected_version, current.version)

            next_rule = AclRule(
                rule_id=current.rule_id,
                operator_id=current.operator_id,
                role=current.role,
                substation_id=current.substation_id,
                region=current.region,
                max_clearance=max_clearance if max_clearance is not None else current.max_clearance,
                allowed_categories=(
                    tuple(sorted({item.strip() for item in allowed_categories if item.strip()}))
                    if allowed_categories is not None
                    else current.allowed_categories
                ),
                effect=effect.upper() if effect is not None else current.effect,
                priority=priority if priority is not None else current.priority,
                version=current.version + 1,
                active=active if active is not None else current.active,
                note=note if note is not None else current.note,
            )
            next_rule.validate()
            cursor = conn.execute(
                """
                UPDATE acl_rules
                SET max_clearance = ?, allowed_categories_json = ?, effect = ?,
                    priority = ?, version = ?, active = ?, note = ?, updated_at = ?
                WHERE rule_id = ? AND version = ?
                """,
                (
                    next_rule.max_clearance,
                    json.dumps(list(next_rule.allowed_categories), ensure_ascii=False),
                    next_rule.effect,
                    next_rule.priority,
                    next_rule.version,
                    1 if next_rule.active else 0,
                    next_rule.note,
                    now,
                    rule_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                refreshed = conn.execute(
                    "SELECT version FROM acl_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                actual_ver = int(refreshed["version"]) if refreshed else None
                raise StaleAclVersionError(rule_id, expected_version, actual_ver)
            self._bump_generation(conn)
            return next_rule

    def revoke_rule(self, rule_id: str, expected_version: int, reason: str = "值班授权撤销") -> AclRule:
        return self.update_rule_optimistic(
            rule_id,
            expected_version,
            active=False,
            note=reason,
        )

    def get_rule(self, rule_id: str) -> AclRule | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM acl_rules WHERE rule_id = ?", (rule_id,)).fetchone()
            return self._row_to_rule(row) if row is not None else None

    def list_rules(self, *, active_only: bool = True) -> list[AclRule]:
        sql = "SELECT * FROM acl_rules"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY priority DESC, rule_id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_rule(row) for row in rows]

    def evaluate_access(
        self,
        operator_id: str,
        substation_id: str,
        category: str,
        requested_clearance: str,
        *,
        region: str = "*",
        rules_override: Iterable[AclRule] | None = None,
    ) -> AclDecision:
        """显式优先级+确定性冲突裁决，与规则书写/加载顺序无关（TRAP-19）。"""
        if requested_clearance not in CLEARANCE_RANK:
            raise AclValidationError(f"未知密级: {requested_clearance}")

        generation = self.get_generation()
        candidate_pool = list(rules_override) if rules_override is not None else self.list_rules(active_only=True)
        matched: list[AclRule] = []
        for rule in candidate_pool:
            if not rule.active:
                continue
            if rule.operator_id not in ("*", operator_id):
                continue
            if rule.substation_id not in ("*", substation_id):
                continue
            if region != "*" and rule.region not in ("*", region):
                continue
            if rule.allowed_categories and "*" not in rule.allowed_categories and category not in rule.allowed_categories:
                continue
            matched.append(rule)

        if not matched:
            empty_conflict = AclConflictReport(
                has_conflict=False,
                matched_rule_ids=(),
                winning_rule_id=None,
                overridden_rule_ids=(),
                resolution_basis="default_deny_no_match",
            )
            return AclDecision(
                allowed=False,
                operator_id=operator_id,
                substation_id=substation_id,
                category=category,
                requested_clearance=requested_clearance,
                effective_clearance=None,
                acl_generation=generation,
                winning_rule_id=None,
                conflict_report=empty_conflict,
                reason="未命中任何有效授权规则，按默认拒绝拦截",
            )

        ordered = sorted(matched, key=_rule_sort_key)
        winner = ordered[0]
        distinct_effects = {rule.effect for rule in ordered}
        has_conflict = len(distinct_effects) > 1 or len(ordered) > 1
        overridden_ids = tuple(rule.rule_id for rule in ordered[1:])
        basis = (
            f"priority={winner.priority},specificity={winner.specificity_score()},"
            f"effect={winner.effect},tie_breaker=DENY_FIRST"
        )
        conflict_report = AclConflictReport(
            has_conflict=has_conflict,
            matched_rule_ids=tuple(rule.rule_id for rule in ordered),
            winning_rule_id=winner.rule_id,
            overridden_rule_ids=overridden_ids,
            resolution_basis=basis,
        )

        if winner.effect == "DENY":
            return AclDecision(
                allowed=False,
                operator_id=operator_id,
                substation_id=substation_id,
                category=category,
                requested_clearance=requested_clearance,
                effective_clearance=None,
                acl_generation=generation,
                winning_rule_id=winner.rule_id,
                conflict_report=conflict_report,
                reason=f"命中高优禁止规则 {winner.rule_id} ({winner.note or '禁止访问'})",
            )

        if CLEARANCE_RANK[requested_clearance] > CLEARANCE_RANK[winner.max_clearance]:
            return AclDecision(
                allowed=False,
                operator_id=operator_id,
                substation_id=substation_id,
                category=category,
                requested_clearance=requested_clearance,
                effective_clearance=winner.max_clearance,
                acl_generation=generation,
                winning_rule_id=winner.rule_id,
                conflict_report=conflict_report,
                reason=(
                    f"操作员最高授权密级 {winner.max_clearance} 低于条款要求密级 "
                    f"{requested_clearance}"
                ),
            )

        return AclDecision(
            allowed=True,
            operator_id=operator_id,
            substation_id=substation_id,
            category=category,
            requested_clearance=requested_clearance,
            effective_clearance=winner.max_clearance,
            acl_generation=generation,
            winning_rule_id=winner.rule_id,
            conflict_report=conflict_report,
            reason=f"命中授权规则 {winner.rule_id}，允许检索 {requested_clearance} 密级条款",
        )

    @staticmethod
    def _row_to_rule(row: sqlite3.Row) -> AclRule:
        categories = tuple(json.loads(row["allowed_categories_json"]))
        return AclRule(
            rule_id=str(row["rule_id"]),
            operator_id=str(row["operator_id"]),
            role=str(row["role"]),
            substation_id=str(row["substation_id"]),
            region=str(row["region"]),
            max_clearance=str(row["max_clearance"]),
            allowed_categories=categories,
            effect=str(row["effect"]),
            priority=int(row["priority"]),
            version=int(row["version"]),
            active=bool(int(row["active"])),
            note=str(row["note"]),
        )
