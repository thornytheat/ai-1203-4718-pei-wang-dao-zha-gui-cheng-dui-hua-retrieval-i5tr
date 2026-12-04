from __future__ import annotations

import math
from typing import Sequence

from grid_dispatch_rag.grounded_answer_synth.contracts import (
    CalibrationReport,
    GroundedAnswer,
    SentenceAnchor,
    SynthesisPolicy,
)
from grid_dispatch_rag.scoped_clause_recall import RecallHit, RecallOutcome
from grid_dispatch_rag.stale_citation_reaper import ReapAndRefreshResult
from grid_dispatch_rag.turn_context_resolver import ResolvedQuery


def _sigmoid(value: float) -> float:
    clamped = max(-30.0, min(30.0, value))
    return 1.0 / (1.0 + math.exp(-clamped))


def _binary_nll(probs: Sequence[float], labels: Sequence[int]) -> float:
    if not probs:
        return 0.0
    eps = 1e-7
    total = 0.0
    for prob, label in zip(probs, labels):
        p = min(1.0 - eps, max(eps, prob))
        total += -(label * math.log(p) + (1 - label) * math.log(1.0 - p))
    return total / len(probs)


def compute_ece(probs: Sequence[float], labels: Sequence[int], num_bins: int = 10) -> float:
    """计算二分类期望校准误差（Expected Calibration Error）。"""
    if not probs or len(probs) != len(labels):
        return 0.0
    total = len(probs)
    ece = 0.0
    for bin_idx in range(num_bins):
        lower = bin_idx / num_bins
        upper = (bin_idx + 1) / num_bins
        members = [
            (prob, label)
            for prob, label in zip(probs, labels)
            if (lower <= prob < upper) or (bin_idx == num_bins - 1 and prob == 1.0)
        ]
        if not members:
            continue
        avg_conf = sum(item[0] for item in members) / len(members)
        avg_acc = sum(item[1] for item in members) / len(members)
        ece += (len(members) / total) * abs(avg_conf - avg_acc)
    return ece


class TemperatureCalibrator:
    """温度缩放置信度校准器：通过最小化验证集 NLL 拟合温度并降低 ECE（TRAP-44）。"""

    def __init__(self, temperature: float = 1.85, bias: float = -0.35) -> None:
        self._temperature = max(0.05, float(temperature))
        self._bias = float(bias)

    @property
    def temperature(self) -> float:
        return self._temperature

    def calibrate_logit(self, raw_logit: float, *, apply_bias: bool = True) -> float:
        shifted = raw_logit + (self._bias if apply_bias else 0.0)
        return _sigmoid(shifted / self._temperature)

    def fit(self, logits: Sequence[float], labels: Sequence[int]) -> CalibrationReport:
        if not logits or len(logits) != len(labels):
            raise ValueError("logits 与 labels 必须非空且长度一致")

        uncal_probs = [_sigmoid(val) for val in logits]
        ece_before = compute_ece(uncal_probs, labels)
        nll_before = _binary_nll(uncal_probs, labels)

        best_temp = 1.0
        best_nll = nll_before
        # 粗粒度 + 细粒度双阶段温度寻优（纯标准库，确定性收敛）
        for step in range(5, 121):
            candidate_t = step * 0.1
            cand_probs = [_sigmoid(val / candidate_t) for val in logits]
            cand_nll = _binary_nll(cand_probs, labels)
            if cand_nll < best_nll:
                best_nll = cand_nll
                best_temp = candidate_t

        low = max(0.1, best_temp - 0.2)
        high = best_temp + 0.2
        for step in range(41):
            candidate_t = low + (high - low) * (step / 40.0)
            cand_probs = [_sigmoid(val / candidate_t) for val in logits]
            cand_nll = _binary_nll(cand_probs, labels)
            if cand_nll < best_nll:
                best_nll = cand_nll
                best_temp = candidate_t

        self._temperature = best_temp
        cal_probs = [_sigmoid(val / self._temperature) for val in logits]
        ece_after = compute_ece(cal_probs, labels)
        return CalibrationReport(
            temperature=self._temperature,
            ece_before=ece_before,
            ece_after=ece_after,
            nll_before=nll_before,
            nll_after=best_nll,
            sample_count=len(logits),
        )


