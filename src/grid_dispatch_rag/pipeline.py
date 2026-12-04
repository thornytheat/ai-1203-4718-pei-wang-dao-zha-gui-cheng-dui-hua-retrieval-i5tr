from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from grid_dispatch_rag.config import RuntimeConfig, load_runtime_config
from grid_dispatch_rag.grounded_answer_synth import GroundedAnswerSynthesizer
from grid_dispatch_rag.procedure_ver_index import (
    EffectiveOverlapError,
    ProcedureVersion,
    ProcedureVersionIndex,
)
from grid_dispatch_rag.scoped_clause_recall import ScopedClauseRecallService
from grid_dispatch_rag.stale_citation_reaper import StaleCitationReaper
from grid_dispatch_rag.substation_acl_store import (
    AclRule,
    StaleAclVersionError,
    SubstationAclStore,
)
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal
from grid_dispatch_rag.turn_context_resolver import DialogTurnRecord, TurnContextResolver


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
        prior_entries = self.journal.list_entries(session_id=session_id)
        history = [
            DialogTurnRecord(
                turn_no=entry.turn_no,
                raw_query=entry.raw_query,
                rewritten_query=entry.rewritten_query,
                equipment_tags=entry.equipment_tags,
                cited_clause_ids=entry.cited_clause_ids,
            )
            for entry in prior_entries
        ]
        next_turn_no = (prior_entries[-1].turn_no + 1) if prior_entries else 1
        resolved = self.context_resolver.resolve_turn(query, history=history)
        historical_citations = self.journal.load_session_citations(session_id)
        active_cfg_hash = config_hash_override or self.config.config_hash

        recall_outcome, reap_result = self.citation_reaper.verify_and_recall(
            session_id=session_id,
            resolved_query=resolved,
            operator_id=operator_id,
            substation_id=substation_id,
            config_hash=active_cfg_hash,
            historical_citations=historical_citations,
            as_of=as_of,
        )
        grounded = self.answer_synth.synthesize(
            resolved_query=resolved,
            recall_outcome=recall_outcome,
            reap_result=reap_result,
        )
        journal_entry = self.journal.append_turn(
            session_id=session_id,
            turn_no=next_turn_no,
            operator_id=operator_id,
            substation_id=substation_id,
            raw_query=query,
            rewritten_query=resolved.rewritten_query,
            equipment_tags=resolved.equipment_tags,
            answer=grounded,
            reap_result=reap_result,
            metadata={
                "as_of": as_of,
                "recall_status": recall_outcome.status_code,
                "blocked_by_acl_count": recall_outcome.blocked_by_acl_count,
            },
        )
        return {
            "entry_id": journal_entry.entry_id,
            "session_id": session_id,
            "turn_no": next_turn_no,
            "resolved_query": resolved.to_dict(),
            "recall": recall_outcome.to_dict(),
            "reap_audit": reap_result.to_dict(),
            "answer": grounded.to_dict(),
            "generations": {
                "acl_generation": reap_result.fingerprint.acl_generation,
                "index_generation": reap_result.fingerprint.index_generation,
            },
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
