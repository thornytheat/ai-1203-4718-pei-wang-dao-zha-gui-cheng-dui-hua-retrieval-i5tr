from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TokenSpan:
    token: str
    raw_text: str
    start: int
    end: int
    token_type: str = "TERM"

    def matches_source(self, source_text: str) -> bool:
        return (
            0 <= self.start <= self.end <= len(source_text)
            and source_text[self.start : self.end] == self.raw_text
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "raw_text": self.raw_text,
            "start": self.start,
            "end": self.end,
            "token_type": self.token_type,
        }


@dataclass(frozen=True)
class EntitySpan:
    entity_type: str
    canonical_tag: str
    surface_text: str
    start: int
    end: int

    def verify_alignment(self, source_text: str) -> bool:
        return (
            0 <= self.start <= self.end <= len(source_text)
            and source_text[self.start : self.end] == self.surface_text
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type,
            "canonical_tag": self.canonical_tag,
            "surface_text": self.surface_text,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class CoreferenceResolution:
    pronoun: str
    pronoun_start: int
    pronoun_end: int
    resolved_entity: str
    source_turn_no: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pronoun": self.pronoun,
            "pronoun_start": self.pronoun_start,
            "pronoun_end": self.pronoun_end,
            "resolved_entity": self.resolved_entity,
            "source_turn_no": self.source_turn_no,
        }


@dataclass(frozen=True)
class DialogTurnRecord:
    turn_no: int
    raw_query: str
    rewritten_query: str
    entities: tuple[EntitySpan, ...] = field(default_factory=tuple)
    equipment_tags: tuple[str, ...] = field(default_factory=tuple)
    cited_clause_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_no": self.turn_no,
            "raw_query": self.raw_query,
            "rewritten_query": self.rewritten_query,
            "entities": [item.to_dict() for item in self.entities],
            "equipment_tags": list(self.equipment_tags),
            "cited_clause_ids": list(self.cited_clause_ids),
        }


@dataclass(frozen=True)
class ResolvedQuery:
    raw_query: str
    normalized_query: str
    rewritten_query: str
    tokens: tuple[TokenSpan, ...]
    rewritten_tokens: tuple[str, ...]
    entities: tuple[EntitySpan, ...]
    equipment_tags: tuple[str, ...]
    coreferences: tuple[CoreferenceResolution, ...]
    inferred_categories: tuple[str, ...]
    domain_term_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "rewritten_query": self.rewritten_query,
            "tokens": [item.to_dict() for item in self.tokens],
            "rewritten_tokens": list(self.rewritten_tokens),
            "entities": [item.to_dict() for item in self.entities],
            "equipment_tags": list(self.equipment_tags),
            "coreferences": [item.to_dict() for item in self.coreferences],
            "inferred_categories": list(self.inferred_categories),
            "domain_term_ratio": round(self.domain_term_ratio, 4),
        }
