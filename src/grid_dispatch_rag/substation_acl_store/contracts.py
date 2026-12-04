from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CLEARANCE_RANK: dict[str, int] = {
    "PUBLIC": 1,
    "STATION_OPS": 2,
    "DISPATCH_RESTRICTED": 3,
    "EMERGENCY_COMMAND": 4,
}

VALID_EFFECTS: frozenset[str] = frozenset({"ALLOW", "DENY"})


class AclValidationError(ValueError):
    """权限规则字段非法时抛出。"""


class StaleAclVersionError(RuntimeError):
    """乐观锁版本号不匹配，拒绝陈旧提交覆盖最新权限记录。"""

    def __init__(self, rule_id: str, expected_version: int, actual_version: int | None) -> None:
        self.rule_id = rule_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        message = (
            f"规则 {rule_id} 乐观锁校验失败: 期望版本={expected_version}, "
            f"当前版本={actual_version}"
        )
        super().__init__(message)


@dataclass(frozen=True)
class AclRule:
    rule_id: str
    operator_id: str
    role: str
    substation_id: str
    region: str
    max_clearance: str
    allowed_categories: tuple[str, ...]
    effect: str
    priority: int
    version: int = 1
    active: bool = True
    note: str = ""

    def validate(self) -> None:
        if not self.rule_id.strip():
            raise AclValidationError("rule_id 不能为空")
        if not self.operator_id.strip():
            raise AclValidationError("operator_id 不能为空")
        if not self.substation_id.strip():
            raise AclValidationError("substation_id 不能为空")
        if self.effect not in VALID_EFFECTS:
            raise AclValidationError(f"非法权限动作 effect={self.effect}")
        if self.max_clearance not in CLEARANCE_RANK:
            raise AclValidationError(f"非法密级 max_clearance={self.max_clearance}")
        if self.priority < 0 or self.priority > 1000:
            raise AclValidationError(f"priority 越界: {self.priority}")
        if self.version < 1:
            raise AclValidationError(f"version 必须 >= 1: {self.version}")

    def specificity_score(self) -> int:
        score = 0
        if self.operator_id != "*":
            score += 4
        if self.substation_id != "*":
            score += 2
        if self.region != "*":
            score += 1
        return score

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "operator_id": self.operator_id,
            "role": self.role,
            "substation_id": self.substation_id,
            "region": self.region,
            "max_clearance": self.max_clearance,
            "allowed_categories": list(self.allowed_categories),
            "effect": self.effect,
            "priority": self.priority,
            "version": self.version,
            "active": self.active,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AclRule:
        categories = tuple(sorted({str(item).strip() for item in payload.get("allowed_categories", []) if str(item).strip()}))
        rule = cls(
            rule_id=str(payload["rule_id"]).strip(),
            operator_id=str(payload["operator_id"]).strip(),
            role=str(payload.get("role", "SHIFT_OPERATOR")).strip(),
            substation_id=str(payload["substation_id"]).strip(),
            region=str(payload.get("region", "*")).strip(),
            max_clearance=str(payload["max_clearance"]).strip(),
            allowed_categories=categories,
            effect=str(payload["effect"]).strip().upper(),
            priority=int(payload["priority"]),
            version=int(payload.get("version", 1)),
            active=bool(payload.get("active", True)),
            note=str(payload.get("note", "")),
        )
        rule.validate()
        return rule


@dataclass(frozen=True)
class AclConflictReport:
    has_conflict: bool
    matched_rule_ids: tuple[str, ...]
    winning_rule_id: str | None
    overridden_rule_ids: tuple[str, ...]
    resolution_basis: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_conflict": self.has_conflict,
            "matched_rule_ids": list(self.matched_rule_ids),
            "winning_rule_id": self.winning_rule_id,
            "overridden_rule_ids": list(self.overridden_rule_ids),
            "resolution_basis": self.resolution_basis,
        }


@dataclass(frozen=True)
class AclDecision:
    allowed: bool
    operator_id: str
    substation_id: str
    category: str
    requested_clearance: str
    effective_clearance: str | None
    acl_generation: int
    winning_rule_id: str | None
    conflict_report: AclConflictReport
    reason: str = field(default="")

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "operator_id": self.operator_id,
            "substation_id": self.substation_id,
            "category": self.category,
            "requested_clearance": self.requested_clearance,
            "effective_clearance": self.effective_clearance,
            "acl_generation": self.acl_generation,
            "winning_rule_id": self.winning_rule_id,
            "conflict_report": self.conflict_report.to_dict(),
            "reason": self.reason,
        }