def render_anchor_lines(
    anchors: Sequence[SentenceAnchor],
    stale_warning: str | None = None,
) -> list[str]:
    """按统一格式把证据锚点渲染为答复行（纠错闸门过滤锚点后可复用）。"""
    lines: list[str] = []
    if stale_warning:
        lines.append(f"[版本更新提醒] {stale_warning}")
    for idx, anchor in enumerate(anchors, start=1):
        lines.append(
            f"{idx}. {anchor.sentence} "
            f"[依据 {anchor.procedure_code} {anchor.version_label} 第{anchor.clause_no}条"
            f"({anchor.quote_start}:{anchor.quote_end})]"
        )
    return lines


class GroundedAnswerSynthesizer:
    """带逐句证据锚点合成、温度缩放置信度校准与 OOD 拒识门控器（TRAP-44）。"""

    def __init__(self, policy: SynthesisPolicy | None = None) -> None:
        self._policy = policy or SynthesisPolicy()
        self._calibrator = TemperatureCalibrator(
            temperature=self._policy.calibration_temperature,
            bias=self._policy.calibration_bias,
        )

    @property
    def calibrator(self) -> TemperatureCalibrator:
        return self._calibrator

    def synthesize(
        self,
        resolved_query: ResolvedQuery,
        recall_outcome: RecallOutcome,
        reap_result: ReapAndRefreshResult | None = None,
        *,
        max_anchors: int = 3,
    ) -> GroundedAnswer:
        stale_warning = self._format_stale_warning(reap_result)

        if recall_outcome.status_code == "NO_AUTHORIZED_CORPUS":
            return GroundedAnswer(
                answer_status="ABSTAIN_UNAUTHORIZED",
                answer_text=(
                    f"当前操作员 {recall_outcome.operator_id} 在变电站 {recall_outcome.substation_id} "
                    "无权检索匹配该查询的现行倒闸规程条款，系统已前置拦截并返回拒答。"
                ),
                anchors=(),
                raw_logit=-4.0,
                uncalibrated_confidence=_sigmoid(-4.0),
                calibrated_confidence=self._calibrator.calibrate_logit(-4.0),
                ood_energy=1.0,
                ood_rejected=False,
                abstention_reason="NO_AUTHORIZED_CORPUS",
                stale_warning=stale_warning,
                cited_clause_ids=(),
            )

        domain_ratio = resolved_query.domain_term_ratio
        if recall_outcome.status_code == "EMPTY_HIT" or not recall_outcome.hits:
            ood_flag = domain_ratio < self._policy.ood_min_domain_overlap
            status = "REJECT_OOD" if ood_flag else "ABSTAIN_NO_EVIDENCE"
            reason = "OOD_OUT_OF_DOMAIN_QUERY" if ood_flag else "EMPTY_CLAUSE_HIT"
            text = (
                "该问题不属于配网倒闸操作规程范围（分布外输入），系统已拒绝生成操作指引。"
                if ood_flag
                else "现行已授权规程库中未命中相关条款，按安全规范拒绝无依据作答。"
            )
            return GroundedAnswer(
                answer_status=status,
                answer_text=text,
                anchors=(),
                raw_logit=-3.2,
                uncalibrated_confidence=_sigmoid(-3.2),
                calibrated_confidence=self._calibrator.calibrate_logit(-3.2),
                ood_energy=1.0 - min(0.4, domain_ratio),
                ood_rejected=ood_flag,
                abstention_reason=reason,
                stale_warning=stale_warning,
                cited_clause_ids=(),
            )

        selected_hits = recall_outcome.hits[: max(1, max_anchors)]
        top_hit = selected_hits[0]
        raw_logit = self._compute_evidence_logit(top_hit, resolved_query)
        uncal_conf = _sigmoid(raw_logit)
        cal_conf = self._calibrator.calibrate_logit(raw_logit)
        ood_energy = self._compute_ood_energy(top_hit, resolved_query)

        if (
            ood_energy >= self._policy.ood_energy_threshold
            and domain_ratio < self._policy.ood_min_domain_overlap
        ):
            return GroundedAnswer(
                answer_status="REJECT_OOD",
                answer_text=(
                    "输入问题与配网倒闸规程语义距离过大（触发 OOD 拒识门限），"
                    "拒绝基于低相关片段拼凑操作步骤。"
                ),
                anchors=(),
                raw_logit=raw_logit,
                uncalibrated_confidence=uncal_conf,
                calibrated_confidence=cal_conf,
                ood_energy=ood_energy,
                ood_rejected=True,
                abstention_reason="OOD_ENERGY_EXCEEDED",
                stale_warning=stale_warning,
                cited_clause_ids=(),
            )

        if cal_conf < self._policy.min_calibrated_confidence:
            return GroundedAnswer(
                answer_status="ABSTAIN_LOW_CONFIDENCE",
                answer_text=(
                    f"经温度缩放校准后的依据置信度仅为 {cal_conf:.2f}（低于门限 "
                    f"{self._policy.min_calibrated_confidence:.2f}），请核实设备编号或联系配调确认。"
                ),
                anchors=(),
                raw_logit=raw_logit,
                uncalibrated_confidence=uncal_conf,
                calibrated_confidence=cal_conf,
                ood_energy=ood_energy,
                ood_rejected=False,
                abstention_reason="CALIBRATED_CONFIDENCE_BELOW_THRESHOLD",
                stale_warning=stale_warning,
                cited_clause_ids=(),
            )

        anchors = tuple(self._build_anchor(hit) for hit in selected_hits)
        lines = render_anchor_lines(anchors, stale_warning)

        return GroundedAnswer(
            answer_status="ANSWERED",
            answer_text="\n".join(lines),
            anchors=anchors,
            raw_logit=raw_logit,
            uncalibrated_confidence=uncal_conf,
            calibrated_confidence=cal_conf,
            ood_energy=ood_energy,
            ood_rejected=False,
            abstention_reason=None,
            stale_warning=stale_warning,
            cited_clause_ids=tuple(anchor.clause_id for anchor in anchors),
        )

    @staticmethod
    def _compute_evidence_logit(top_hit: RecallHit, resolved_query: ResolvedQuery) -> float:
        term_coverage = len(top_hit.matched_terms) / max(len(set(resolved_query.rewritten_tokens)), 1)
        signal = (
            2.4 * min(1.0, top_hit.final_score)
            + 2.0 * min(1.0, top_hit.semantic_raw)
            + 1.6 * min(1.0, term_coverage)
            + 1.2 * min(1.0, resolved_query.domain_term_ratio)
            - 1.35
        )
        return signal

    @staticmethod
    def _compute_ood_energy(top_hit: RecallHit, resolved_query: ResolvedQuery) -> float:
        support = (
            0.45 * min(1.0, top_hit.semantic_raw)
            + 0.35 * min(1.0, resolved_query.domain_term_ratio)
            + 0.20 * min(1.0, top_hit.structural_raw)
        )
        return max(0.0, min(1.0, 1.0 - support))

    @staticmethod
    def _build_anchor(hit: RecallHit) -> SentenceAnchor:
        source = hit.text
        quote_start = 0
        quote_end = len(source)
        if hit.matched_terms:
            lower_source = source.lower()
            positions = [lower_source.find(term) for term in hit.matched_terms if lower_source.find(term) >= 0]
            if positions:
                first_pos = min(positions)
                quote_start = max(0, first_pos - 12)
                quote_end = min(len(source), max(first_pos + 68, quote_start + 48))
        excerpt = source[quote_start:quote_end]
        sentence = source.strip()
        return SentenceAnchor(
            sentence=sentence,
            clause_id=hit.clause_id,
            procedure_code=hit.procedure_code,
            version_label=hit.version_label,
            clause_no=hit.clause_no,
            quote_start=quote_start,
            quote_end=quote_end,
            quoted_excerpt=excerpt,
        )

    @staticmethod
    def _format_stale_warning(reap_result: ReapAndRefreshResult | None) -> str | None:
        if reap_result is None or not reap_result.stale_notices:
            return None
        items = [
            f"{notice.procedure_code}@{notice.old_version_label}({notice.invalidation_code})"
            for notice in reap_result.stale_notices
        ]
        return "检测到历史引用失效并已自动重检现行授权条款: " + "、".join(items)
