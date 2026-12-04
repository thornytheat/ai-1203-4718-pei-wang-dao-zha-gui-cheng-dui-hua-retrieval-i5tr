from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from grid_dispatch_rag.grounded_answer_synth import GroundedAnswer, SentenceAnchor
from grid_dispatch_rag.procedure_ver_index import ProcedureVersion, ProcedureVersionIndex
from grid_dispatch_rag.stale_citation_reaper import CacheFingerprint, ReapAndRefreshResult
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal


class TestSwitchRagJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "journal.sqlite"
        self.acl_store = SubstationAclStore(self.db_path)
        self.proc_index = ProcedureVersionIndex(self.db_path)
        self.journal = SwitchRagJournal(self.db_path, self.acl_store, self.proc_index)
        self._seed()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        self.acl_store.create_rule(
            AclRule.from_dict(
                {
                    "rule_id": "ACL-J1",
                    "operator_id": "OP-DC",
                    "role": "SHIFT_OPERATOR",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "region": "EAST",
                    "max_clearance": "STATION_OPS",
                    "allowed_categories": ["BUS_TRANSFER"],
                    "effect": "ALLOW",
                    "priority": 60,
                }
            )
        )
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-OP-35KV-BUS",
                    "version_label": "v2.0",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "category": "BUS_TRANSFER",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": None,
                    "title": "东城站母线规程",
                    "clauses": [
                        {
                            "clause_id": "CL-J-1",
                            "clause_no": "4.2.1",
                            "equipment_tags": ["10kV_BUS_II"],
                            "exposure_rank": 1,
                            "text": "倒母线前先退备自投压板。",
                        }
                    ],
                }
            )
        )

    def _append_sample(self, session_id: str = "SESS-1", turn_no: int = 1) -> str:
        anchor = SentenceAnchor(
            sentence="倒母线前先退备自投压板。",
            clause_id="CL-J-1",
            procedure_code="DL-OP-35KV-BUS",
            version_label="v2.0",
            clause_no="4.2.1",
            quote_start=0,
            quote_end=12,
            quoted_excerpt="倒母线前先退备自投压板。",
        )
        answer = GroundedAnswer(
            answer_status="ANSWERED",
            answer_text="1. 倒母线前先退备自投压板。",
            anchors=(anchor,),
            raw_logit=2.0,
            uncalibrated_confidence=0.88,
            calibrated_confidence=0.71,
            ood_energy=0.22,
            ood_rejected=False,
            cited_clause_ids=("CL-J-1",),
        )
        reap = ReapAndRefreshResult(
            cache_status="MISS_COMPUTED",
            cache_key="key123",
            retriggered_recall=False,
            stage_order=("acl_snapshot", "answer_synth"),
            fingerprint=CacheFingerprint(
                code_version="1.0.0",
                config_hash="cfg_abc",
                upstream_digest="up_1",
                acl_generation=self.acl_store.get_generation(),
                index_generation=self.proc_index.get_generation(),
            ),
            stale_notices=(),
            retained_clause_ids=(),
            refreshed_clause_ids=("CL-J-1",),
        )
        entry = self.journal.append_turn(
            session_id=session_id,
            turn_no=turn_no,
            operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG",
            raw_query="倒母线前备自投怎么操作？",
            rewritten_query="倒母线前备自投怎么操作？",
            equipment_tags=("10kV_BUS_II",),
            answer=answer,
            reap_result=reap,
        )
        return entry.entry_id

    def test_append_and_get_entry_binds_generations(self) -> None:
        entry_id = self._append_sample()
        loaded = self.journal.get_entry(entry_id)
        assert loaded is not None
        self.assertEqual(loaded.acl_generation, self.acl_store.get_generation())
        self.assertEqual(loaded.index_generation, self.proc_index.get_generation())
        self.assertEqual(loaded.cited_clause_ids, ("CL-J-1",))

    def test_verify_entry_currency_true_when_unchanged(self) -> None:
        entry_id = self._append_sample()
        check = self.journal.verify_entry_currency(entry_id)
        self.assertTrue(check.is_current)
        self.assertEqual(check.stale_clause_ids, ())

    def test_verify_entry_currency_detects_revoked_procedure(self) -> None:
        entry_id = self._append_sample()
        self.proc_index.revoke_version("DL-OP-35KV-BUS", "v2.0", expected_lock_rev=1)
        check = self.journal.verify_entry_currency(entry_id)
        self.assertFalse(check.is_current)
        self.assertIn("CL-J-1", check.stale_clause_ids)

    def test_verify_entry_currency_detects_acl_revocation(self) -> None:
        entry_id = self._append_sample()
        self.acl_store.revoke_rule("ACL-J1", expected_version=1, reason="交接班撤销")
        check = self.journal.verify_entry_currency(entry_id)
        self.assertFalse(check.is_current)
        self.assertIn("CL-J-1", check.stale_clause_ids)

    def test_load_session_citations_restores_historical_records(self) -> None:
        self._append_sample(session_id="SESS-CIT", turn_no=1)
        citations = self.journal.load_session_citations("SESS-CIT")
        self.assertEqual(len(citations), 1)
        self.assertEqual(citations[0].clause_id, "CL-J-1")
        self.assertEqual(citations[0].config_hash, "cfg_abc")

    def test_export_atomic_json_matches_sha256_and_leaves_no_tmp(self) -> None:
        self._append_sample(session_id="SESS-EXP", turn_no=1)
        out_path = Path(self._tmp.name) / "exports" / "audit_snapshot.json"
        manifest = self.journal.export_atomic_json(out_path, session_id="SESS-EXP")
        self.assertTrue(out_path.is_file())
        raw_bytes = out_path.read_bytes()
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), manifest.sha256_digest)
        data = json.loads(raw_bytes.decode("utf-8"))
        self.assertEqual(data["entry_count"], 1)
        tmp_leftovers = list(out_path.parent.glob(".journal_*.tmp"))
        self.assertEqual(tmp_leftovers, [])

    def test_missing_entry_currency_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.journal.verify_entry_currency("JRN-MISSING")


if __name__ == "__main__":
    unittest.main()
