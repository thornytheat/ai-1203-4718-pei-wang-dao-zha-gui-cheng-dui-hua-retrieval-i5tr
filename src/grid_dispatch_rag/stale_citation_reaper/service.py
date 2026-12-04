from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Mapping, Sequence

from grid_dispatch_rag.procedure_ver_index import ProcedureVersionIndex
from grid_dispatch_rag.procedure_ver_index.contracts import parse_iso_utc
from grid_dispatch_rag.scoped_clause_recall import (
    RecallOutcome,
    RecallPolicy,
    ScopedClauseRecallService,
)
from grid_dispatch_rag.stale_citation_reaper.contracts import (
    CacheFingerprint,
    CyclicStageDependencyError,
    HistoricalCitation,
    ReapAndRefreshResult,
    StaleCitationNotice,
)
from grid_dispatch_rag.substation_acl_store import SubstationAclStore
from grid_dispatch_rag.turn_context_resolver import ResolvedQuery

DEFAULT_STAGE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "acl_snapshot": (),
    "procedure_index": (),
    "turn_rewrite": (),
    "scoped_recall": ("acl_snapshot", "procedure_index", "turn_rewrite"),
    "citation_reaper": ("acl_snapshot", "procedure_index", "scoped_recall"),
    "answer_synth": ("turn_rewrite", "scoped_recall", "citation_reaper"),
}


class StageGraph:
    """检索与特征缓存阶段计算图，强制执行 DAG 环检测（TRAP-54）。"""

    def __init__(self, dependencies: Mapping[str, Sequence[str]] | None = None) -> None:
        raw = dependencies if dependencies is not None else DEFAULT_STAGE_DEPENDENCIES
        self._deps: dict[str, tuple[str, ...]] = {
            str(stage): tuple(str(dep) for dep in deps)
            for stage, deps in raw.items()
        }
        for deps in list(self._deps.values()):
            for dep in deps:
                self._deps.setdefault(dep, ())

    def topological_order(self) -> tuple[str, ...]:
        """通过三色 DFS 验证无环并返回确定性拓扑执行顺序；若含环立即抛出异常。"""
        color: dict[str, int] = {node: 0 for node in self._deps}
        order: list[str] = []
        path: list[str] = []

        def visit(node: str) -> None:
            color[node] = 1
            path.append(node)
            for dep in sorted(self._deps.get(node, ())):
                state = color.get(dep, 0)
                if state == 1:
                    cycle_start = path.index(dep)
                    raise CyclicStageDependencyError(tuple(path[cycle_start:] + [dep]))
                if state == 0:
                    visit(dep)
            path.pop()
            color[node] = 2
            order.append(node)

        for stage in sorted(self._deps):
            if color[stage] == 0:
                visit(stage)
        return tuple(order)


