from __future__ import annotations

import math
from collections import Counter
from typing import Mapping, Sequence

from grid_dispatch_rag.procedure_ver_index import ClauseDocument, ProcedureVersionIndex
from grid_dispatch_rag.scoped_clause_recall.contracts import (
    EvaluationSummary,
    RecallHit,
    RecallOutcome,
    RecallPolicy,
)
from grid_dispatch_rag.substation_acl_store import SubstationAclStore
from grid_dispatch_rag.turn_context_resolver import OffsetPreservingTokenizer, ResolvedQuery

GENERIC_QUERY_STOPWORDS: frozenset[str] = frozenset(
    {"规程", "条款", "操作", "什么", "怎么", "如何", "是否", "处理", "要求", "步骤", "问题"}
)


def _char_bigrams(text: str) -> Counter[str]:
    compact = "".join(ch for ch in text if not ch.isspace())
    if len(compact) < 2:
        return Counter([compact]) if compact else Counter()
    return Counter(compact[idx : idx + 2] for idx in range(len(compact) - 1))


def _cosine_similarity(vec_a: Counter[str], vec_b: Counter[str]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    dot = sum(val * vec_b.get(key, 0) for key, val in vec_a.items())
    if dot <= 0:
        return 0.0
    norm_a = math.sqrt(sum(val * val for val in vec_a.values()))
    norm_b = math.sqrt(sum(val * val for val in vec_b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _rank_and_percentile(raw_scores: Mapping[str, float]) -> dict[str, tuple[int, float]]:
    """按严格降序分配秩次与分位数，对任意正尺度常数放大完全不变（TRAP-50）。"""
    if not raw_scores:
        return {}
    ordered = sorted(raw_scores.items(), key=lambda item: (-item[1], item[0]))
    total = len(ordered)
    result: dict[str, tuple[int, float]] = {}
    for idx, (doc_id, score) in enumerate(ordered, start=1):
        if score <= 0.0:
            result[doc_id] = (total + 1, 0.0)
        else:
            percentile = (total - idx + 1) / total
            result[doc_id] = (idx, percentile)
    return result


def _ips_boost_factor(exposure_rank: int, clip_min: float, enabled: bool) -> float:
    if not enabled:
        return 1.0
    rank_safe = max(1, int(exposure_rank))
    propensity = max(clip_min, 1.0 / math.log2(rank_safe + 1.0))
    return 1.0 + 0.16 * (1.0 / propensity - 1.0)


class ScopedClauseRecallService:
    """前置 ACL 权限过滤 + 三路异构分位数/RRF 校准 + IPS 纠偏召回引擎。"""

    def __init__(
        self,
        acl_store: SubstationAclStore,
        proc_index: ProcedureVersionIndex,
        policy: RecallPolicy | None = None,
    ) -> None:
        self._acl_store = acl_store
        self._proc_index = proc_index
        self._policy = policy or RecallPolicy()
        self._tokenizer = OffsetPreservingTokenizer()

    def recall(
        self,
        resolved_query: ResolvedQuery,
        *,
        operator_id: str,
        substation_id: str,
        as_of: str | None = None,
        policy_override: RecallPolicy | None = None,
        channel_scales: Mapping[str, float] | None = None,
    ) -> RecallOutcome:
        policy = policy_override or self._policy
        acl_gen = self._acl_store.get_generation()
        idx_gen = self._proc_index.get_generation()

        active_clauses = self._proc_index.query_active_clauses(
            substation_id=substation_id,
            as_of=as_of,
        )
        authorized: list[ClauseDocument] = []
        blocked_reasons: list[str] = []
        for clause in active_clauses:
            decision = self._acl_store.evaluate_access(
                operator_id=operator_id,
                substation_id=clause.substation_id,
                category=clause.category,
                requested_clearance=clause.clearance,
            )
            if decision.allowed:
                authorized.append(clause)
            else:
                blocked_reasons.append(f"{clause.clause_id}:{decision.reason}")

        if not authorized:
            return RecallOutcome(
                status_code="NO_AUTHORIZED_CORPUS",
                operator_id=operator_id,
                substation_id=substation_id,
                acl_generation=acl_gen,
                index_generation=idx_gen,
                total_active_clauses=len(active_clauses),
                authorized_clause_count=0,
                blocked_by_acl_count=len(blocked_reasons),
                hits=(),
                blocked_reasons=tuple(blocked_reasons[:6]),
            )

        query_tokens = list(resolved_query.rewritten_tokens)
        if not query_tokens:
            return RecallOutcome(
                status_code="EMPTY_HIT",
                operator_id=operator_id,
                substation_id=substation_id,
                acl_generation=acl_gen,
                index_generation=idx_gen,
                total_active_clauses=len(active_clauses),
                authorized_clause_count=len(authorized),
                blocked_by_acl_count=len(blocked_reasons),
                hits=(),
                blocked_reasons=tuple(blocked_reasons[:6]),
            )

        scales = channel_scales or {}
        bm25_scale = max(1e-9, float(scales.get("bm25", 1.0)))
        semantic_scale = max(1e-9, float(scales.get("semantic", 1.0)))
        structural_scale = max(1e-9, float(scales.get("structural", 1.0)))

        doc_tokens_map: dict[str, list[str]] = {}
        doc_freq: Counter[str] = Counter()
        total_len = 0
        for clause in authorized:
            _, _, c_spans = self._tokenizer.tokenize(clause.text)
            c_tokens = [span.token for span in c_spans]
            doc_tokens_map[clause.clause_id] = c_tokens
            total_len += len(c_tokens)
            for unique_tok in set(c_tokens):
                doc_freq[unique_tok] += 1
        avg_doc_len = max(1.0, total_len / len(authorized))

        query_bigrams = _char_bigrams(resolved_query.rewritten_query)
        query_term_vec = Counter(query_tokens)
        query_tags = set(resolved_query.equipment_tags)
        inferred_cats = set(resolved_query.inferred_categories)

        bm25_raw: dict[str, float] = {}
        semantic_raw: dict[str, float] = {}
        structural_raw: dict[str, float] = {}
        matched_terms_map: dict[str, tuple[str, ...]] = {}

        for clause in authorized:
            c_tokens = doc_tokens_map[clause.clause_id]
            tf = Counter(c_tokens)
            doc_len = max(1, len(c_tokens))
            bm25_val = 0.0
            matched_terms: list[str] = []
            for q_tok in set(query_tokens):
                if q_tok in GENERIC_QUERY_STOPWORDS:
                    continue
                freq = tf.get(q_tok, 0)
                if freq <= 0:
                    continue
                matched_terms.append(q_tok)
                df = doc_freq.get(q_tok, 0)
                idf = math.log(1.0 + (len(authorized) - df + 0.5) / (df + 0.5))
                denom = freq + policy.bm25_k1 * (1.0 - policy.bm25_b + policy.bm25_b * (doc_len / avg_doc_len))
                bm25_val += idf * (freq * (policy.bm25_k1 + 1.0)) / max(denom, 1e-9)

            clause_bigrams = _char_bigrams(clause.text.lower())
            sem_val = 0.65 * _cosine_similarity(query_bigrams, clause_bigrams) + 0.35 * _cosine_similarity(
                query_term_vec, tf
            )

            tag_overlap = len(query_tags & set(clause.equipment_tags))
            tag_score = tag_overlap / max(len(query_tags), 1) if query_tags else 0.0
            cat_bonus = 0.5 if clause.category in inferred_cats else 0.0
            struct_val = tag_score + cat_bonus

            bm25_raw[clause.clause_id] = bm25_val * bm25_scale
            semantic_raw[clause.clause_id] = sem_val * semantic_scale
            structural_raw[clause.clause_id] = struct_val * structural_scale
            matched_terms_map[clause.clause_id] = tuple(sorted(matched_terms))

        fused = self.fuse_channel_scores(
            clauses=authorized,
            bm25_scores=bm25_raw,
            semantic_scores=semantic_raw,
            structural_scores=structural_raw,
            matched_terms_map=matched_terms_map,
            policy=policy,
        )
        filtered_hits = [
            hit
            for hit in fused
            if (hit.bm25_raw > 0.0 or hit.structural_raw > 0.0 or hit.semantic_raw >= 0.22)
            and hit.final_score >= policy.min_recall_score
        ][: policy.top_k]

        if not filtered_hits:
            return RecallOutcome(
                status_code="EMPTY_HIT",
                operator_id=operator_id,
                substation_id=substation_id,
                acl_generation=acl_gen,
                index_generation=idx_gen,
                total_active_clauses=len(active_clauses),
                authorized_clause_count=len(authorized),
                blocked_by_acl_count=len(blocked_reasons),
                hits=(),
                blocked_reasons=tuple(blocked_reasons[:6]),
            )

        return RecallOutcome(
            status_code="OK",
            operator_id=operator_id,
            substation_id=substation_id,
            acl_generation=acl_gen,
            index_generation=idx_gen,
            total_active_clauses=len(active_clauses),
            authorized_clause_count=len(authorized),
            blocked_by_acl_count=len(blocked_reasons),
            hits=tuple(filtered_hits),
            blocked_reasons=tuple(blocked_reasons[:6]),
        )

    def fuse_channel_scores(
        self,
        *,
        clauses: Sequence[ClauseDocument],
        bm25_scores: Mapping[str, float],
        semantic_scores: Mapping[str, float],
        structural_scores: Mapping[str, float],
        matched_terms_map: Mapping[str, tuple[str, ...]],
        policy: RecallPolicy,
    ) -> list[RecallHit]:
        """分位数归一化 + RRF 秩融合 + IPS 逆倾向纠偏，完全免疫异构量纲尺度放大（TRAP-50）。"""
        bm25_ranks = _rank_and_percentile(bm25_scores)
        sem_ranks = _rank_and_percentile(semantic_scores)
        struct_ranks = _rank_and_percentile(structural_scores)

        weight_sum = max(1e-9, policy.weight_bm25 + policy.weight_semantic + policy.weight_structural)
        w_bm25 = policy.weight_bm25 / weight_sum
        w_sem = policy.weight_semantic / weight_sum
        w_struct = policy.weight_structural / weight_sum

        hits: list[RecallHit] = []
        for clause in clauses:
            cid = clause.clause_id
            r_bm25, p_bm25 = bm25_ranks.get(cid, (len(clauses) + 1, 0.0))
            r_sem, p_sem = sem_ranks.get(cid, (len(clauses) + 1, 0.0))
            r_struct, p_struct = struct_ranks.get(cid, (len(clauses) + 1, 0.0))

            rrf_part = (
                (w_bm25 / (policy.rrf_k + r_bm25) if p_bm25 > 0.0 else 0.0)
                + (w_sem / (policy.rrf_k + r_sem) if p_sem > 0.0 else 0.0)
                + (w_struct / (policy.rrf_k + r_struct) if p_struct > 0.0 else 0.0)
            )
            percentile_part = w_bm25 * p_bm25 + w_sem * p_sem + w_struct * p_struct
            fused_score = 0.70 * (rrf_part * (policy.rrf_k + 1.0)) + 0.30 * percentile_part
            ips_factor = _ips_boost_factor(clause.exposure_rank, policy.ips_clip_min, policy.ips_enabled)
            final_score = fused_score * ips_factor

            hits.append(
                RecallHit(
                    clause_id=clause.clause_id,
                    procedure_code=clause.procedure_code,
                    version_label=clause.version_label,
                    clause_no=clause.clause_no,
                    substation_id=clause.substation_id,
                    category=clause.category,
                    clearance=clause.clearance,
                    text=clause.text,
                    equipment_tags=clause.equipment_tags,
                    exposure_rank=clause.exposure_rank,
                    bm25_raw=bm25_scores.get(cid, 0.0),
                    semantic_raw=semantic_scores.get(cid, 0.0),
                    structural_raw=structural_scores.get(cid, 0.0),
                    fused_score=fused_score,
                    ips_factor=ips_factor,
                    final_score=final_score,
                    matched_terms=matched_terms_map.get(cid, ()),
                )
            )
        hits.sort(key=lambda item: (-item.final_score, item.clause_id))
        return hits


class RetrievalQualityEvaluator:
    """检索质量评估器：安全处理空正样本/全负样本桶并避免 0/0 崩溃（TRAP-43）。"""

    def evaluate_batch(
        self,
        predictions: Sequence[Sequence[tuple[str, float]]],
        ground_truths: Sequence[set[str]],
        *,
        k: int = 5,
        score_threshold: float = 0.35,
    ) -> EvaluationSummary:
        if len(predictions) != len(ground_truths):
            raise ValueError("predictions 与 ground_truths 长度必须一致")
        if not predictions:
            return EvaluationSummary(
                status_code="EMPTY_EVAL_BATCH",
                query_count=0,
                empty_positive_count=0,
                metrics_valid=False,
                mean_ndcg_at_k=0.0,
                mean_pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
            )

        ndcg_values: list[float] = []
        pr_auc_values: list[float] = []
        f1_values: list[float] = []
        empty_positives = 0
        total_tp = 0
        total_fp = 0
        total_fn = 0

        for ranked_items, relevant in zip(predictions, ground_truths):
            predicted_pos = {doc_id for doc_id, score in ranked_items[:k] if score >= score_threshold}
            tp = len(predicted_pos & relevant)
            fp = len(predicted_pos - relevant)
            fn = len(relevant - predicted_pos)
            total_tp += tp
            total_fp += fp
            total_fn += fn

            if not relevant:
                empty_positives += 1
                continue

            dcg = 0.0
            for idx, (doc_id, _) in enumerate(ranked_items[:k], start=1):
                if doc_id in relevant:
                    dcg += 1.0 / math.log2(idx + 1.0)
            ideal_hits = min(k, len(relevant))
            idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
            ndcg_values.append(dcg / idcg if idcg > 0.0 else 0.0)

            pr_auc_values.append(self._compute_pr_auc(ranked_items, relevant))

            denom_f1 = 2 * tp + fp + fn
            f1_values.append((2.0 * tp / denom_f1) if denom_f1 > 0 else 0.0)

        if empty_positives == len(predictions):
            return EvaluationSummary(
                status_code="ZERO_POSITIVE_EVAL",
                query_count=len(predictions),
                empty_positive_count=empty_positives,
                metrics_valid=False,
                mean_ndcg_at_k=0.0,
                mean_pr_auc=0.0,
                macro_f1=0.0,
                micro_f1=0.0,
            )

        micro_denom = 2 * total_tp + total_fp + total_fn
        micro_f1 = (2.0 * total_tp / micro_denom) if micro_denom > 0 else 0.0
        status = "PARTIAL_EMPTY_POSITIVE" if empty_positives > 0 else "OK"
        return EvaluationSummary(
            status_code=status,
            query_count=len(predictions),
            empty_positive_count=empty_positives,
            metrics_valid=True,
            mean_ndcg_at_k=sum(ndcg_values) / len(ndcg_values),
            mean_pr_auc=sum(pr_auc_values) / len(pr_auc_values),
            macro_f1=sum(f1_values) / len(f1_values),
            micro_f1=micro_f1,
        )

    @staticmethod
    def _compute_pr_auc(
        ranked_items: Sequence[tuple[str, float]],
        relevant: set[str],
    ) -> float:
        if not relevant or not ranked_items:
            return 0.0
        ordered = sorted(ranked_items, key=lambda item: (-item[1], item[0]))
        hits = 0
        precision_sum = 0.0
        for idx, (doc_id, _) in enumerate(ordered, start=1):
            if doc_id in relevant:
                hits += 1
                precision_sum += hits / idx
        return precision_sum / len(relevant)
