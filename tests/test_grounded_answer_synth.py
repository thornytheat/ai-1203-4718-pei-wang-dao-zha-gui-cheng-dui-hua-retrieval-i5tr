from __future__ import annotations

import unittest

from grid_dispatch_rag.grounded_answer_synth import (
    GroundedAnswerSynthesizer,
    SynthesisPolicy,
    TemperatureCalibrator,
)
from grid_dispatch_rag.scoped_clause_recall import RecallHit, RecallOutcome
from grid_dispatch_rag.stale_citation_reaper import (
    CacheFingerprint,
    ReapAndRefreshResult,
    StaleCitationNotice,
)
from grid_dispatch_rag.turn_context_resolver import TurnContextResolver


class TestGroundedAnswerSynth(unittest.TestCase):
    def setUp(self) -> None:
        self.resolver = TurnContextResolver()
        self.synth = GroundedAnswerSynthesizer()

    def _sample_hit(self, **overrides: object) -> RecallHit:
        data = {
            "clause_id": "CL-BUS-101-V2",
            "procedure_code": "DL-OP-35KV-BUS",
            "version_label": "v2.0",
            "clause_no": "4.2.1",
            "substation_id": "SUB-35KV-DONGCHENG",
            "category": "BUS_TRANSFER",
            "clearance": "STATION_OPS",
            "text": "10kV II段母线倒母线操作前，必须先退出10kV母联备自投压板，再合上100母联断路器。",
            "equipment_tags": ("10kV_BUS_II", "BUS_TIE_100", "BZT"),
            "exposure_rank": 3,
            "bm25_raw": 6.4,
            "semantic_raw": 0.72,
            "structural_raw": 1.2,
            "fused_score": 0.85,
            "ips_factor": 1.12,
            "final_score": 0.95,
            "matched_terms": ("倒母线", "备自投", "母联断路器"),
        }
        data.update(overrides)
        return RecallHit(**data)

    def test_trap44_temperature_scaling_reduces_ece(self) -> None:
        """TRAP-44: 温度缩放校准在过自信验证集上显著降低 ECE 与 NLL。"""
        # 构造典型过自信模型验证集（原始 logit 过大但真实准确率约 65%-75%）
        logits = [4.5, 4.2, 3.8, 3.5, 3.2, 2.8, -3.5, -3.2, -2.9, -4.1, 4.0, 3.6, -3.8, 3.9, 3.1, -3.0]
        labels = [1, 1, 0, 1, 0, 1, 0, 0, 1, 0, 1, 0, 0, 1, 1, 0]
        calibrator = TemperatureCalibrator(temperature=1.0, bias=0.0)
        report = calibrator.fit(logits, labels)
        self.assertGreater(report.temperature, 1.5)
        self.assertLess(report.ece_after, report.ece_before)
        self.assertLess(report.nll_after, report.nll_before)

    def test_trap44_ood_query_triggers_explicit_rejection(self) -> None:
        """TRAP-44: 合成分布外 OOD 样本触发显式拒识标记，绝不盲目高置信作答。"""
        ood_resolved = self.resolver.resolve_turn("明天周末去海边露营需要准备哪些烧烤调料和防晒霜？")
        weak_hit = self._sample_hit(
            semantic_raw=0.05,
            structural_raw=0.0,
            bm25_raw=0.0,
            final_score=0.08,
            matched_terms=(),
        )
        outcome = RecallOutcome(
            status_code="OK",
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            acl_generation=2,
            index_generation=2,
            total_active_clauses=4,
            authorized_clause_count=4,
            blocked_by_acl_count=0,
            hits=(weak_hit,),
        )
        answer = self.synth.synthesize(ood_resolved, outcome)
        self.assertEqual(answer.answer_status, "REJECT_OOD")
        self.assertTrue(answer.ood_rejected)
        self.assertEqual(answer.abstention_reason, "OOD_ENERGY_EXCEEDED")
        self.assertEqual(answer.anchors, ())

    def test_answered_synthesis_has_exact_sentence_anchors(self) -> None:
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投压板和100母联断路器怎么操作？")
        hit = self._sample_hit()
        outcome = RecallOutcome(
            status_code="OK",
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            acl_generation=2,
            index_generation=2,
            total_active_clauses=2,
            authorized_clause_count=2,
            blocked_by_acl_count=0,
            hits=(hit,),
        )
        answer = self.synth.synthesize(resolved, outcome)
        self.assertEqual(answer.answer_status, "ANSWERED")
        self.assertFalse(answer.ood_rejected)
        self.assertEqual(len(answer.anchors), 1)
        anchor = answer.anchors[0]
        self.assertEqual(hit.text[anchor.quote_start : anchor.quote_end], anchor.quoted_excerpt)
        self.assertIn("DL-OP-35KV-BUS v2.0", answer.answer_text)

    def test_unauthorized_recall_returns_abstain_unauthorized(self) -> None:
        resolved = self.resolver.resolve_turn("110kV枢纽站主变失压怎么解列？")
        outcome = RecallOutcome(
            status_code="NO_AUTHORIZED_CORPUS",
            operator_id="OP-DC",
            substation_id="SUB-110KV-SHUNING",
            acl_generation=2,
            index_generation=2,
            total_active_clauses=1,
            authorized_clause_count=0,
            blocked_by_acl_count=1,
            hits=(),
        )
        answer = self.synth.synthesize(resolved, outcome)
        self.assertEqual(answer.answer_status, "ABSTAIN_UNAUTHORIZED")
        self.assertEqual(answer.abstention_reason, "NO_AUTHORIZED_CORPUS")

    def test_empty_hit_in_domain_returns_abstain_no_evidence(self) -> None:
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线备自投压板参数")
        outcome = RecallOutcome(
            status_code="EMPTY_HIT",
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            acl_generation=2,
            index_generation=2,
            total_active_clauses=1,
            authorized_clause_count=1,
            blocked_by_acl_count=0,
            hits=(),
        )
        answer = self.synth.synthesize(resolved, outcome)
        self.assertEqual(answer.answer_status, "ABSTAIN_NO_EVIDENCE")
        self.assertFalse(answer.ood_rejected)

    def test_low_calibrated_confidence_abstains(self) -> None:
        strict_synth = GroundedAnswerSynthesizer(
            policy=SynthesisPolicy(
                calibration_temperature=2.5,
                calibration_bias=-1.0,
                min_calibrated_confidence=0.85,
                ood_energy_threshold=0.95,
            )
        )
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线操作")
        weak_hit = self._sample_hit(semantic_raw=0.25, final_score=0.25, matched_terms=("母线",))
        outcome = RecallOutcome(
            status_code="OK",
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            acl_generation=2,
            index_generation=2,
            total_active_clauses=1,
            authorized_clause_count=1,
            blocked_by_acl_count=0,
            hits=(weak_hit,),
        )
        answer = strict_synth.synthesize(resolved, outcome)
        self.assertEqual(answer.answer_status, "ABSTAIN_LOW_CONFIDENCE")
        self.assertEqual(answer.abstention_reason, "CALIBRATED_CONFIDENCE_BELOW_THRESHOLD")

    def test_stale_citation_warning_included_in_answer(self) -> None:
        resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投怎么操作？")
        hit = self._sample_hit(version_label="v2.1", clause_id="CL-BUS-101-V21")
        outcome = RecallOutcome(
            status_code="OK",
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            acl_generation=3,
            index_generation=4,
            total_active_clauses=2,
            authorized_clause_count=2,
            blocked_by_acl_count=0,
            hits=(hit,),
        )
        reap = ReapAndRefreshResult(
            cache_status="INVALIDATED_RECOMPUTED",
            cache_key="k1",
            retriggered_recall=True,
            stage_order=("acl_snapshot", "scoped_recall"),
            fingerprint=CacheFingerprint("1.0.0", "cfg", "up", 3, 4),
            stale_notices=(
                StaleCitationNotice(
                    clause_id="CL-BUS-101-V2",
                    procedure_code="DL-OP-35KV-BUS",
                    old_version_label="v2.0",
                    invalidation_code="PROCEDURE_SUPERSEDED",
                    detail="已升版",
                    cited_turn_no=1,
                ),
            ),
            retained_clause_ids=(),
            refreshed_clause_ids=("CL-BUS-101-V21",),
        )
        answer = self.synth.synthesize(resolved, outcome, reap_result=reap)
        self.assertIsNotNone(answer.stale_warning)
        self.assertIn("[版本更新提醒]", answer.answer_text)
        self.assertIn("DL-OP-35KV-BUS@v2.0", answer.answer_text)


if __name__ == "__main__":
    unittest.main()
