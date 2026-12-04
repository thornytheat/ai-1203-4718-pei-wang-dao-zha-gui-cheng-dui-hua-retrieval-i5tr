from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_dispatch_rag.substation_acl_store import (
    AclRule,
    AclValidationError,
    StaleAclVersionError,
    SubstationAclStore,
)


class TestSubstationAclStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "acl.sqlite"
        self.store = SubstationAclStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sample_rule(self, **overrides: object) -> AclRule:
        payload = {
            "rule_id": "ACL-T1",
            "operator_id": "OP-01",
            "role": "SHIFT_OPERATOR",
            "substation_id": "SUB-35KV-DONGCHENG",
            "region": "EAST",
            "max_clearance": "STATION_OPS",
            "allowed_categories": ["BUS_TRANSFER", "GROUNDING"],
            "effect": "ALLOW",
            "priority": 60,
            "note": "默认授权",
        }
        payload.update(overrides)
        return AclRule.from_dict(payload)

    def test_create_and_evaluate_allow(self) -> None:
        gen_before = self.store.get_generation()
        self.store.create_rule(self._sample_rule())
        self.assertEqual(self.store.get_generation(), gen_before + 1)
        decision = self.store.evaluate_access(
            "OP-01", "SUB-35KV-DONGCHENG", "BUS_TRANSFER", "STATION_OPS"
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.winning_rule_id, "ACL-T1")

    def test_default_deny_when_no_rule_matches(self) -> None:
        decision = self.store.evaluate_access(
            "OP-UNKNOWN", "SUB-35KV-DONGCHENG", "BUS_TRANSFER", "STATION_OPS"
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.conflict_report.resolution_basis, "default_deny_no_match")

    def test_clearance_ceiling_blocks_higher_level(self) -> None:
        self.store.create_rule(self._sample_rule(max_clearance="STATION_OPS"))
        decision = self.store.evaluate_access(
            "OP-01", "SUB-35KV-DONGCHENG", "BUS_TRANSFER", "DISPATCH_RESTRICTED"
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.effective_clearance, "STATION_OPS")

    def test_trap19_rule_order_invariance_and_conflict_report(self) -> None:
        """TRAP-19: 多条规则同时命中同一对象时按显式优先级+DENY决胜，与书写顺序完全无关。"""
        allow_rule = self._sample_rule(rule_id="ACL-ALLOW-60", effect="ALLOW", priority=60)
        deny_rule = self._sample_rule(rule_id="ACL-DENY-60", effect="DENY", priority=60)
        high_allow = self._sample_rule(rule_id="ACL-ALLOW-95", effect="ALLOW", priority=95)

        d_forward = self.store.evaluate_access(
            "OP-01",
            "SUB-35KV-DONGCHENG",
            "BUS_TRANSFER",
            "STATION_OPS",
            rules_override=[allow_rule, deny_rule],
        )
        d_reverse = self.store.evaluate_access(
            "OP-01",
            "SUB-35KV-DONGCHENG",
            "BUS_TRANSFER",
            "STATION_OPS",
            rules_override=[deny_rule, allow_rule],
        )
        self.assertFalse(d_forward.allowed)
        self.assertEqual(d_forward.allowed, d_reverse.allowed)
        self.assertEqual(d_forward.winning_rule_id, "ACL-DENY-60")
        self.assertEqual(d_forward.conflict_report, d_reverse.conflict_report)
        self.assertTrue(d_forward.conflict_report.has_conflict)

        d_high_1 = self.store.evaluate_access(
            "OP-01",
            "SUB-35KV-DONGCHENG",
            "BUS_TRANSFER",
            "STATION_OPS",
            rules_override=[deny_rule, allow_rule, high_allow],
        )
        d_high_2 = self.store.evaluate_access(
            "OP-01",
            "SUB-35KV-DONGCHENG",
            "BUS_TRANSFER",
            "STATION_OPS",
            rules_override=[high_allow, deny_rule, allow_rule],
        )
        self.assertTrue(d_high_1.allowed)
        self.assertEqual(d_high_1.winning_rule_id, "ACL-ALLOW-95")
        self.assertEqual(d_high_1.conflict_report, d_high_2.conflict_report)

    def test_trap26_optimistic_lock_rejects_stale_update(self) -> None:
        """TRAP-26: 陈旧版本号提交必须被乐观锁拒绝，严禁静默覆盖新版本权限。"""
        self.store.create_rule(self._sample_rule(rule_id="ACL-LOCK", priority=50))
        updated = self.store.update_rule_optimistic("ACL-LOCK", expected_version=1, priority=80)
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.priority, 80)

        with self.assertRaises(StaleAclVersionError) as ctx:
            self.store.update_rule_optimistic("ACL-LOCK", expected_version=1, priority=10)
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

        current = self.store.get_rule("ACL-LOCK")
        assert current is not None
        self.assertEqual(current.priority, 80)
        self.assertEqual(current.version, 2)

    def test_revoke_rule_increments_generation_and_blocks_access(self) -> None:
        self.store.create_rule(self._sample_rule(rule_id="ACL-REV"))
        gen_before = self.store.get_generation()
        revoked = self.store.revoke_rule("ACL-REV", expected_version=1, reason="调岗回收")
        self.assertFalse(revoked.active)
        self.assertEqual(self.store.get_generation(), gen_before + 1)
        decision = self.store.evaluate_access(
            "OP-01", "SUB-35KV-DONGCHENG", "BUS_TRANSFER", "STATION_OPS"
        )
        self.assertFalse(decision.allowed)

    def test_invalid_rule_rejected(self) -> None:
        with self.assertRaises(AclValidationError):
            self._sample_rule(effect="MAYBE")
        with self.assertRaises(AclValidationError):
            self._sample_rule(max_clearance="TOP_SECRET")


if __name__ == "__main__":
    unittest.main()
