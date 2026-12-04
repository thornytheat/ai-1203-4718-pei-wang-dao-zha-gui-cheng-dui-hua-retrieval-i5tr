from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_dispatch_rag.procedure_ver_index import ProcedureVersion, ProcedureVersionIndex
from grid_dispatch_rag.scoped_clause_recall import ScopedClauseRecallService
from grid_dispatch_rag.stale_citation_reaper import (
    CyclicStageDependencyError,
    HistoricalCitation,
    StageGraph,
    StaleCitationReaper,
)
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore
from grid_dispatch_rag.turn_context_resolver import TurnContextResolver


class TestStaleCitationReaper(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "reaper.sqlite"
        self.acl_store = SubstationAclStore(self.db_path)
        self.proc_index = ProcedureVersionIndex(self.db_path)
        self.resolver = TurnContextResolver()
        self.recall = ScopedClauseRecallService(self.acl_store, self.proc_index)
        self.reaper = StaleCitationReaper(
            self.acl_store, self.proc_index, self.recall, code_version="1.0.0"
        )
        self._seed()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        self.acl_store.create_rule(
            AclRule.from_dict(
                {
                    "rule_id": "ACL-R1",
                    "operator_id": "OP-DC",
                    "role": "SHIFT_OPERATOR",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "region": "EAST",
                    "max_clearance": "STATION_OPS",
                    "allowed_categories": ["BUS_TRANSFER"],
                    "effect": "ALLOW",
                    "priority": 60,
                }
            )
        )
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-OP-35KV-BUS",
                    "version_label": "v2.0",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "category": "BUS_TRANSFER",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": None,
                    "title": "母线倒闸v2.0",
                    "clauses": [
                        {
                            "clause_id": "CL-BUS-V20",
                            "clause_no": "4.2.1",
                            "equipment_tags": ["10kV_BUS_II", "BUS_TIE_100", "BZT"],
                            "exposure_rank": 3,
                            "text": "10kV II段母线倒母线前必须先退出备自投压板并合上100母联断路器。",
                        }
                    ],
                }
            )
        )

    def test_trap54_stage_graph_detects_cycle(self) -> None:
        """TRAP-54: 多阶段计算图出现环依赖时必须立即抛出 CyclicStageDependencyError。"""
        cyclic = StageGraph(
            {
                "acl_snapshot": ("answer_synth",),
                "scoped_recall": ("acl_snapshot",),
                "answer_synth": ("scoped_recall",),
            }
        )
        with self.assertRaises(CyclicStageDependencyError) as ctx:
            cyclic.topological_order()
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 3)

    def test_trap54_config_hash_change_invalidates_cache_and_recomputes(self) -> None:
        """TRAP-54: 修改上游超参导致配置哈希变更后，拒绝旧缓存并重算下游检索。"""
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投怎么操作？")
        _, first_report = self.reaper.verify_and_recall(
            session_id="S1",
            resolved_query=resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            config_hash="cfg_hash_v1",
            as_of="2026-12-03T08:00:00Z",
        )
        self.assertEqual(first_report.cache_status, "MISS_COMPUTED")

        _, hit_report = self.reaper.verify_and_recall(
            session_id="S1",
            resolved_query=resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            config_hash="cfg_hash_v1",
            as_of="2026-12-03T08:00:00Z",
        )
        self.assertEqual(hit_report.cache_status, "HIT")
        self.assertFalse(hit_report.retriggered_recall)

        _, invalidated_report = self.reaper.verify_and_recall(
            session_id="S1",
            resolved_query=resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            config_hash="cfg_hash_v2",
            as_of="2026-12-03T08:00:00Z",
        )
        self.assertEqual(invalidated_report.cache_status, "INVALIDATED_RECOMPUTED")
        self.assertTrue(invalidated_report.retriggered_recall)
        self.assertIn("CACHE_FINGERPRINT_CHANGED", invalidated_report.invalidation_reasons)

    def test_procedure_supersede_reaps_old_citation_and_retrieves_new_version(self) -> None:
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投压板怎么操作？")
        old_citation = HistoricalCitation(
            clause_id="CL-BUS-V20",
            procedure_code="DL-OP-35KV-BUS",
            version_label="v2.0",
            substation_id="SUB-35KV-DONGCHENG",
            category="BUS_TRANSFER",
            clearance="STATION_OPS",
            cited_turn_no=1,
            acl_generation=self.acl_store.get_generation(),
            index_generation=self.proc_index.get_generation(),
            config_hash="cfg_1",
        )
        new_proc = ProcedureVersion.from_dict(
            {
                "procedure_code": "DL-OP-35KV-BUS",
                "version_label": "v2.1",
                "substation_id": "SUB-35KV-DONGCHENG",
                "category": "BUS_TRANSFER",
                "clearance": "STATION_OPS",
                "status": "ACTIVE",
                "effective_from": "2026-12-03T09:00:00Z",
                "effective_to": None,
                "title": "母线倒闸v2.1",
                "clauses": [
                    {
                        "clause_id": "CL-BUS-V21",
                        "clause_no": "4.2.1",
                        "equipment_tags": ["10kV_BUS_II", "BUS_TIE_100", "BZT", "INFRARED_SCAN"],
                        "exposure_rank": 2,
                        "text": "10kV II段母线倒母线前须退出备自投压板并增加红外测温后再合上100母联断路器。",
                    }
                ],
            }
        )
        self.proc_index.supersede_and_publish("v2.0", 1, new_proc)

        outcome, report = self.reaper.verify_and_recall(
            session_id="S2",
            resolved_query=resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            config_hash="cfg_1",
            historical_citations=[old_citation],
            as_of="2026-12-03T09:30:00Z",
        )
        self.assertTrue(report.retriggered_recall)
        self.assertEqual(len(report.stale_notices), 1)
        self.assertEqual(report.stale_notices[0].invalidation_code, "PROCEDURE_SUPERSEDED")
        self.assertEqual([hit.clause_id for hit in outcome.hits], ["CL-BUS-V21"])

    def test_acl_revocation_reaps_historical_citation(self) -> None:
        old_citation = HistoricalCitation(
            clause_id="CL-BUS-V20",
            procedure_code="DL-OP-35KV-BUS",
            version_label="v2.0",
            substation_id="SUB-35KV-DONGCHENG",
            category="BUS_TRANSFER",
            clearance="STATION_OPS",
            cited_turn_no=1,
            acl_generation=self.acl_store.get_generation(),
            index_generation=self.proc_index.get_generation(),
            config_hash="cfg_1",
        )
        self.acl_store.revoke_rule("ACL-R1", expected_version=1, reason="临时停权")
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线")
        outcome, report = self.reaper.verify_and_recall(
            session_id="S3",
            resolved_query=resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            config_hash="cfg_1",
            historical_citations=[old_citation],
            as_of="2026-12-03T09:30:00Z",
        )
        self.assertEqual(outcome.status_code, "NO_AUTHORIZED_CORPUS")
        self.assertEqual(report.stale_notices[0].invalidation_code, "ACL_REVOKED")

    def test_valid_citation_retained_without_stale_notice(self) -> None:
        citation = HistoricalCitation(
            clause_id="CL-BUS-V20",
            procedure_code="DL-OP-35KV-BUS",
            version_label="v2.0",
            substation_id="SUB-35KV-DONGCHENG",
            category="BUS_TRANSFER",
            clearance="STATION_OPS",
            cited_turn_no=1,
            acl_generation=self.acl_store.get_generation(),
            index_generation=self.proc_index.get_generation(),
            config_hash="cfg_1",
        )
        stale, retained = self.reaper.inspect_historical_citations(
            [citation],
            operator_id="OP-DC",
            current_config_hash="cfg_1",
            as_of="2026-12-03T08:30:00Z",
        )
        self.assertEqual(stale, [])
        self.assertEqual(retained, ["CL-BUS-V20"])

    def test_missing_clause_marked_as_clause_missing(self) -> None:
        ghost = HistoricalCitation(
            clause_id="CL-NOT-EXIST",
            procedure_code="DL-UNKNOWN",
            version_label="v0.1",
            substation_id="SUB-35KV-DONGCHENG",
            category="BUS_TRANSFER",
            clearance="STATION_OPS",
            cited_turn_no=1,
            acl_generation=1,
            index_generation=1,
            config_hash="cfg_1",
        )
        stale, retained = self.reaper.inspect_historical_citations(
            [ghost],
            operator_id="OP-DC",
            current_config_hash="cfg_1",
        )
        self.assertEqual(retained, [])
        self.assertEqual(stale[0].invalidation_code, "CLAUSE_MISSING")

    def test_default_stage_graph_topological_order_respects_dependencies(self) -> None:
        order = StageGraph().topological_order()
        self.assertLess(order.index("acl_snapshot"), order.index("scoped_recall"))
        self.assertLess(order.index("procedure_index"), order.index("scoped_recall"))
        self.assertLess(order.index("scoped_recall"), order.index("citation_reaper"))
        self.assertLess(order.index("citation_reaper"), order.index("answer_synth"))


if __name__ == "__main__":
    unittest.main()
