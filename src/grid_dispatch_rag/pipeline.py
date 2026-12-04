from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from grid_dispatch_rag.config import RuntimeConfig, load_runtime_config
from grid_dispatch_rag.device_correction import (
    DeviceCorrectionService,
    ReferenceState,
)
from grid_dispatch_rag.grounded_answer_synth import GroundedAnswerSynthesizer
from grid_dispatch_rag.grounded_answer_synth.contracts import GroundedAnswer
from grid_dispatch_rag.procedure_ver_index import (
    EffectiveOverlapError,
    ProcedureVersion,
    ProcedureVersionIndex,
)
from grid_dispatch_rag.scoped_clause_recall import RecallOutcome, ScopedClauseRecallService
from grid_dispatch_rag.stale_citation_reaper import (
    ReapAndRefreshResult,
    StaleCitationReaper,
)
from grid_dispatch_rag.substation_acl_store import (
    AclRule,
    StaleAclVersionError,
    SubstationAclStore,
)
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal
from grid_dispatch_rag.turn_context_resolver import DialogTurnRecord, ResolvedQuery, TurnContextResolver


@dataclass
class PendingTurn:
    """已完成检索合成、等待发出（追加台账）的一轮追问，携带纠错屏障快照。"""

    session_id: str
    operator_id: str
    substation_id: str
    query: str
    as_of: str | None
    config_hash: str
    next_turn_no: int
    observed_generation: int
    reference_state: ReferenceState
    history: list[DialogTurnRecord]
    resolved: ResolvedQuery
    recall_outcome: RecallOutcome
    reap_result: ReapAndRefreshResult
    answer: GroundedAnswer
    barrier_recomputed: bool = False
    gate_removed_anchors: int = 0


