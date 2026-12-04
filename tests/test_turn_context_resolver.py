from __future__ import annotations

import unittest

from grid_dispatch_rag.turn_context_resolver import (
    DialogTurnRecord,
    EntitySpan,
    OffsetPreservingTokenizer,
    TurnContextResolver,
)


class TestTurnContextResolver(unittest.TestCase):
    def setUp(self) -> None:
        self.tokenizer = OffsetPreservingTokenizer()
        self.resolver = TurnContextResolver(max_history_turns=4)

    def test_trap45_mixed_fullwidth_emoji_combining_offsets_exact(self) -> None:
        """TRAP-45: 全角字符、Emoji 与组合音标混排文本，所有 Token 与实体 Span 回切原文逐字吻合。"""
        raw = "⚡巡检：１０ｋＶ　II段母线（Cafe\u0301站）100母联断路器🔌退备自投压板？"
        normalized, offsets, spans = self.tokenizer.tokenize(raw)
        self.assertTrue(spans)
        for span in spans:
            self.assertTrue(
                span.matches_source(raw),
                f"Offset错位: token={span.token} raw[{span.start}:{span.end}]={raw[span.start:span.end]!r} vs {span.raw_text!r}",
            )
        kv_tokens = [span for span in spans if span.token == "10kv"]
        self.assertEqual(len(kv_tokens), 1)
        self.assertEqual(raw[kv_tokens[0].start : kv_tokens[0].end], "１０ｋＶ")

        cafe_tokens = [span for span in spans if "caf" in span.token]
        self.assertEqual(len(cafe_tokens), 1)
        self.assertEqual(raw[cafe_tokens[0].start : cafe_tokens[0].end], "Cafe\u0301")

        entities = self.tokenizer.extract_entities(raw, normalized, offsets)
        self.assertTrue(any(ent.canonical_tag == "10kV_BUS_II" for ent in entities))
        self.assertTrue(any(ent.canonical_tag == "BUS_TIE_100" for ent in entities))
        for ent in entities:
            self.assertTrue(ent.verify_alignment(raw))

    def test_coreference_resolution_from_previous_turn(self) -> None:
        turn1_resolved = self.resolver.resolve_turn("10kV II段母线倒母线前备自投压板怎么操作？")
        history = [
            DialogTurnRecord(
                turn_no=1,
                raw_query=turn1_resolved.raw_query,
                rewritten_query=turn1_resolved.rewritten_query,
                entities=turn1_resolved.entities,
                equipment_tags=turn1_resolved.equipment_tags,
            )
        ]
        turn2_resolved = self.resolver.resolve_turn("负荷转完后，它上面的电压互感器二次空开怎么断开？", history=history)
        self.assertTrue(turn2_resolved.coreferences)
        self.assertIn("10kV II段母线", turn2_resolved.rewritten_query)
        self.assertIn("10kV_BUS_II", turn2_resolved.equipment_tags)
        self.assertIn("PT_10KV", turn2_resolved.equipment_tags)

    def test_no_coreference_without_history(self) -> None:
        resolved = self.resolver.resolve_turn("它上面的电压互感器怎么处理？", history=())
        self.assertEqual(resolved.coreferences, ())
        self.assertIn("电压互感器", resolved.rewritten_query)

    def test_inferred_categories_for_grounding_query(self) -> None:
        resolved = self.resolver.resolve_turn("112东城线转检修前如何验电并合上1127接地刀闸？")
        self.assertIn("GROUNDING", resolved.inferred_categories)
        self.assertIn("FEEDER_112", resolved.equipment_tags)
        self.assertIn("GROUND_SWITCH", resolved.equipment_tags)

    def test_domain_term_ratio_distinguishes_in_domain_vs_chitchat(self) -> None:
        in_domain = self.resolver.resolve_turn("10kV母联断路器倒母线前怎么退出备自投压板？")
        out_domain = self.resolver.resolve_turn("周末海边烧烤露营带什么调料？")
        self.assertGreater(in_domain.domain_term_ratio, 0.5)
        self.assertLess(out_domain.domain_term_ratio, 0.1)

    def test_history_window_respects_max_history_turns(self) -> None:
        old_entity = EntitySpan("BUS", "10kV_BUS_I", "10kV I段母线", 0, 9)
        new_entity = EntitySpan("FEEDER", "FEEDER_112", "112东城线", 0, 6)
        history = [
            DialogTurnRecord(1, "10kV I段母线", "10kV i段母线", entities=(old_entity,)),
            DialogTurnRecord(2, "112东城线停电", "112东城线停电", entities=(new_entity,)),
        ]
        resolved = self.resolver.resolve_turn("该线路验电步骤是什么？", history=history)
        self.assertTrue(resolved.coreferences)
        self.assertEqual(resolved.coreferences[0].resolved_entity, "112东城线")
        self.assertEqual(resolved.coreferences[0].source_turn_no, 2)

    def test_empty_query_handled_gracefully(self) -> None:
        resolved = self.resolver.resolve_turn("   ")
        self.assertEqual(resolved.tokens, ())
        self.assertEqual(resolved.domain_term_ratio, 0.0)


if __name__ == "__main__":
    unittest.main()
