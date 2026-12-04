from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_dispatch_rag.procedure_ver_index import ClauseDocument, ProcedureVersion, ProcedureVersionIndex
from grid_dispatch_rag.scoped_clause_recall import (
    RecallPolicy,
    RetrievalQualityEvaluator,
    ScopedClauseRecallService,
)
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore
from grid_dispatch_rag.turn_context_resolver import TurnContextResolver


class TestScopedClauseRecall(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "recall.sqlite"
        self.acl_store = SubstationAclStore(self.db_path)
        self.proc_index = ProcedureVersionIndex(self.db_path)
        self.resolver = TurnContextResolver()
        self.recall = ScopedClauseRecallService(self.acl_store, self.proc_index)
        self._seed_fixture()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_fixture(self) -> None:
        self.acl_store.create_rule(
            AclRule.from_dict(
                {
                    "rule_id": "ACL-DC-OPS",
                    "operator_id": "OP-DC",
                    "role": "SHIFT_OPERATOR",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "region": "EAST",
                    "max_clearance": "STATION_OPS",
                    "allowed_categories": ["BUS_TRANSFER", "GROUNDING"],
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
                    "title": "东城站倒母线规程",
                    "clauses": [
                        {
                            "clause_id": "CL-BUS-1",
                            "clause_no": "4.2.1",
                            "equipment_tags": ["10kV_BUS_II", "BUS_TIE_100", "BZT"],
                            "exposure_rank": 6,
                            "text": "10kV II段母线倒母线前必须先退出10kV母联备自投压板，再合上100母联断路器。",
                        },
                        {
                            "clause_id": "CL-BUS-2",
                            "clause_no": "4.2.2",
                            "equipment_tags": ["10kV_BUS_II", "PT_10KV"],
                            "exposure_rank": 1,
                            "text": "10kV II段母线负荷转完后须断开电压互感器二次空气开关并切换母差保护。",
                        },
                    ],
                }
            )
        )
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-OP-35KV-SECRET",
                    "version_label": "v1.0",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "category": "BUS_TRANSFER",
                    "clearance": "EMERGENCY_COMMAND",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": None,
                    "title": "受控应急规程",
                    "clauses": [
                        {
                            "clause_id": "CL-SEC-9",
                            "clause_no": "9.9.9",
                            "equipment_tags": ["10kV_BUS_II", "BUS_TIE_100", "BZT"],
                            "exposure_rank": 1,
                            "text": "10kV II段母线受控应急倒母线特别指令，必须退出备自投压板并上报地调。",
                        }
                    ],
                }
            )
        )

    def test_pre_filter_acl_never_leaks_unauthorized_clauses(self) -> None:
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投压板和100母联断路器怎么操作？")
        outcome = self.recall.recall(
            resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            as_of="2026-12-03T08:00:00Z",
        )
        self.assertEqual(outcome.status_code, "OK")
        self.assertEqual(outcome.blocked_by_acl_count, 1)
        self.assertNotIn("CL-SEC-9", [hit.clause_id for hit in outcome.hits])
        self.assertEqual(outcome.hits[0].clause_id, "CL-BUS-1")

    def test_trap50_channel_scale_invariance(self) -> None:
        """TRAP-50: 放大任一召回路原始分常数倍不影响 RRF+分位数融合排序。"""
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投压板和电压互感器如何操作？")
        base_out = self.recall.recall(
            resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            as_of="2026-12-03T08:00:00Z",
        )
        scaled_out = self.recall.recall(
            resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            as_of="2026-12-03T08:00:00Z",
            channel_scales={"bm25": 1000.0, "semantic": 0.001, "structural": 500.0},
        )
        self.assertEqual(
            [hit.clause_id for hit in base_out.hits],
            [hit.clause_id for hit in scaled_out.hits],
        )
        for b_hit, s_hit in zip(base_out.hits, scaled_out.hits):
            self.assertAlmostEqual(b_hit.fused_score, s_hit.fused_score, places=6)

    def test_trap50_ips_debiasing_lifts_tail_high_quality_clause(self) -> None:
        """TRAP-50: IPS 逆倾向加权纠偏使低曝光位的高质量条款在同等相关度下排名超越头部偏置项。"""
        head_doc = ClauseDocument(
            clause_id="CL-HEAD",
            procedure_code="P1",
            version_label="v1",
            substation_id="SUB-1",
            category="BUS_TRANSFER",
            clearance="STATION_OPS",
            clause_no="1.1",
            text="头部条款",
            equipment_tags=("10kV_BUS_II",),
            exposure_rank=1,
        )
        tail_doc = ClauseDocument(
            clause_id="CL-TAIL",
            procedure_code="P1",
            version_label="v1",
            substation_id="SUB-1",
            category="BUS_TRANSFER",
            clearance="STATION_OPS",
            clause_no="1.2",
            text="尾部高质条款",
            equipment_tags=("10kV_BUS_II",),
            exposure_rank=8,
        )
        no_ips = self.recall.fuse_channel_scores(
            clauses=[head_doc, tail_doc],
            bm25_scores={"CL-HEAD": 5.0, "CL-TAIL": 4.95},
            semantic_scores={"CL-HEAD": 0.65, "CL-TAIL": 0.68},
            structural_scores={"CL-HEAD": 1.0, "CL-TAIL": 1.0},
            matched_terms_map={"CL-HEAD": ("母线",), "CL-TAIL": ("母线",)},
            policy=RecallPolicy(ips_enabled=False),
        )
        with_ips = self.recall.fuse_channel_scores(
            clauses=[head_doc, tail_doc],
            bm25_scores={"CL-HEAD": 5.0, "CL-TAIL": 4.95},
            semantic_scores={"CL-HEAD": 0.65, "CL-TAIL": 0.68},
            structural_scores={"CL-HEAD": 1.0, "CL-TAIL": 1.0},
            matched_terms_map={"CL-HEAD": ("母线",), "CL-TAIL": ("母线",)},
            policy=RecallPolicy(ips_enabled=True),
        )
        self.assertEqual(no_ips[0].clause_id, "CL-HEAD")
        self.assertEqual(with_ips[0].clause_id, "CL-TAIL")
        self.assertGreater(with_ips[0].ips_factor, 1.0)

    def test_trap43_zero_positive_and_empty_hit_safe_semantics(self) -> None:
        """TRAP-43: 无命中查询与全负样本桶评估绝不触发 0/0 异常，返回约定状态码与空集计数。"""
        evaluator = RetrievalQualityEvaluator()
        zero_pos = evaluator.evaluate_batch(
            predictions=[[("CL-BUS-1", 0.8)], [("CL-BUS-2", 0.2)]],
            ground_truths=[set(), set()],
            k=5,
        )
        self.assertEqual(zero_pos.status_code, "ZERO_POSITIVE_EVAL")
        self.assertEqual(zero_pos.empty_positive_count, 2)
        self.assertFalse(zero_pos.metrics_valid)
        self.assertEqual(zero_pos.mean_ndcg_at_k, 0.0)

        partial = evaluator.evaluate_batch(
            predictions=[[("CL-BUS-1", 0.9), ("CL-BUS-2", 0.2)], [("CL-BUS-2", 0.1)]],
            ground_truths=[{"CL-BUS-1"}, set()],
            k=5,
        )
        self.assertEqual(partial.status_code, "PARTIAL_EMPTY_POSITIVE")
        self.assertEqual(partial.empty_positive_count, 1)
        self.assertTrue(partial.metrics_valid)
        self.assertAlmostEqual(partial.mean_ndcg_at_k, 1.0, places=4)
        self.assertAlmostEqual(partial.mean_pr_auc, 1.0, places=4)

    def test_no_authorized_corpus_status_for_unauthorized_operator(self) -> None:
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线")
        outcome = self.recall.recall(
            resolved,
            operator_id="OP-OUTSIDER",
            substation_id="SUB-35KV-DONGCHENG",
            as_of="2026-12-03T08:00:00Z",
        )
        self.assertEqual(outcome.status_code, "NO_AUTHORIZED_CORPUS")
        self.assertEqual(outcome.hits, ())
        self.assertEqual(outcome.authorized_clause_count, 0)

    def test_empty_hit_status_for_unrelated_terms(self) -> None:
        resolved = self.resolver.resolve_turn("超导量子磁悬浮液氦冷却参数是什么？")
        outcome = self.recall.recall(
            resolved,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            as_of="2026-12-03T08:00:00Z",
        )
        self.assertEqual(outcome.status_code, "EMPTY_HIT")
        self.assertEqual(outcome.hits, ())

    def test_empty_eval_batch_returns_safe_summary(self) -> None:
        evaluator = RetrievalQualityEvaluator()
        summary = evaluator.evaluate_batch([], [])
        self.assertEqual(summary.status_code, "EMPTY_EVAL_BATCH")
        self.assertFalse(summary.metrics_valid)


if __name__ == "__main__":
    unittest.main()