class GridDispatchRagPipeline:
    """端到端配网倒闸规程多轮对话检索与权限-版本失效编排器。"""

    def __init__(self, config: RuntimeConfig | None = None) -> None:
        self.config = config or load_runtime_config()
        self.acl_store = SubstationAclStore(self.config.db_path)
        self.proc_index = ProcedureVersionIndex(self.config.db_path)
        self.context_resolver = TurnContextResolver(max_history_turns=self.config.max_history_turns)
        self.recall_service = ScopedClauseRecallService(
            acl_store=self.acl_store,
            proc_index=self.proc_index,
            policy=self.config.recall_policy,
        )
        self.citation_reaper = StaleCitationReaper(
            acl_store=self.acl_store,
            proc_index=self.proc_index,
            recall_service=self.recall_service,
            code_version=self.config.code_version,
        )
        self.answer_synth = GroundedAnswerSynthesizer(policy=self.config.synthesis_policy)
        self.journal = SwitchRagJournal(
            db_path=self.config.db_path,
            acl_store=self.acl_store,
            proc_index=self.proc_index,
        )
        self.device_corrections = DeviceCorrectionService(
            self.config.db_path,
            journal=self.journal,
            proc_index=self.proc_index,
            acl_store=self.acl_store,
            reaper=self.citation_reaper,
        )

    def bootstrap_from_sample_dir(self, sample_dir: str | Path) -> dict[str, int]:
        base = Path(sample_dir)
        acl_payload = json.loads((base / "acl_matrix_normal.json").read_text(encoding="utf-8"))
        proc_payload = json.loads((base / "procedures_normal.json").read_text(encoding="utf-8"))
        acl_rules = [AclRule.from_dict(item) for item in acl_payload.get("rules", [])]
        procedures = [ProcedureVersion.from_dict(item) for item in proc_payload.get("procedures", [])]
        acl_inserted = self.acl_store.seed_rules(acl_rules)
        proc_inserted = self.proc_index.seed_procedures(procedures)
        return {
            "acl_rules_inserted": acl_inserted,
            "procedures_inserted": proc_inserted,
            "acl_generation": self.acl_store.get_generation(),
            "index_generation": self.proc_index.get_generation(),
        }

    def ask_turn(
        self,
        *,
        session_id: str,
        operator_id: str,
        substation_id: str,
        query: str,
        as_of: str | None = None,
        config_hash_override: str | None = None,
    ) -> dict[str, Any]:
        """执行一轮问答；内部等价于 ``begin_turn`` + ``emit_turn``。"""
        pending = self.begin_turn(
            session_id=session_id,
            operator_id=operator_id,
            substation_id=substation_id,
            query=query,
            as_of=as_of,
            config_hash_override=config_hash_override,
        )
        return self.emit_turn(pending)

    def begin_turn(
        self,
        *,
        session_id: str,
        operator_id: str,
        substation_id: str,
        query: str,
        as_of: str | None = None,
        config_hash_override: str | None = None,
    ) -> PendingTurn:
        """完成指代消解/召回/合成并快照当前纠错屏障，但暂不发出（不写台账）。

        并发追问可先调用本方法进入在途状态；若纠错在 ``emit_turn`` 前生效，
        发出阶段会检测到屏障世代前进并按新指代整轮重算。
        """
        active_cfg_hash = config_hash_override or self.config.config_hash
        state = self.device_corrections.reference_state(session_id)
        history = self.device_corrections.project_history_records(
            session_id, operator_id=operator_id, as_of=as_of
        )
        prior_entries = self.journal.list_entries(session_id=session_id)
        next_turn_no = (prior_entries[-1].turn_no + 1) if prior_entries else 1

        resolved0 = self.context_resolver.resolve_turn(query, history=history)
        resolved = self.device_corrections.apply_reference_overrides(resolved0, state)
        historical_citations = self.journal.load_session_citations(session_id)

        recall_outcome, reap_result = self.citation_reaper.verify_and_recall(
            session_id=session_id,
            resolved_query=resolved,
            operator_id=operator_id,
            substation_id=substation_id,
            config_hash=active_cfg_hash,
            historical_citations=historical_citations,
            as_of=as_of,
        )
        answer = self.answer_synth.synthesize(
            resolved_query=resolved,
            recall_outcome=recall_outcome,
            reap_result=reap_result,
        )
        anchor_count_before_gate = len(answer.anchors)
        answer = self.device_corrections.gate_answer_against_reference(answer, state)
        gate_removed = anchor_count_before_gate - len(answer.anchors)

        return PendingTurn(
            session_id=session_id,
            operator_id=operator_id,
            substation_id=substation_id,
            query=query,
            as_of=as_of,
            config_hash=active_cfg_hash,
            next_turn_no=next_turn_no,
            observed_generation=state.generation,
            reference_state=state,
            history=history,
            resolved=resolved,
            recall_outcome=recall_outcome,
            reap_result=reap_result,
            answer=answer,
            gate_removed_anchors=gate_removed,
        )

    def _recompute_pending(self, pending: PendingTurn, state: ReferenceState) -> PendingTurn:
        """纠错屏障在准备后前进：按最新指代状态重新执行整轮检索与合成。"""
        history = self.device_corrections.project_history_records(
            pending.session_id, operator_id=pending.operator_id, as_of=pending.as_of
        )
        resolved0 = self.context_resolver.resolve_turn(pending.query, history=history)
        resolved = self.device_corrections.apply_reference_overrides(resolved0, state)
        historical_citations = self.journal.load_session_citations(pending.session_id)
        recall_outcome, reap_result = self.citation_reaper.verify_and_recall(
            session_id=pending.session_id,
            resolved_query=resolved,
            operator_id=pending.operator_id,
            substation_id=pending.substation_id,
            config_hash=pending.config_hash,
            historical_citations=historical_citations,
            as_of=pending.as_of,
        )
        answer = self.answer_synth.synthesize(
            resolved_query=resolved,
            recall_outcome=recall_outcome,
            reap_result=reap_result,
        )
        anchor_count_before_gate = len(answer.anchors)
        answer = self.device_corrections.gate_answer_against_reference(answer, state)
        gate_removed = anchor_count_before_gate - len(answer.anchors)
        return replace(
            pending,
            observed_generation=state.generation,
            reference_state=state,
            history=history,
            resolved=resolved,
            recall_outcome=recall_outcome,
            reap_result=reap_result,
            answer=answer,
            barrier_recomputed=True,
            gate_removed_anchors=gate_removed,
        )

    def emit_turn(self, pending: PendingTurn) -> dict[str, Any]:
        """发出在途追问：发出前做纠错屏障比对，必要时重算，然后追加台账。"""
        corrections = self.device_corrections
        with corrections.session_lock(pending.session_id):
            current_state = corrections.reference_state(pending.session_id)
            if current_state.generation != pending.observed_generation:
                # 纠错/撤销在准备之后、答复发出之前生效：旧指代结果作废，整轮重算。
                pending = self._recompute_pending(pending, current_state)
                state_for_result = current_state
            else:
                state_for_result = current_state

            # 锁内重新分配轮次号，避免并发发出使用相同 turn_no。
            prior_entries = self.journal.list_entries(session_id=pending.session_id)
            next_turn_no = (prior_entries[-1].turn_no + 1) if prior_entries else 1

            journal_entry = self.journal.append_turn(
                session_id=pending.session_id,
                turn_no=next_turn_no,
                operator_id=pending.operator_id,
                substation_id=pending.substation_id,
                raw_query=pending.query,
                rewritten_query=pending.resolved.rewritten_query,
                equipment_tags=pending.resolved.equipment_tags,
                answer=pending.answer,
                reap_result=pending.reap_result,
                metadata={
                    "as_of": pending.as_of,
                    "recall_status": pending.recall_outcome.status_code,
                    "blocked_by_acl_count": pending.recall_outcome.blocked_by_acl_count,
                    "reference_generation": state_for_result.generation,
                    "correction_barrier_recomputed": pending.barrier_recomputed,
                    "device_gate_removed_anchors": pending.gate_removed_anchors,
                },
            )

        return self._build_ask_result(pending, journal_entry.entry_id, next_turn_no, state_for_result)

    def _build_ask_result(
        self,
        pending: PendingTurn,
        entry_id: str,
        turn_no: int,
        state: ReferenceState,
    ) -> dict[str, Any]:
        return {
            "entry_id": entry_id,
            "session_id": pending.session_id,
            "turn_no": turn_no,
            "resolved_query": pending.resolved.to_dict(),
            "recall": pending.recall_outcome.to_dict(),
            "reap_audit": pending.reap_result.to_dict(),
            "answer": pending.answer.to_dict(),
            "generations": {
                "acl_generation": pending.reap_result.fingerprint.acl_generation,
                "index_generation": pending.reap_result.fingerprint.index_generation,
            },
            "device_reference": {
                "generation": state.generation,
                "barrier_recomputed": pending.barrier_recomputed,
                "gate_removed_anchors": pending.gate_removed_anchors,
                "equipment_tags": list(pending.resolved.equipment_tags),
                "withdrawn_tags": list(state.withdrawn_tags),
                "active_corrections": [item.to_dict() for item in state.active_corrections],
            },
        }

    # ------------------------------------------------------- 设备纠错门面

    def confirm_devices(
        self,
        *,
        session_id: str,
        device_tags: list[str] | tuple[str, ...],
        operator_id: str = "",
        turn_no: int | None = None,
        surface_by_tag: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        confirmations = self.device_corrections.confirm_devices(
            session_id=session_id,
            device_tags=device_tags,
            operator_id=operator_id,
            turn_no=turn_no,
            surface_by_tag=surface_by_tag,
        )
        return {"confirmations": [item.to_dict() for item in confirmations]}

    def apply_device_correction(self, payload: dict[str, Any]) -> dict[str, Any]:
        report = self.device_corrections.apply_correction(
            session_id=str(payload["session_id"]),
            target_turn_no=int(payload["target_turn_no"]),
            old_device_tag=str(payload["old_device_tag"]),
            new_device_tag=str(payload["new_device_tag"]),
            operator_id=str(payload.get("operator_id", "")),
            old_surface_text=str(payload.get("old_surface_text", "")),
            new_surface_text=str(payload.get("new_surface_text", "")),
            reason=str(payload.get("reason", "")),
            expected_generation=payload.get("expected_generation"),
        )
        return report.to_dict()

    def undo_device_correction(
        self,
        correction_id: str,
        *,
        undo_reason: str = "",
        operator_id: str = "",
        as_of: str | None = None,
    ) -> dict[str, Any]:
        report = self.device_corrections.undo_correction(
            correction_id,
            undo_reason=undo_reason or "值班员复核后撤销设备纠错，恢复原指代",
            operator_id=operator_id,
            as_of=as_of,
        )
        return report.to_dict()

    def correction_session_view(self, session_id: str) -> dict[str, Any]:
        return self.device_corrections.session_view(session_id)

    def recheck_voided_citations(
        self,
        *,
        session_id: str,
        correction_id: str | None = None,
        operator_id: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        results = self.device_corrections.recheck_voided_citations(
            session_id=session_id,
            correction_id=correction_id,
            operator_id=operator_id,
            as_of=as_of,
        )
        return {
            "session_id": session_id,
            "recheck_results": [item.to_dict() for item in results],
            "passed_count": sum(1 for item in results if item.passed),
            "failed_count": sum(1 for item in results if not item.passed),
            "salvage": self.device_corrections.build_salvage_report(
                session_id, operator_id=operator_id, as_of=as_of
            ).to_dict(),
        }

    def audit_session(self, session_id: str) -> dict[str, Any]:
        entries = self.journal.list_entries(session_id=session_id)
        checks = [self.journal.verify_entry_currency(entry.entry_id).to_dict() for entry in entries]
        return {
            "session_id": session_id,
            "turn_count": len(entries),
            "current_acl_generation": self.acl_store.get_generation(),
            "current_index_generation": self.proc_index.get_generation(),
            "currency_checks": checks,
        }

    def run_normal_demo(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        boot = self.bootstrap_from_sample_dir(base)
        dialog = json.loads((base / "dialog_turns_normal.json").read_text(encoding="utf-8"))
        session_id = str(dialog["session_id"])
        operator_id = str(dialog["operator_id"])
        substation_id = str(dialog["substation_id"])

        turn_outputs: list[dict[str, Any]] = []
        for turn in dialog["turns"]:
            turn_outputs.append(
                self.ask_turn(
                    session_id=session_id,
                    operator_id=operator_id,
                    substation_id=substation_id,
                    query=str(turn["query"]),
                    as_of=str(turn["as_of"]),
                )
            )

        rev = dialog["mid_session_revision"]
        old_proc = self.proc_index.get_version(rev["procedure_code"], rev["superseded_version"])
        if old_proc is not None and old_proc.status == "ACTIVE":
            new_proc = ProcedureVersion.from_dict(
                {
                    "procedure_code": rev["procedure_code"],
                    "version_label": rev["new_version_label"],
                    "substation_id": substation_id,
                    "category": old_proc.category,
                    "clearance": old_proc.clearance,
                    "status": "ACTIVE",
                    "effective_from": rev["effective_from"],
                    "effective_to": rev["effective_to"],
                    "title": rev["title"],
                    "clauses": rev["clauses"],
                }
            )
            self.proc_index.supersede_and_publish(
                old_version_label=old_proc.version_label,
                expected_old_lock_rev=old_proc.lock_revision,
                new_procedure=new_proc,
            )

        recheck = rev["recheck_turn"]
        recheck_output = self.ask_turn(
            session_id=session_id,
            operator_id=operator_id,
            substation_id=substation_id,
            query=str(recheck["query"]),
            as_of=str(recheck["as_of"]),
        )
        turn_outputs.append(recheck_output)
        audit = self.audit_session(session_id)
        export_manifest = self.journal.export_atomic_json(
            self.config.data_dir / f"journal_{session_id}.json",
            session_id=session_id,
        )
        return {
            "bootstrap": boot,
            "turns": turn_outputs,
            "session_audit": audit,
            "export_manifest": export_manifest.to_dict(),
        }

    def run_dirty_demo(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        self.bootstrap_from_sample_dir(base)
        dirty = json.loads((base / "dirty_audit_cases.json").read_text(encoding="utf-8"))

        overlap_candidate = ProcedureVersion.from_dict(dirty["overlap_procedure_candidate"])
        try:
            self.proc_index.register_version(overlap_candidate, strict_overlap=True)
            overlap_result: dict[str, Any] = {"rejected": False}
        except EffectiveOverlapError as exc:
            overlap_result = {
                "rejected": True,
                "error": str(exc),
                "conflicts": [item.to_dict() for item in exc.conflicts],
            }

        stale_req = dirty["stale_acl_update"]
        try:
            self.acl_store.update_rule_optimistic(
                str(stale_req["rule_id"]),
                int(stale_req["expected_version"]),
                priority=int(stale_req["new_priority"]),
                effect=str(stale_req["new_effect"]),
            )
            stale_acl_result: dict[str, Any] = {"rejected": False}
        except StaleAclVersionError as exc:
            stale_acl_result = {
                "rejected": True,
                "error": str(exc),
                "expected_version": exc.expected_version,
                "actual_version": exc.actual_version,
            }

        mixed = dirty["mixed_unicode_query"]
        mixed_resolved = self.context_resolver.resolve_turn(str(mixed["query"]))
        all_offsets_aligned = all(tok.matches_source(str(mixed["query"])) for tok in mixed_resolved.tokens)

        unauth = dirty["unauthorized_cross_station_query"]
        unauth_out = self.ask_turn(
            session_id="SESS-DIRTY-UNAUTH",
            operator_id=str(unauth["operator_id"]),
            substation_id=str(unauth["substation_id"]),
            query=str(unauth["query"]),
            as_of="2026-12-03T10:00:00Z",
        )
        empty_q = dirty["empty_hit_query"]
        empty_out = self.ask_turn(
            session_id="SESS-DIRTY-EMPTY",
            operator_id=str(empty_q["operator_id"]),
            substation_id=str(empty_q["substation_id"]),
            query=str(empty_q["query"]),
            as_of="2026-12-03T10:00:00Z",
        )
        ood_q = dirty["ood_chitchat_query"]
        ood_out = self.ask_turn(
            session_id="SESS-DIRTY-OOD",
            operator_id=str(ood_q["operator_id"]),
            substation_id=str(ood_q["substation_id"]),
            query=str(ood_q["query"]),
            as_of="2026-12-03T10:00:00Z",
        )
        return {
            "overlap_guard": overlap_result,
            "stale_acl_guard": stale_acl_result,
            "mixed_unicode_alignment": {
                "all_tokens_aligned": all_offsets_aligned,
                "token_count": len(mixed_resolved.tokens),
                "entities": [ent.to_dict() for ent in mixed_resolved.entities],
            },
            "unauthorized_query": {
                "recall_status": unauth_out["recall"]["status_code"],
                "answer_status": unauth_out["answer"]["answer_status"],
                "blocked_by_acl_count": unauth_out["recall"]["blocked_by_acl_count"],
            },
            "empty_hit_query": {
                "recall_status": empty_out["recall"]["status_code"],
                "answer_status": empty_out["answer"]["answer_status"],
            },
            "ood_query": {
                "answer_status": ood_out["answer"]["answer_status"],
                "ood_rejected": ood_out["answer"]["ood_rejected"],
                "abstention_reason": ood_out["answer"]["abstention_reason"],
            },
        }

    @staticmethod
    def summarize_turn_output(out: dict[str, Any]) -> dict[str, Any]:
        """压缩一轮问答输出，保留纠错演练断言所需的关键证据。"""
        answer = out["answer"]
        return {
            "entry_id": out["entry_id"],
            "turn_no": out["turn_no"],
            "resolved_equipment_tags": out["resolved_query"]["equipment_tags"],
            "coreferences": out["resolved_query"]["coreferences"],
            "answer_status": answer["answer_status"],
            "answer_text": answer["answer_text"],
            "cited_clause_ids": answer["cited_clause_ids"],
            "anchors": [
                {
                    "clause_id": anchor["clause_id"],
                    "procedure_code": anchor["procedure_code"],
                    "version_label": anchor["version_label"],
                    "clause_no": anchor["clause_no"],
                    "sentence": anchor["sentence"],
                }
                for anchor in answer["anchors"]
            ],
            "recall_hits": [
                {
                    "clause_id": hit["clause_id"],
                    "equipment_tags": hit["equipment_tags"],
                    "final_score": hit["final_score"],
                }
                for hit in out["recall"]["hits"]
            ],
            "reap_invalidation_codes": out["reap_audit"]["invalidation_reasons"],
            "device_reference": out.get("device_reference"),
        }

    def _ledger_fingerprint(self, session_id: str) -> tuple[str, int, dict[str, str]]:
        entries = self.journal.list_entries(session_id=session_id)
        payload = [
            (
                entry.entry_id,
                entry.turn_no,
                entry.answer_status,
                entry.answer_text,
                json.dumps(list(entry.citations), ensure_ascii=False, sort_keys=True),
                list(entry.equipment_tags),
            )
            for entry in entries
        ]
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        return digest, len(entries), {entry.entry_id: entry.answer_text for entry in entries}

    def run_correction_demo(self, sample_dir: str | Path) -> dict[str, Any]:
        """设备认错纠错全链路演练：纠错作废、台账保全、并发屏障、撤销重检、残存评估。"""
        base = Path(sample_dir)
        boot = self.bootstrap_from_sample_dir(base)
        cases = json.loads(
            (base / "device_correction_cases.json").read_text(encoding="utf-8")
        )
        session_id = str(cases["session_id"])
        operator_id = str(cases["operator_id"])
        substation_id = str(cases["substation_id"])

        extra_rules = [AclRule.from_dict(item) for item in cases.get("extra_acl_rules", [])]
        extra_acl_inserted = self.acl_store.seed_rules(extra_rules)
        extra_procedures = [
            ProcedureVersion.from_dict(item) for item in cases.get("extra_procedures", [])
        ]
        extra_proc_inserted = self.proc_index.seed_procedures(extra_procedures)

        def ask_case(turn: dict[str, Any]) -> dict[str, Any]:
            return self.ask_turn(
                session_id=session_id,
                operator_id=operator_id,
                substation_id=substation_id,
                query=str(turn["query"]),
                as_of=turn.get("as_of"),
            )

        # 第 1 轮：一条同时依赖已确认母线设备与被认错 112 设备的混合答复。
        turn1 = ask_case(cases["turns"][0])

        # 值班员核对并确认母线侧设备。
        confirmed = cases["confirmed_devices"]
        confirm_out = self.confirm_devices(
            session_id=session_id,
            device_tags=list(confirmed["tags"]),
            operator_id=operator_id,
            turn_no=confirmed.get("turn_no"),
            surface_by_tag=confirmed.get("surfaces"),
        )

        # 并发追问：在纠错提交“之前”完成准备并快照旧指代屏障。
        followup = cases["concurrent_followup"]
        pending = self.begin_turn(
            session_id=session_id,
            operator_id=operator_id,
            substation_id=substation_id,
            query=str(followup["query"]),
            as_of=followup.get("as_of"),
        )
        pending_prepared = {
            "observed_generation": pending.observed_generation,
            "equipment_tags": list(pending.resolved.equipment_tags),
            "prepared_answer_status": pending.answer.answer_status,
            "prepared_cited_clause_ids": list(pending.answer.cited_clause_ids),
        }

        # 纠错前台账指纹（此时只有第 1 轮）。
        fp_before, count_before, answers_before = self._ledger_fingerprint(session_id)

        # 值班员改正第 1 轮设备：FEEDER_112 -> FEEDER_113。
        corr = cases["correction"]
        impact = self.apply_device_correction(
            {
                "session_id": session_id,
                "target_turn_no": int(corr["target_turn_no"]),
                "old_device_tag": str(corr["old_device_tag"]),
                "new_device_tag": str(corr["new_device_tag"]),
                "old_surface_text": str(corr.get("old_surface_text", "")),
                "new_surface_text": str(corr.get("new_surface_text", "")),
                "operator_id": str(corr.get("operator_id") or operator_id),
                "reason": str(corr.get("reason", "")),
            }
        )
        correction_id = impact["correction"]["correction_id"]

        # 纠错后立即核对台账：原答复与原引证必须逐字节保留，行数不变。
        fp_after, count_after, answers_after = self._ledger_fingerprint(session_id)
        ledger_preserved = (
            fp_before == fp_after
            and count_before == count_after
            and answers_before == answers_after
            and answers_after.get(turn1["entry_id"]) == turn1["answer"]["answer_text"]
        )

        # 并发追问此刻才发出：屏障发现世代前进，按新指代重算后追加台账。
        followup_out = self.emit_turn(pending)
        view_after_correction = self.correction_session_view(session_id)

        # 撤销纠错：原指代恢复；作废条款自动重检，通过者才恢复可用。
        undo_spec = cases["undo"]
        undo_out = self.undo_device_correction(
            correction_id,
            undo_reason=str(undo_spec.get("undo_reason", "")),
            operator_id=operator_id,
            as_of=undo_spec.get("as_of"),
        )

        # 撤销后继续核对已经确认的母线设备。
        post_turn = ask_case(cases["post_undo_turn"])

        export_manifest = self.journal.export_atomic_json(
            self.config.data_dir / f"journal_{session_id}.json",
            session_id=session_id,
        )
        export_payload = json.loads(Path(export_manifest.output_path).read_text(encoding="utf-8"))

        return {
            "bootstrap": {
                **boot,
                "extra_acl_rules_inserted": extra_acl_inserted,
                "extra_procedures_inserted": extra_proc_inserted,
            },
            "session_id": session_id,
            "operator_id": operator_id,
            "substation_id": substation_id,
            "turn1": self.summarize_turn_output(turn1),
            "confirmations": confirm_out,
            "concurrent_followup_prepare": pending_prepared,
            "correction_impact": impact,
            "ledger_preservation": {
                "fingerprint_before": fp_before,
                "fingerprint_after": fp_after,
                "identical": ledger_preserved,
                "entry_count_before": count_before,
                "entry_count_after_correction": count_after,
                "original_turn1_answer_text_preserved": answers_after.get(turn1["entry_id"])
                == turn1["answer"]["answer_text"],
            },
            "concurrent_followup_emitted": self.summarize_turn_output(followup_out),
            "session_view_after_correction": view_after_correction,
            "undo": undo_out,
            "post_undo_turn": self.summarize_turn_output(post_turn),
            "export_manifest": export_manifest.to_dict(),
            "export_entry_count": export_payload["entry_count"],
        }


# 语义化门面别名，便于以不同命名习惯调用设备纠错能力。
GridDispatchRagPipeline.correct_device = GridDispatchRagPipeline.apply_device_correction
GridDispatchRagPipeline.undo_correction = GridDispatchRagPipeline.undo_device_correction
GridDispatchRagPipeline.get_correction_view = GridDispatchRagPipeline.correction_session_view