class StaleCitationReaper:
    """历史引用版本/权限失效核验、复合缓存失效与自动重检协调器（TRAP-54）。"""

    def __init__(
        self,
        acl_store: SubstationAclStore,
        proc_index: ProcedureVersionIndex,
        recall_service: ScopedClauseRecallService,
        *,
        code_version: str = "1.0.0",
        stage_graph: StageGraph | None = None,
    ) -> None:
        self._acl_store = acl_store
        self._proc_index = proc_index
        self._recall_service = recall_service
        self._code_version = code_version
        self._stage_graph = stage_graph or StageGraph()
        self._stage_order = self._stage_graph.topological_order()
        self._recall_cache: dict[str, RecallOutcome] = {}
        self._last_scope_key_map: dict[str, str] = {}

    def current_fingerprint(self, config_hash: str) -> CacheFingerprint:
        acl_digest = self._acl_store.compute_matrix_digest()
        corpus_digest = self._proc_index.compute_corpus_digest()
        upstream_raw = json.dumps(
            {"acl_digest": acl_digest, "corpus_digest": corpus_digest},
            sort_keys=True,
        ).encode("utf-8")
        upstream_digest = hashlib.sha256(upstream_raw).hexdigest()[:16]
        return CacheFingerprint(
            code_version=self._code_version,
            config_hash=config_hash,
            upstream_digest=upstream_digest,
            acl_generation=self._acl_store.get_generation(),
            index_generation=self._proc_index.get_generation(),
        )

    def inspect_historical_citations(
        self,
        historical_citations: Sequence[HistoricalCitation],
        *,
        operator_id: str,
        current_config_hash: str,
        as_of: str | None = None,
    ) -> tuple[list[StaleCitationNotice], list[str]]:
        """核查会话历史引用是否因规程作废/升版、时间窗失效、授权撤销或配置漂移而失效。"""
        target_dt = parse_iso_utc(as_of) if as_of else datetime.now(timezone.utc)
        stale: list[StaleCitationNotice] = []
        retained: list[str] = []

        for citation in historical_citations:
            status_row = self._proc_index.get_clause_status(citation.clause_id)
            if status_row is None:
                stale.append(
                    StaleCitationNotice(
                        clause_id=citation.clause_id,
                        procedure_code=citation.procedure_code,
                        old_version_label=citation.version_label,
                        invalidation_code="CLAUSE_MISSING",
                        detail="历史引用的规程条款已从版本库移除",
                        cited_turn_no=citation.cited_turn_no,
                    )
                )
                continue

            proc_status = str(status_row["status"])
            if proc_status != "ACTIVE":
                stale.append(
                    StaleCitationNotice(
                        clause_id=citation.clause_id,
                        procedure_code=citation.procedure_code,
                        old_version_label=citation.version_label,
                        invalidation_code=f"PROCEDURE_{proc_status}",
                        detail=(
                            f"规程 {citation.procedure_code}@{citation.version_label} "
                            f"状态已变更为 {proc_status}，旧引用强制失效"
                        ),
                        cited_turn_no=citation.cited_turn_no,
                    )
                )
                continue

            eff_from = parse_iso_utc(str(status_row["effective_from"]))
            eff_to = parse_iso_utc(status_row["effective_to"])
            if target_dt is not None and (
                (eff_from is not None and target_dt < eff_from)
                or (eff_to is not None and target_dt >= eff_to)
            ):
                stale.append(
                    StaleCitationNotice(
                        clause_id=citation.clause_id,
                        procedure_code=citation.procedure_code,
                        old_version_label=citation.version_label,
                        invalidation_code="EFFECTIVE_WINDOW_EXPIRED",
                        detail=f"条款在当前时刻 {as_of} 已超出有效时间窗",
                        cited_turn_no=citation.cited_turn_no,
                    )
                )
                continue

            acl_decision = self._acl_store.evaluate_access(
                operator_id=operator_id,
                substation_id=str(status_row["substation_id"]),
                category=str(status_row["category"]),
                requested_clearance=str(status_row["clearance"]),
            )
            if not acl_decision.allowed:
                stale.append(
                    StaleCitationNotice(
                        clause_id=citation.clause_id,
                        procedure_code=citation.procedure_code,
                        old_version_label=citation.version_label,
                        invalidation_code="ACL_REVOKED",
                        detail=f"操作员权限已变更，无法继续引用: {acl_decision.reason}",
                        cited_turn_no=citation.cited_turn_no,
                    )
                )
                continue

            if citation.config_hash != current_config_hash:
                stale.append(
                    StaleCitationNotice(
                        clause_id=citation.clause_id,
                        procedure_code=citation.procedure_code,
                        old_version_label=citation.version_label,
                        invalidation_code="CONFIG_DRIFT",
                        detail="检索与校准配置哈希已变更，触发历史引证重检",
                        cited_turn_no=citation.cited_turn_no,
                    )
                )
                continue

            retained.append(citation.clause_id)

        return stale, retained

    def verify_and_recall(
        self,
        *,
        session_id: str,
        resolved_query: ResolvedQuery,
        operator_id: str,
        substation_id: str,
        config_hash: str,
        historical_citations: Sequence[HistoricalCitation] = (),
        as_of: str | None = None,
        policy_override: RecallPolicy | None = None,
    ) -> tuple[RecallOutcome, ReapAndRefreshResult]:
        """校验缓存与历史引用有效性；遇配置/权限/规程变更自动作废旧缓存并重检。"""
        stage_order = self._stage_graph.topological_order()
        fingerprint = self.current_fingerprint(config_hash)
        stale_notices, retained_ids = self.inspect_historical_citations(
            historical_citations,
            operator_id=operator_id,
            current_config_hash=config_hash,
            as_of=as_of,
        )

        scope_key = json.dumps(
            {
                "session_id": session_id,
                "operator_id": operator_id,
                "substation_id": substation_id,
                "rewritten_query": resolved_query.rewritten_query,
                "as_of_bucket": (as_of or "live")[:16],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        cache_key = fingerprint.composite_key(scope_key)
        prior_key = self._last_scope_key_map.get(scope_key)
        invalidation_reasons: list[str] = []

        if stale_notices:
            invalidation_reasons.extend(
                sorted({notice.invalidation_code for notice in stale_notices})
            )
        if prior_key is not None and prior_key != cache_key:
            invalidation_reasons.append("CACHE_FINGERPRINT_CHANGED")
            self._recall_cache.pop(prior_key, None)

        if cache_key in self._recall_cache and not stale_notices:
            cached_outcome = self._recall_cache[cache_key]
            report = ReapAndRefreshResult(
                cache_status="HIT",
                cache_key=cache_key,
                retriggered_recall=False,
                stage_order=stage_order,
                fingerprint=fingerprint,
                stale_notices=(),
                retained_clause_ids=tuple(retained_ids),
                refreshed_clause_ids=tuple(hit.clause_id for hit in cached_outcome.hits),
                invalidation_reasons=(),
            )
            return cached_outcome, report

        fresh_outcome = self._recall_service.recall(
            resolved_query,
            operator_id=operator_id,
            substation_id=substation_id,
            as_of=as_of,
            policy_override=policy_override,
        )
        self._recall_cache[cache_key] = fresh_outcome
        self._last_scope_key_map[scope_key] = cache_key
        cache_status = "INVALIDATED_RECOMPUTED" if invalidation_reasons else "MISS_COMPUTED"
        report = ReapAndRefreshResult(
            cache_status=cache_status,
            cache_key=cache_key,
            retriggered_recall=bool(stale_notices or prior_key is not None),
            stage_order=stage_order,
            fingerprint=fingerprint,
            stale_notices=tuple(stale_notices),
            retained_clause_ids=tuple(retained_ids),
            refreshed_clause_ids=tuple(hit.clause_id for hit in fresh_outcome.hits),
            invalidation_reasons=tuple(dict.fromkeys(invalidation_reasons)),
        )
        return fresh_outcome, report

    def cache_size(self) -> int:
        return len(self._recall_cache)
