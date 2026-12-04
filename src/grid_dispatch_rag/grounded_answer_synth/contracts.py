from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SynthesisPolicy:
    calibration_temperature: float = 1.85
    calibration_bias: float = -0.35
    ood_energy_threshold: float = 0.58
    ood_min_domain_overlap: float = 0.14
    min_calibrated_confidence: float = 0.42

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration_temperature": self.calibration_temperature,
            "calibration_bias": self.calibration_bias,
            "ood_energy_threshold": self.ood_energy_threshold,
            "ood_min_domain_overlap": self.ood_min_domain_overlap,
            "min_calibrated_confidence": self.min_calibrated_confidence,
        }


@dataclass(frozen=True)
class CalibrationReport:
    temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 4),
            "ece_before": round(self.ece_before, 6),
            "ece_after": round(self.ece_after, 6),
            "nll_before": round(self.nll_before, 6),
            "nll_after": round(self.nll_after, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class SentenceAnchor:
    sentence: str
    clause_id: str
    procedure_code: str
    version_label: str
    clause_no: str
    quote_start: int
    quote_end: int
    quoted_excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sentence": self.sentence,
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "clause_no": self.clause_no,
            "quote_start": self.quote_start,
            "quote_end": self.quote_end,
            "quoted_excerpt": self.quoted_excerpt,
        }


@dataclass(frozen=True)
class GroundedAnswer:
    answer_status: str
    answer_text: str
    anchors: tuple[SentenceAnchor, ...]
    raw_logit: float
    uncalibrated_confidence: float
    calibrated_confidence: float
    ood_energy: float
    ood_rejected: bool
    abstention_reason: str | None = None
    stale_warning: str | None = None
    cited_clause_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer_status": self.answer_status,
            "answer_text": self.answer_text,
            "anchors": [item.to_dict() for item in self.anchors],
            "raw_logit": round(self.raw_logit, 6),
            "uncalibrated_confidence": round(self.uncalibrated_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "ood_energy": round(self.ood_energy, 6),
            "ood_rejected": self.ood_rejected,
            "abstention_reason": self.abstention_reason,
            "stale_warning": self.stale_warning,
            "cited_clause_ids": list(self.cited_clause_ids),
        }
