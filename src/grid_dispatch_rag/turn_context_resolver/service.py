from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from grid_dispatch_rag.turn_context_resolver.contracts import (
    CoreferenceResolution,
    DialogTurnRecord,
    EntitySpan,
    ResolvedQuery,
    TokenSpan,
)

DOMAIN_LEXICON: tuple[str, ...] = tuple(
    sorted(
        {
            "倒母线",
            "倒闸",
            "备自投",
            "母联断路器",
            "母联开关",
            "母联",
            "断路器",
            "隔离开关",
            "接地刀闸",
            "接地线",
            "验电器",
            "验电",
            "压板",
            "母差保护",
            "电压互感器",
            "二次空气开关",
            "二次空开",
            "熔断器",
            "环网柜",
            "合环",
            "解环",
            "解列",
            "主变",
            "失压",
            "五防",
            "红外测温",
            "检修",
            "冷备用",
            "热备用",
            "反送电",
            "三相",
            "电流平衡",
            "相序",
            "负荷",
            "东城线",
            "东城站",
            "南桥",
            "枢纽",
            "气压表",
            "母线",
            "开关",
            "保护",
            "停电",
            "送电",
            "调度",
            "配网",
            "地调",
            "配调",
            "操作",
            "规程",
            "条款",
            "变电站",
            "配电室",
        },
        key=len,
        reverse=True,
    )
)

DOMAIN_ASCII_TERMS: frozenset[str] = frozenset(
    {"10kv", "35kv", "110kv", "sf6", "bzt", "pt", "ct", "ii", "100", "112", "1127", "204", "1101"}
)

ENTITY_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("BUS", "10kV_BUS_II", re.compile(r"(?:10kv\s*)?(?:ii|2|二)段母线")),
    ("BUS", "10kV_BUS_I", re.compile(r"(?:10kv\s*)?(?:i|1|一)段母线")),
    ("BREAKER", "BUS_TIE_100", re.compile(r"100(?:号)?母联(?:断路器|开关)?")),
    ("BREAKER", "BREAKER_204", re.compile(r"204(?:号)?(?:环网柜)?(?:断路器|开关)?")),
    ("BREAKER", "BREAKER_1101", re.compile(r"1101(?:号)?(?:断路器|开关)?")),
    ("FEEDER", "FEEDER_112", re.compile(r"112(?:东城线|线路|断路器)?")),
    ("GROUND", "GROUND_SWITCH", re.compile(r"(?:1127)?接地刀闸|临时接地线|接地线")),
    ("PROTECTION", "BZT", re.compile(r"(?:10kv)?(?:母联)?备自投(?:压板)?")),
    ("PROTECTION", "PT_10KV", re.compile(r"(?:ii段)?电压互感器(?:二次空(?:气)?开(?:关)?)?")),
    ("PROTECTION", "PROTECTION", re.compile(r"母差保护|低频减载闭锁压板")),
    ("TRANSFORMER", "MAIN_XFMR_1", re.compile(r"1号主变|主变")),
    ("INSPECTION", "INFRARED_SCAN", re.compile(r"红外测温")),
)

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "BUS_TRANSFER": ("倒母线", "母联", "母线", "备自投", "母差保护", "电压互感器"),
    "GROUNDING": ("接地", "接地刀闸", "接地线", "验电", "五防", "检修"),
    "BREAKER_SWITCH": ("环网柜", "合环", "解环", "sf6", "204", "断路器"),
    "BZT_CONTROL": ("备自投", "压板", "母联控制电源"),
    "EMERGENCY_ISLAND": ("解列", "主变", "失压", "1101", "110kv", "低频减载"),
}

PRONOUN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"刚才那(?:条|个)"),
    re.compile(r"上一条提到的"),
    re.compile(r"上述(?:设备|母线|开关|线路|条款)"),
    re.compile(r"该(?:母线|开关|间隔|线路|断路器)"),
    re.compile(r"它(?:上面|下面)?"),
)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF


def _is_ascii_alnum(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in {"_", "-"}


class OffsetPreservingTokenizer:
    """全半角/组合字符/Emoji 安全的字符级 Offset 精确映射分词器（TRAP-45）。"""

    def normalize_with_offsets(self, raw_text: str) -> tuple[str, list[tuple[int, int]]]:
        """将原始文本执行 NFKC 与小写归一，同时为每个归一字符保留精确原文 [start, end) 区间。"""
        norm_chars: list[str] = []
        char_offsets: list[tuple[int, int]] = []
        length = len(raw_text)
        cursor = 0

        while cursor < length:
            cluster_start = cursor
            cursor += 1
            while cursor < length and unicodedata.category(raw_text[cursor]).startswith("M"):
                cursor += 1
            cluster = raw_text[cluster_start:cursor]
            normalized_cluster = unicodedata.normalize("NFKC", cluster).lower()
            if not normalized_cluster:
                continue
            for out_ch in normalized_cluster:
                norm_chars.append(out_ch)
                char_offsets.append((cluster_start, cursor))

        return "".join(norm_chars), char_offsets

    def tokenize(self, raw_text: str) -> tuple[str, list[tuple[int, int]], list[TokenSpan]]:
        normalized, offsets = self.normalize_with_offsets(raw_text)
        spans: list[TokenSpan] = []
        pos = 0
        total = len(normalized)

        while pos < total:
            ch = normalized[pos]
            if ch.isspace() or unicodedata.category(ch).startswith(("P", "S", "C")):
                pos += 1
                continue

            if _is_ascii_alnum(ch) or ch.isalpha() and not _is_cjk(ch):
                end_pos = pos + 1
                while end_pos < total and (
                    _is_ascii_alnum(normalized[end_pos])
                    or (normalized[end_pos].isalpha() and not _is_cjk(normalized[end_pos]))
                ):
                    end_pos += 1
                orig_start = offsets[pos][0]
                orig_end = offsets[end_pos - 1][1]
                token_val = normalized[pos:end_pos]
                spans.append(
                    TokenSpan(
                        token=token_val,
                        raw_text=raw_text[orig_start:orig_end],
                        start=orig_start,
                        end=orig_end,
                        token_type="ALNUM",
                    )
                )
                pos = end_pos
                continue

            if _is_cjk(ch):
                matched_word = self._match_lexicon(normalized, pos)
                if matched_word is not None:
                    end_pos = pos + len(matched_word)
                    orig_start = offsets[pos][0]
                    orig_end = offsets[end_pos - 1][1]
                    spans.append(
                        TokenSpan(
                            token=matched_word,
                            raw_text=raw_text[orig_start:orig_end],
                            start=orig_start,
                            end=orig_end,
                            token_type="DOMAIN_TERM",
                        )
                    )
                    pos = end_pos
                    continue

                cjk_end = pos + 1
                while cjk_end < total and _is_cjk(normalized[cjk_end]):
                    if self._match_lexicon(normalized, cjk_end) is not None:
                        break
                    cjk_end += 1
                segment_len = cjk_end - pos
                if segment_len == 1:
                    orig_start, orig_end = offsets[pos]
                    spans.append(
                        TokenSpan(
                            token=normalized[pos:pos + 1],
                            raw_text=raw_text[orig_start:orig_end],
                            start=orig_start,
                            end=orig_end,
                            token_type="CJK_CHAR",
                        )
                    )
                else:
                    for idx in range(pos, cjk_end - 1):
                        orig_start = offsets[idx][0]
                        orig_end = offsets[idx + 1][1]
                        spans.append(
                            TokenSpan(
                                token=normalized[idx : idx + 2],
                                raw_text=raw_text[orig_start:orig_end],
                                start=orig_start,
                                end=orig_end,
                                token_type="CJK_BIGRAM",
                            )
                        )
                pos = cjk_end
                continue

            pos += 1

        return normalized, offsets, spans

    @staticmethod
    def _match_lexicon(normalized: str, pos: int) -> str | None:
        for term in DOMAIN_LEXICON:
            if normalized.startswith(term, pos):
                return term
        return None

    def extract_entities(
        self,
        raw_text: str,
        normalized: str,
        offsets: list[tuple[int, int]],
    ) -> list[EntitySpan]:
        entities: list[EntitySpan] = []
        seen_bounds: set[tuple[int, int, str]] = set()
        for entity_type, canonical_tag, pattern in ENTITY_PATTERNS:
            for match in pattern.finditer(normalized):
                n_start, n_end = match.span()
                if n_start >= len(offsets) or n_end <= n_start or n_end > len(offsets):
                    continue
                orig_start = offsets[n_start][0]
                orig_end = offsets[n_end - 1][1]
                key = (orig_start, orig_end, canonical_tag)
                if key in seen_bounds:
                    continue
                seen_bounds.add(key)
                entities.append(
                    EntitySpan(
                        entity_type=entity_type,
                        canonical_tag=canonical_tag,
                        surface_text=raw_text[orig_start:orig_end],
                        start=orig_start,
                        end=orig_end,
                    )
                )
        entities.sort(key=lambda item: (item.start, -(item.end - item.start), item.canonical_tag))
        return entities


class TurnContextResolver:
    """多轮配网倒闸问答指代消解、查询改写与字符级 Span 校验服务。"""

    def __init__(self, max_history_turns: int = 6) -> None:
        self._tokenizer = OffsetPreservingTokenizer()
        self._max_history_turns = max(1, int(max_history_turns))

    @property
    def tokenizer(self) -> OffsetPreservingTokenizer:
        return self._tokenizer

    def resolve_turn(
        self,
        raw_query: str,
        history: Sequence[DialogTurnRecord] = (),
    ) -> ResolvedQuery:
        normalized, offsets, token_spans = self._tokenizer.tokenize(raw_query)
        entities = self._tokenizer.extract_entities(raw_query, normalized, offsets)

        recent_history = list(history)[-self._max_history_turns :]
        last_anchor_surface, last_anchor_turn, inherited_tags = self._find_recent_anchor(recent_history)

        coreferences: list[CoreferenceResolution] = []
        rewritten = normalized
        if last_anchor_surface and last_anchor_turn is not None:
            for pattern in PRONOUN_PATTERNS:
                for match in pattern.finditer(normalized):
                    p_start, p_end = match.span()
                    if p_start >= len(offsets) or p_end > len(offsets):
                        continue
                    orig_start = offsets[p_start][0]
                    orig_end = offsets[p_end - 1][1]
                    coreferences.append(
                        CoreferenceResolution(
                            pronoun=raw_query[orig_start:orig_end],
                            pronoun_start=orig_start,
                            pronoun_end=orig_end,
                            resolved_entity=last_anchor_surface,
                            source_turn_no=last_anchor_turn,
                        )
                    )
            if coreferences:
                for pattern in PRONOUN_PATTERNS:
                    rewritten = pattern.sub(last_anchor_surface, rewritten)

        equipment_tags = list(dict.fromkeys(entity.canonical_tag for entity in entities))
        if coreferences:
            for tag in inherited_tags:
                if tag not in equipment_tags:
                    equipment_tags.append(tag)

        _, _, rewritten_spans = self._tokenizer.tokenize(rewritten)
        rewritten_tokens = tuple(span.token for span in rewritten_spans)
        inferred_categories = self._infer_categories(rewritten, rewritten_tokens, equipment_tags)
        domain_ratio = self._compute_domain_ratio(rewritten_tokens, entities)

        return ResolvedQuery(
            raw_query=raw_query,
            normalized_query=normalized,
            rewritten_query=rewritten,
            tokens=tuple(token_spans),
            rewritten_tokens=rewritten_tokens,
            entities=tuple(entities),
            equipment_tags=tuple(equipment_tags),
            coreferences=tuple(coreferences),
            inferred_categories=tuple(inferred_categories),
            domain_term_ratio=domain_ratio,
        )

    @staticmethod
    def _find_recent_anchor(
        history: Sequence[DialogTurnRecord],
    ) -> tuple[str | None, int | None, tuple[str, ...]]:
        for turn in reversed(history):
            if turn.entities:
                primary = turn.entities[0]
                tags = tuple(dict.fromkeys([*(e.canonical_tag for e in turn.entities), *turn.equipment_tags]))
                return primary.surface_text, turn.turn_no, tags
            if turn.equipment_tags:
                return turn.equipment_tags[0], turn.turn_no, turn.equipment_tags
        return None, None, ()

    @staticmethod
    def _infer_categories(
        rewritten: str,
        tokens: Sequence[str],
        equipment_tags: Sequence[str],
    ) -> list[str]:
        scored: list[tuple[int, str]] = []
        token_set = set(tokens)
        for category, keywords in CATEGORY_KEYWORDS.items():
            hits = sum(1 for kw in keywords if kw in rewritten or kw in token_set)
            if category == "BUS_TRANSFER" and "10kV_BUS_II" in equipment_tags:
                hits += 1
            if category == "GROUNDING" and "GROUND_SWITCH" in equipment_tags:
                hits += 1
            if category == "EMERGENCY_ISLAND" and "MAIN_XFMR_1" in equipment_tags:
                hits += 1
            if hits > 0:
                scored.append((hits, category))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [cat for _, cat in scored]

    @staticmethod
    def _compute_domain_ratio(
        tokens: Sequence[str],
        entities: Sequence[EntitySpan],
    ) -> float:
        if not tokens:
            return 0.0
        domain_set = set(DOMAIN_LEXICON) | DOMAIN_ASCII_TERMS
        domain_hits = sum(1 for tok in tokens if tok in domain_set)
        boost = min(len(entities), 2) * 0.15
        return min(1.0, (domain_hits / max(len(tokens), 1)) + boost)
