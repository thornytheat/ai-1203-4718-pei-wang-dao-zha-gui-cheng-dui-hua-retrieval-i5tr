from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_dispatch_rag.procedure_ver_index import (
    EffectiveOverlapError,
    ProcedureValidationError,
    ProcedureVersion,
    ProcedureVersionIndex,
    StaleProcedureVersionError,
)


class TestProcedureVersionIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "proc.sqlite"
        self.index = ProcedureVersionIndex(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_proc(
        self,
        *,
        code: str = "DL-OP-35KV-BUS",
        version: str = "v1.0",
        effective_from: str = "2026-01-01T00:00:00Z",
        effective_to: str | None = "2026-06-01T00:00:00Z",
        status: str = "ACTIVE",
        clause_id: str = "CL-101",
    ) -> ProcedureVersion:
        return ProcedureVersion.from_dict(
            {
                "procedure_code": code,
                "version_label": version,
                "substation_id": "SUB-35KV-DONGCHENG",
                "category": "BUS_TRANSFER",
                "clearance": "STATION_OPS",
                "status": status,
                "effective_from": effective_from,
                "effective_to": effective_to,
                "title": f"测试规程 {version}",
                "clauses": [
                    {
                        "clause_id": clause_id,
                        "clause_no": "4.2.1",
                        "equipment_tags": ["10kV_BUS_II", "BUS_TIE_100"],
                        "exposure_rank": 2,
                        "text": "倒母线前必须先退出10kV母联备自投压板再合上100母联断路器。",
                    }
                ],
            }
        )

    def test_register_adjacent_half_open_windows_allowed(self) -> None:
        """TRAP-25: 左闭右开 [T1, T2) 与 [T2, T3) 紧邻不视为重叠。"""
        p1 = self._make_proc(
            version="v1.0",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            clause_id="CL-101-V1",
        )
        p2 = self._make_proc(
            version="v2.0",
            effective_from="2026-06-01T00:00:00Z",
            effective_to=None,
            clause_id="CL-101-V2",
        )
        self.index.register_version(p1, strict_overlap=True)
        stored, conflicts = self.index.register_version(p2, strict_overlap=True)
        self.assertEqual(conflicts, [])
        self.assertEqual(stored.status, "ACTIVE")

    def test_trap25_overlapping_effective_window_rejected_and_flagged(self) -> None:
        """TRAP-25: 同规程版本生效时间窗重叠时，严格模式拦截，非严格模式标记 OVERLAP_CONFLICT。"""
        p1 = self._make_proc(
            version="v1.0",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-12-01T00:00:00Z",
            clause_id="CL-OV-1",
        )
        self.index.register_version(p1, strict_overlap=True)

        overlap_cand = self._make_proc(
            version="v1.5",
            effective_from="2026-05-01T00:00:00Z",
            effective_to="2027-01-01T00:00:00Z",
            clause_id="CL-OV-2",
        )
        with self.assertRaises(EffectiveOverlapError) as ctx:
            self.index.register_version(overlap_cand, strict_overlap=True)
        self.assertEqual(len(ctx.exception.conflicts), 1)
        self.assertEqual(ctx.exception.conflicts[0].overlap_start, "2026-05-01T00:00:00Z")
        self.assertEqual(ctx.exception.conflicts[0].overlap_end, "2026-12-01T00:00:00Z")

        flagged, conflicts = self.index.register_version(overlap_cand, strict_overlap=False)
        self.assertEqual(flagged.status, "OVERLAP_CONFLICT")
        self.assertEqual(len(conflicts), 1)

    def test_supersede_and_publish_bumps_generation(self) -> None:
        p1 = self._make_proc(
            version="v1.0",
            effective_from="2026-01-01T00:00:00Z",
            effective_to=None,
            clause_id="CL-SUP-1",
        )
        self.index.register_version(p1)
        gen_before = self.index.get_generation()
        p2 = self._make_proc(
            version="v2.0",
            effective_from="2026-09-01T00:00:00Z",
            effective_to=None,
            clause_id="CL-SUP-2",
        )
        published, gen_after = self.index.supersede_and_publish("v1.0", 1, p2)
        self.assertEqual(published.status, "ACTIVE")
        self.assertEqual(gen_after, gen_before + 1)
        old = self.index.get_version("DL-OP-35KV-BUS", "v1.0")
        assert old is not None
        self.assertEqual(old.status, "SUPERSEDED")
        self.assertEqual(old.effective_to, "2026-09-01T00:00:00Z")

    def test_trap26_stale_lock_revision_blocks_revoke_and_supersede(self) -> None:
        """TRAP-26: 陈旧 lock_revision 对规程执行作废或升版必须被拒绝。"""
        p1 = self._make_proc(version="v1.0", effective_to=None, clause_id="CL-LCK-1")
        self.index.register_version(p1)
        with self.assertRaises(StaleProcedureVersionError):
            self.index.revoke_version("DL-OP-35KV-BUS", "v1.0", expected_lock_rev=99)
        revoked, _ = self.index.revoke_version("DL-OP-35KV-BUS", "v1.0", expected_lock_rev=1)
        self.assertEqual(revoked.status, "REVOKED")
        with self.assertRaises(StaleProcedureVersionError):
            self.index.revoke_version("DL-OP-35KV-BUS", "v1.0", expected_lock_rev=1)

    def test_query_active_clauses_respects_half_open_as_of(self) -> None:
        p1 = self._make_proc(
            version="v1.0",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            clause_id="CL-WIN-1",
        )
        p2 = self._make_proc(
            version="v2.0",
            effective_from="2026-06-01T00:00:00Z",
            effective_to=None,
            clause_id="CL-WIN-2",
        )
        self.index.register_version(p1)
        self.index.register_version(p2)
        at_boundary = self.index.query_active_clauses(
            substation_id="SUB-35KV-DONGCHENG", as_of="2026-06-01T00:00:00Z"
        )
        self.assertEqual([c.clause_id for c in at_boundary], ["CL-WIN-2"])
        before_boundary = self.index.query_active_clauses(
            substation_id="SUB-35KV-DONGCHENG", as_of="2026-05-31T23:59:59Z"
        )
        self.assertEqual([c.clause_id for c in before_boundary], ["CL-WIN-1"])

    def test_invalid_time_range_raises_validation_error(self) -> None:
        with self.assertRaises(ProcedureValidationError):
            self._make_proc(
                effective_from="2026-06-01T00:00:00Z",
                effective_to="2026-06-01T00:00:00Z",
            )

    def test_clause_status_lookup_and_digest_changes_on_update(self) -> None:
        p1 = self._make_proc(version="v1.0", effective_to=None, clause_id="CL-DIG-1")
        self.index.register_version(p1)
        digest_before = self.index.compute_corpus_digest()
        status = self.index.get_clause_status("CL-DIG-1")
        assert status is not None
        self.assertEqual(status["status"], "ACTIVE")
        self.index.revoke_version("DL-OP-35KV-BUS", "v1.0", expected_lock_rev=1)
        self.assertNotEqual(self.index.compute_corpus_digest(), digest_before)


if __name__ == "__main__":
    unittest.main()
