from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from grid_dispatch_rag.cli import main as cli_main
from grid_dispatch_rag.config import load_runtime_config
from grid_dispatch_rag.device_correction import (
    REASON_CITATION_VOIDED,
    REASON_DEVICE_WITHDRAWN,
    REASON_MIXED_DEPENDENCY,
    VOID_RECHECK_FAILED,
    VOID_RECHECK_PASSED,
    CorrectionConflictError,
    CorrectionNotFoundError,
    DeviceCorrectionError,
    DeviceCorrectionService,
)
from grid_dispatch_rag.device_correction_reaper import (
    DeviceCorrectionReaper,
    DeviceReferenceCorrector,
)
from grid_dispatch_rag.grounded_answer_synth import GroundedAnswer, SentenceAnchor
from grid_dispatch_rag.pipeline import GridDispatchRagPipeline
from grid_dispatch_rag.procedure_ver_index import ProcedureVersion, ProcedureVersionIndex
from grid_dispatch_rag.scoped_clause_recall import ScopedClauseRecallService
from grid_dispatch_rag.server import create_server
from grid_dispatch_rag.stale_citation_reaper import (
    CacheFingerprint,
    ReapAndRefreshResult,
    StaleCitationReaper,
)
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore
from grid_dispatch_rag.switch_rag_journal import SwitchRagJournal

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


def _reap_result(acl_generation: int, index_generation: int, config_hash: str = "cfg-test") -> ReapAndRefreshResult:
    return ReapAndRefreshResult(
        cache_status="MISS_COMPUTED",
        cache_key="key-test",
        retriggered_recall=False,
        stage_order=("acl_snapshot", "answer_synth"),
        fingerprint=CacheFingerprint(
            code_version="1.0.0",
            config_hash=config_hash,
            upstream_digest="up-test",
            acl_generation=acl_generation,
            index_generation=index_generation,
        ),
        stale_notices=(),
        retained_clause_ids=(),
        refreshed_clause_ids=(),
    )


def _anchor(clause_id: str, sentence: str, *, code: str = "DL-T", version: str = "v1.0", clause_no: str = "1.0") -> SentenceAnchor:
    return SentenceAnchor(
        sentence=sentence,
        clause_id=clause_id,
        procedure_code=code,
        version_label=version,
        clause_no=clause_no,
        quote_start=0,
        quote_end=len(sentence),
        quoted_excerpt=sentence,
    )


class TestDeviceCorrectionService(unittest.TestCase):
    """M8 服务级测试：作废覆盖、台账保全、残存评估、投影、撤销重检。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "correction.sqlite"
        self.acl_store = SubstationAclStore(self.db_path)
        self.proc_index = ProcedureVersionIndex(self.db_path)
        self.recall = ScopedClauseRecallService(
            acl_store=self.acl_store, proc_index=self.proc_index
        )
        self.reaper = StaleCitationReaper(
            acl_store=self.acl_store,
            proc_index=self.proc_index,
            recall_service=self.recall,
            code_version="1.0.0",
        )
        self.journal = SwitchRagJournal(self.db_path, self.acl_store, self.proc_index)
        self.svc = DeviceCorrectionService(
            self.db_path,
            journal=self.journal,
            proc_index=self.proc_index,
            acl_store=self.acl_store,
            reaper=self.reaper,
        )
        self._seed_world()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_world(self) -> None:
        self.acl_store.create_rule(
            AclRule.from_dict(
                {
                    "rule_id": "ACL-T-CORR",
                    "operator_id": "OP-T",
                    "role": "SHIFT_OPERATOR",
                    "substation_id": "SUB-T",
                    "region": "T",
                    "max_clearance": "STATION_OPS",
                    "allowed_categories": ["BUS_TRANSFER", "GROUNDING"],
                    "effect": "ALLOW",
                    "priority": 60,
                }
            )
        )
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-T-BUS",
                    "version_label": "v1.0",
                    "substation_id": "SUB-T",
                    "category": "BUS_TRANSFER",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": None,
                    "title": "测试母线规程",
                    "clauses": [
                        {
                            "clause_id": "CL-T-BUS-1",
                            "clause_no": "4.1.1",
                            "equipment_tags": ["DEV_CONFIRMED_BUS", "DEV_CONFIRMED_TIE"],
                            "exposure_rank": 1,
                            "text": "已确认母线与母联设备的倒闸步骤：先退出备自投压板，再合上母联断路器。",
                        },
                        {
                            "clause_id": "CL-T-MIX-1",
                            "clause_no": "4.1.2",
                            "equipment_tags": ["DEV_CONFIRMED_BUS", "DEV_WRONG_FEEDER"],
                            "exposure_rank": 2,
                            "text": "母线倒闸配合认错线路间隔的混合条款：同时核对已确认母线状态与被认错线路间隔。",
                        },
                    ],
                }
            )
        )
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-T-GND",
                    "version_label": "v1.0",
                    "substation_id": "SUB-T",
                    "category": "GROUNDING",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": None,
                    "title": "测试接地规程",
                    "clauses": [
                        {
                            "clause_id": "CL-T-GND-GENERIC",
                            "clause_no": "5.1.1",
                            "equipment_tags": ["DEV_GROUND"],
                            "exposure_rank": 1,
                            "text": "严禁带负荷拉合隔离开关，拆除接地线时按先拆导体端、后拆接地端的逆序执行。",
                        },
                        {
                            "clause_id": "CL-T-FEEDER-WRONG",
                            "clause_no": "5.1.2",
                            "equipment_tags": ["DEV_WRONG_FEEDER", "DEV_GROUND"],
                            "exposure_rank": 2,
                            "text": "被认错线路间隔转检修前，须验明无电压后先接接地端、后挂导体端。",
                        },
                    ],
                }
            )
        )

    def _append_turn(
        self,
        *,
        session_id: str,
        turn_no: int,
        tags: tuple[str, ...],
        anchors: tuple[SentenceAnchor, ...],
        query: str = "测试查询",
    ) -> str:
        answer = GroundedAnswer(
            answer_status="ANSWERED",
            answer_text="\n".join(f"{i + 1}. {a.sentence}" for i, a in enumerate(anchors)),
            anchors=anchors,
            raw_logit=2.0,
            uncalibrated_confidence=0.9,
            calibrated_confidence=0.7,
            ood_energy=0.1,
            ood_rejected=False,
            cited_clause_ids=tuple(a.clause_id for a in anchors),
        )
        entry = self.journal.append_turn(
            session_id=session_id,
            turn_no=turn_no,
            operator_id="OP-T",
            substation_id="SUB-T",
            raw_query=query,
            rewritten_query=query,
            equipment_tags=tags,
            answer=answer,
            reap_result=_reap_result(self.acl_store.get_generation(), self.proc_index.get_generation()),
        )
        return entry.entry_id

    def _seed_session_with_mixed_answer(self, session_id: str = "SESS-T-CORR") -> None:
        self._append_turn(
            session_id=session_id,
            turn_no=1,
            tags=("DEV_WRONG_FEEDER", "DEV_CONFIRMED_BUS"),
            anchors=(
                _anchor("CL-T-BUS-1", "已确认母线与母联设备的倒闸步骤：先退出备自投压板，再合上母联断路器。", code="DL-T-BUS"),
                _anchor("CL-T-MIX-1", "母线倒闸配合认错线路间隔的混合条款：同时核对已确认母线状态与被认错线路间隔。", code="DL-T-BUS", clause_no="4.1.2"),
                _anchor("CL-T-GND-GENERIC", "严禁带负荷拉合隔离开关，拆除接地线时按先拆导体端、后拆接地端的逆序执行。", code="DL-T-GND"),
            ),
            query="认错线路配合已确认母线的混合问题",
        )
        # 第 2 轮追问继承了旧指代，其答复完全建立在被认错设备上。
        self._append_turn(
            session_id=session_id,
            turn_no=2,
            tags=("DEV_WRONG_FEEDER",),
            anchors=(
                _anchor("CL-T-FEEDER-WRONG", "被认错线路间隔转检修前，须验明无电压后先接接地端、后挂导体端。", code="DL-T-GND", clause_no="5.1.2"),
            ),
            query="那它的验电接地顺序呢",
        )

    def test_aliases_point_to_same_service(self) -> None:
        self.assertIs(DeviceCorrectionReaper, DeviceCorrectionService)
        self.assertIs(DeviceReferenceCorrector, DeviceCorrectionService)
        self.assertTrue(callable(self.svc.correct_device))
        self.assertTrue(callable(self.svc.assess_reusable_content))

    def test_correction_voids_old_reference_citations_but_never_deletes_ledger(self) -> None:
        session_id = "SESS-T-CORR"
        self._seed_session_with_mixed_answer(session_id)
        self.svc.confirm_devices(
            session_id=session_id,
            device_tags=["DEV_CONFIRMED_BUS", "DEV_CONFIRMED_TIE"],
            operator_id="OP-T",
        )

        before = [
            (
                entry.entry_id,
                entry.turn_no,
                entry.answer_text,
                [dict(c) for c in entry.citations],
                list(entry.cited_clause_ids),
                list(entry.equipment_tags),
            )
            for entry in self.journal.list_entries(session_id=session_id)
        ]
        self.assertEqual(len(before), 2)

        impact = self.svc.apply_correction(
            session_id=session_id,
            target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER",
            new_device_tag="DEV_CORRECT_FEEDER",
            old_surface_text="被认错线路",
            new_surface_text="正确线路",
            operator_id="OP-T",
            reason="值班员核对工作票后纠正设备",
        )

        # 纠错事件与屏障世代。
        self.assertEqual(impact.correction.status, "APPLIED")
        self.assertEqual(impact.correction.seq, 1)
        self.assertEqual(impact.reference_state.generation, 1)
        self.assertEqual(impact.reference_state.withdrawn_tags, ("DEV_WRONG_FEEDER",))
        self.assertEqual(
            impact.reference_state.map_tag("DEV_WRONG_FEEDER"), "DEV_CORRECT_FEEDER"
        )

        # 仅依赖旧指代的两个锚点作废：第1轮混合锚点 + 第2轮继承旧指代的锚点。
        voided = {(v.entry_id, v.anchor_index, v.clause_id) for v in impact.voided_records}
        entries = self.journal.list_entries(session_id=session_id)
        entry_by_turn = {e.turn_no: e for e in entries}
        self.assertIn((entry_by_turn[1].entry_id, 1, "CL-T-MIX-1"), voided)
        self.assertIn((entry_by_turn[2].entry_id, 0, "CL-T-FEEDER-WRONG"), voided)
        self.assertEqual(len(impact.voided_records), 2)
        self.assertTrue(all(v.status == "VOID" for v in impact.voided_records))
        # 纯已确认设备/通用安全条款的引证不作废。
        voided_clause_ids = {v.clause_id for v in impact.voided_records}
        self.assertNotIn("CL-T-BUS-1", voided_clause_ids)
        self.assertNotIn("CL-T-GND-GENERIC", voided_clause_ids)

        # 台账原答复、原引证、标签逐字段保留，行数不变（没有任何 DELETE）。
        after = [
            (
                entry.entry_id,
                entry.turn_no,
                entry.answer_text,
                [dict(c) for c in entry.citations],
                list(entry.cited_clause_ids),
                list(entry.equipment_tags),
            )
            for entry in self.journal.list_entries(session_id=session_id)
        ]
        self.assertEqual(before, after)
        with self.journal._connect() as conn:  # noqa: SLF001 - 直接核验台账物理行数
            row_count = conn.execute(
                "SELECT COUNT(*) AS c FROM switch_rag_journal WHERE session_id = ?",
                (session_id,),
            ).fetchone()["c"]
        self.assertEqual(int(row_count), 2)
        self.assertTrue(impact.ledger_preserved)
        self.assertEqual(impact.ledger_entry_count, 2)

    def test_salvage_report_quantifies_partial_mixed_answer(self) -> None:
        session_id = "SESS-T-SALVAGE"
        self._seed_session_with_mixed_answer(session_id)
        self.svc.confirm_devices(
            session_id=session_id,
            device_tags=["DEV_CONFIRMED_BUS", "DEV_CONFIRMED_TIE"],
            operator_id="OP-T",
        )
        impact = self.svc.apply_correction(
            session_id=session_id,
            target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER",
            new_device_tag="DEV_CORRECT_FEEDER",
            operator_id="OP-T",
        )
        report = impact.salvage

        # 会话级量化：4 个证据段中 2 个仍可用。
        self.assertEqual(report.total_segments, 4)
        self.assertEqual(report.usable_segments, 2)
        self.assertEqual(report.quarantined_segments, 2)
        self.assertAlmostEqual(report.usable_segment_ratio, 0.5, places=4)
        self.assertGreater(report.usable_char_ratio, 0.0)
        self.assertLess(report.usable_char_ratio, 1.0)
        self.assertEqual(set(report.confirmed_tags), {"DEV_CONFIRMED_BUS", "DEV_CONFIRMED_TIE"})

        turn1 = report.answer_for_entry(self.journal.list_entries(session_id=session_id)[0].entry_id)
        self.assertIsNotNone(turn1)
        self.assertEqual(turn1.verdict, "PARTIALLY_USABLE")
        self.assertEqual(
            [s.clause_id for s in turn1.usable_segments],
            ["CL-T-BUS-1", "CL-T-GND-GENERIC"],
        )
        self.assertEqual([s.clause_id for s in turn1.quarantined_segments], ["CL-T-MIX-1"])
        self.assertAlmostEqual(turn1.usable_segment_ratio, 2 / 3, places=4)
        # 可复用文本只含干净证据句，绝不带回混合旧依据句。
        self.assertIn("先退出备自投压板", turn1.reusable_text)
        self.assertIn("逆序执行", turn1.reusable_text)
        self.assertNotIn("混合条款", turn1.reusable_text)

        mixed = turn1.quarantined_segments[0]
        self.assertEqual(mixed.withdrawn_tags_hit, ("DEV_WRONG_FEEDER",))
        self.assertIn("DEV_CONFIRMED_BUS", mixed.confirmed_tags_hit)
        reasons = set(mixed.quarantine_reasons)
        self.assertIn(REASON_MIXED_DEPENDENCY, reasons)
        self.assertIn(REASON_DEVICE_WITHDRAWN, reasons)
        self.assertIn(REASON_CITATION_VOIDED, reasons)

        turn2 = report.answers[1]
        self.assertEqual(turn2.verdict, "FULLY_WITHDRAWN")
        self.assertEqual(turn2.usable_segments, ())
        self.assertEqual(turn2.reusable_text, "")

    def test_projection_remaps_history_and_excludes_withdrawn_evidence(self) -> None:
        session_id = "SESS-T-PROJ"
        self._seed_session_with_mixed_answer(session_id)
        self.svc.apply_correction(
            session_id=session_id,
            target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER",
            new_device_tag="DEV_CORRECT_FEEDER",
            operator_id="OP-T",
        )
        projection = self.svc.build_projection(session_id, operator_id="OP-T")

        # 历史标签按映射改写，旧标签不出现在携带标签中。
        projected_tags = [tuple(record.equipment_tags) for record in projection.history]
        self.assertEqual(
            projected_tags[0], ("DEV_CORRECT_FEEDER", "DEV_CONFIRMED_BUS")
        )
        self.assertEqual(projected_tags[1], ("DEV_CORRECT_FEEDER",))
        self.assertIn("DEV_CORRECT_FEEDER", projection.carry_forward_tags)
        self.assertNotIn("DEV_WRONG_FEEDER", projection.carry_forward_tags)

        # 只有抢救可用条款进入后续上下文的引证集合。
        self.assertEqual(
            set(projection.reusable_clause_ids),
            {"CL-T-BUS-1", "CL-T-GND-GENERIC"},
        )
        excluded = {ref["clause_id"] for ref in projection.excluded_segment_refs}
        self.assertEqual(excluded, {"CL-T-MIX-1", "CL-T-FEEDER-WRONG"})
        self.assertTrue(all("quarantine_reasons" in ref for ref in projection.excluded_segment_refs))

    def test_undo_restores_original_reference_and_rechecks_voided_clauses(self) -> None:
        session_id = "SESS-T-UNDO"
        self._seed_session_with_mixed_answer(session_id)
        impact = self.svc.apply_correction(
            session_id=session_id,
            target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER",
            new_device_tag="DEV_CORRECT_FEEDER",
            operator_id="OP-T",
        )
        correction_id = impact.correction.correction_id
        self.assertEqual(self.svc.snapshot_generation(session_id), 1)

        undo = self.svc.undo_correction(correction_id, operator_id="OP-T")
        self.assertEqual(undo.correction.status, "UNDONE")
        self.assertEqual(undo.reference_state.generation, 2)
        self.assertEqual(undo.reference_state.withdrawn_tags, ())
        self.assertEqual(undo.restored_reference_tags, ("DEV_WRONG_FEEDER",))
        # 原指代恢复：映射链回到旧标签。
        self.assertEqual(undo.reference_state.map_tag("DEV_WRONG_FEEDER"), "DEV_WRONG_FEEDER")

        # 两条作废引证都经过重检；条款仍现行有效且授权正常 -> 恢复。
        self.assertEqual(len(undo.recheck_results), 2)
        self.assertTrue(all(item.passed for item in undo.recheck_results))
        self.assertTrue(all(item.status == VOID_RECHECK_PASSED for item in undo.recheck_results))
        for void in self.svc.list_voids(session_id, correction_id=correction_id):
            self.assertEqual(void.status, VOID_RECHECK_PASSED)
            self.assertIsNotNone(void.rechecked_at)

        # 重检通过后，混合答复的内容重新全部可用于后续追问。
        self.assertEqual(undo.salvage.total_segments, 4)
        self.assertEqual(undo.salvage.quarantined_segments, 0)
        self.assertEqual(undo.salvage.usable_segments, 4)

    def test_undo_recheck_failure_keeps_voided_evidence_quarantined(self) -> None:
        session_id = "SESS-T-UNDO-FAIL"
        self.proc_index.register_version(
            ProcedureVersion.from_dict(
                {
                    "procedure_code": "DL-T-DEAD",
                    "version_label": "v1.0",
                    "substation_id": "SUB-T",
                    "category": "GROUNDING",
                    "clearance": "STATION_OPS",
                    "status": "ACTIVE",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": None,
                    "title": "即将作废的线路规程",
                    "clauses": [
                        {
                            "clause_id": "CL-T-DEAD",
                            "clause_no": "9.1.1",
                            "equipment_tags": ["DEV_WRONG_FEEDER"],
                            "exposure_rank": 1,
                            "text": "被纠错设备对应的现行条款，撤销纠错前规程被作废。",
                        }
                    ],
                }
            )
        )
        self._append_turn(
            session_id=session_id,
            turn_no=1,
            tags=("DEV_WRONG_FEEDER",),
            anchors=(_anchor("CL-T-DEAD", "被纠错设备对应的现行条款，撤销纠错前规程被作废。", code="DL-T-DEAD"),),
        )
        impact = self.svc.apply_correction(
            session_id=session_id,
            target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER",
            new_device_tag="DEV_CORRECT_FEEDER",
            operator_id="OP-T",
        )
        self.assertEqual(len(impact.voided_records), 1)

        # 纠错生效期间规程被作废（世代递增 + 乐观锁）。
        self.proc_index.revoke_version("DL-T-DEAD", "v1.0", expected_lock_rev=1)

        undo = self.svc.undo_correction(impact.correction.correction_id, operator_id="OP-T")
        self.assertEqual(len(undo.recheck_results), 1)
        result = undo.recheck_results[0]
        self.assertFalse(result.passed)
        self.assertEqual(result.status, VOID_RECHECK_FAILED)
        self.assertIn("PROCEDURE_REVOKED", result.invalidation_codes)

        # 原指代映射虽已恢复，但失效条款重检未过，证据继续隔离，不会被带回。
        self.assertEqual(undo.reference_state.withdrawn_tags, ())
        self.assertEqual(undo.salvage.quarantined_segments, 1)
        segment = undo.salvage.answers[0].quarantined_segments[0]
        self.assertEqual(segment.clause_id, "CL-T-DEAD")
        self.assertIn("VOIDED_CITATION_RECHECK_FAILED", segment.quarantine_reasons)
        self.assertIn("CLAUSE_NOT_CURRENT", segment.quarantine_reasons)
        self.assertEqual(
            self.svc.list_voids(session_id)[0].status, VOID_RECHECK_FAILED
        )

    def test_correction_validation_and_optimistic_barrier_conflict(self) -> None:
        session_id = "SESS-T-VALID"
        self._seed_session_with_mixed_answer(session_id)

        with self.assertRaises(DeviceCorrectionError):
            self.svc.apply_correction(
                session_id=session_id, target_turn_no=99,
                old_device_tag="DEV_WRONG_FEEDER", new_device_tag="DEV_CORRECT",
            )
        with self.assertRaises(DeviceCorrectionError):
            self.svc.apply_correction(
                session_id=session_id, target_turn_no=1,
                old_device_tag="SAME", new_device_tag="SAME",
            )
        with self.assertRaises(CorrectionConflictError):
            self.svc.apply_correction(
                session_id=session_id, target_turn_no=1,
                old_device_tag="DEV_WRONG_FEEDER", new_device_tag="DEV_CORRECT",
                expected_generation=99,
            )

        impact = self.svc.apply_correction(
            session_id=session_id, target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER", new_device_tag="DEV_CORRECT",
        )
        with self.assertRaises(CorrectionConflictError):
            self.svc.apply_correction(
                session_id=session_id, target_turn_no=1,
                old_device_tag="DEV_WRONG_FEEDER", new_device_tag="DEV_OTHER",
                expected_generation=0,
            )
        with self.assertRaises(DeviceCorrectionError):
            # 同一纠错重复提交被拒绝。
            self.svc.apply_correction(
                session_id=session_id, target_turn_no=1,
                old_device_tag="DEV_WRONG_FEEDER", new_device_tag="DEV_CORRECT",
            )
        with self.assertRaises(CorrectionNotFoundError):
            self.svc.undo_correction("CORR-MISSING")

        # 撤销后允许对同一旧->新映射重新纠错（新事件、新屏障世代）。
        self.svc.undo_correction(impact.correction.correction_id)
        reapplied = self.svc.apply_correction(
            session_id=session_id, target_turn_no=1,
            old_device_tag="DEV_WRONG_FEEDER", new_device_tag="DEV_CORRECT",
        )
        self.assertEqual(reapplied.correction.seq, 3)
        self.assertEqual(self.svc.snapshot_generation(session_id), 3)


class TestCorrectionScenarioPipelineAndApi(unittest.TestCase):
    """端到端：示例演练、确定性并发屏障、真实线程并发与 HTTP/CLI 入口。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.config = load_runtime_config(
            config_dir=CONFIG_DIR,
            data_dir=self.data_dir,
            db_path=self.data_dir / "correction_e2e.sqlite",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_demo_scenario_encodes_all_six_requirements(self) -> None:
        pipeline = GridDispatchRagPipeline(config=self.config)
        report = pipeline.run_correction_demo(SAMPLE_DIR)

        # 引导与追加规程。
        self.assertEqual(report["bootstrap"]["acl_rules_inserted"], 6)
        self.assertEqual(report["bootstrap"]["extra_procedures_inserted"], 2)
        self.assertEqual(report["export_entry_count"], 3)

        # 要求 2：纠错作废旧指代引证，台账原答复不被删除/改写。
        preservation = report["ledger_preservation"]
        self.assertTrue(preservation["identical"])
        self.assertTrue(preservation["original_turn1_answer_text_preserved"])
        self.assertEqual(preservation["entry_count_before"], 1)
        self.assertEqual(preservation["entry_count_after_correction"], 1)

        impact = report["correction_impact"]
        voided_clauses = {v["clause_id"] for v in impact["voided_records"]}
        self.assertIn("CL-MIX-BUS112-01", voided_clauses)
        self.assertTrue(
            all("FEEDER_112" in v["dependent_device_tags"] for v in impact["voided_records"])
        )

        # 要求 5：混合答复的残存内容被量化，已确认母线句保留、混合句隔离。
        salvage = impact["salvage"]
        turn1_salvage = salvage["answers"][0]
        self.assertEqual(turn1_salvage["verdict"], "PARTIALLY_USABLE")
        self.assertIn("CL-BUS-101-V2", turn1_salvage["reusable_clause_ids"])
        self.assertIn("CL-BUS-102-V2", turn1_salvage["reusable_clause_ids"])
        self.assertIn("CL-MIX-BUS112-01", [s["clause_id"] for s in turn1_salvage["quarantined_segments"]])
        self.assertGreater(turn1_salvage["usable_char_ratio"], 0.0)
        self.assertLess(turn1_salvage["usable_char_ratio"], 1.0)
        self.assertIn("10kV_BUS_II", salvage["confirmed_tags"])

        # 要求 3：并发追问准备于纠错前、发出于纠错后 -> 屏障重算且不再用旧指代。
        prepared = report["concurrent_followup_prepare"]
        self.assertEqual(prepared["observed_generation"], 0)
        self.assertIn("FEEDER_112", prepared["equipment_tags"])
        emitted = report["concurrent_followup_emitted"]
        ref = emitted["device_reference"]
        self.assertTrue(ref["barrier_recomputed"])
        self.assertEqual(ref["generation"], 1)
        self.assertIn("FEEDER_113", ref["equipment_tags"])
        self.assertNotIn("FEEDER_112", ref["equipment_tags"])
        self.assertIn("CL-FDR-113-01", emitted["cited_clause_ids"])
        for anchor in emitted["anchors"]:
            tags = pipeline.device_corrections.segment_device_tags(anchor["clause_id"], anchor["sentence"])
            self.assertNotIn("FEEDER_112", tags)

        # 要求 4：撤销恢复原指代，作废条款重检通过。
        undo = report["undo"]
        self.assertEqual(undo["correction"]["status"], "UNDONE")
        self.assertEqual(undo["reference_state"]["withdrawn_tags"], [])
        self.assertGreaterEqual(undo["recheck_passed_count"], 1)
        self.assertEqual(undo["recheck_failed_count"], 0)
        self.assertTrue(all(r["passed"] for r in undo["recheck_results"]))

        # 撤销后继续核对已确认设备的追问正常作答。
        self.assertEqual(report["post_undo_turn"]["answer_status"], "ANSWERED")

        # 原子导出快照仍包含全部三轮原答复（台账未因纠错丢答复）。
        export_path = Path(report["export_manifest"]["output_path"])
        self.assertTrue(export_path.is_file())
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(len(exported["entries"]), 3)
        raw_export = export_path.read_text(encoding="utf-8")
        self.assertIn("CL-MIX-BUS112-01", raw_export)
        self.assertIn("配合112东城线间隔检修", raw_export)

        # 台账物理记录数与导出一致。
        self.assertEqual(len(pipeline.journal.list_entries(session_id=report["session_id"])), 3)

    def test_plain_ask_without_correction_has_stable_barrier(self) -> None:
        pipeline = GridDispatchRagPipeline(config=self.config)
        pipeline.bootstrap_from_sample_dir(SAMPLE_DIR)
        pending = pipeline.begin_turn(
            session_id="SESS-PLAIN",
            operator_id="OP-DONGCHENG-01",
            substation_id="SUB-35KV-DONGCHENG",
            query="10kV II段母线倒母线前备自投和100母联怎么操作？",
            as_of="2026-12-04T08:00:00Z",
        )
        self.assertEqual(pending.observed_generation, 0)
        out = pipeline.emit_turn(pending)
        self.assertEqual(out["answer"]["answer_status"], "ANSWERED")
        self.assertFalse(out["device_reference"]["barrier_recomputed"])
        self.assertEqual(out["device_reference"]["generation"], 0)
        self.assertEqual(out["device_reference"]["withdrawn_tags"], [])

    def test_deterministic_race_begin_before_correction_emit_after(self) -> None:
        """直接驱动两阶段协议，精确复现“纠错生效后才发出答复”的并发序。"""
        pipeline = GridDispatchRagPipeline(config=self.config)
        pipeline.bootstrap_from_sample_dir(SAMPLE_DIR)
        cases = json.loads((SAMPLE_DIR / "device_correction_cases.json").read_text(encoding="utf-8"))
        pipeline.proc_index.seed_procedures(
            [ProcedureVersion.from_dict(item) for item in cases["extra_procedures"]]
        )
        sid = "SESS-RACE-DETERMINISTIC"
        pipeline.ask_turn(
            session_id=sid,
            operator_id="OP-DONGCHENG-01",
            substation_id="SUB-35KV-DONGCHENG",
            query=str(cases["turns"][0]["query"]),
            as_of="2026-12-04T08:00:00Z",
        )
        pending = pipeline.begin_turn(
            session_id=sid,
            operator_id="OP-DONGCHENG-01",
            substation_id="SUB-35KV-DONGCHENG",
            query=str(cases["concurrent_followup"]["query"]),
            as_of="2026-12-04T08:15:00Z",
        )
        self.assertIn("FEEDER_112", pending.resolved.equipment_tags)
        # 纠错在准备之后、发出之前提交。
        impact = pipeline.apply_device_correction(
            {
                "session_id": sid,
                "target_turn_no": 1,
                "old_device_tag": "FEEDER_112",
                "new_device_tag": "FEEDER_113",
                "old_surface_text": "112东城线",
                "new_surface_text": "113城西线",
                "operator_id": "OP-DONGCHENG-01",
            }
        )
        self.assertEqual(pipeline.device_corrections.snapshot_generation(sid), 1)
        emitted = pipeline.emit_turn(pending)
        self.assertTrue(emitted["device_reference"]["barrier_recomputed"])
        self.assertIn("FEEDER_113", emitted["resolved_query"]["equipment_tags"])
        self.assertNotIn("FEEDER_112", emitted["resolved_query"]["equipment_tags"])
        # 新台账答复的每个锚点都不依赖被撤旧设备。
        state = pipeline.device_corrections.reference_state(sid)
        for anchor in emitted["answer"]["anchors"]:
            tags = pipeline.device_corrections.segment_device_tags(anchor["clause_id"], anchor["sentence"])
            self.assertFalse(any(state.is_withdrawn(tag) for tag in tags))
        # 纠错影响报告中的台账保全仍然成立。
        self.assertTrue(impact["ledger_preserved"])

    def test_real_threads_concurrent_asks_and_correction_cycles(self) -> None:
        pipeline = GridDispatchRagPipeline(config=self.config)
        pipeline.bootstrap_from_sample_dir(SAMPLE_DIR)
        cases = json.loads((SAMPLE_DIR / "device_correction_cases.json").read_text(encoding="utf-8"))
        pipeline.proc_index.seed_procedures(
            [ProcedureVersion.from_dict(item) for item in cases["extra_procedures"]]
        )
        sid = "SESS-THREAD-STRESS"
        pipeline.ask_turn(
            session_id=sid,
            operator_id="OP-DONGCHENG-01",
            substation_id="SUB-35KV-DONGCHENG",
            query="10kV II段母线倒母线前100母联和备自投怎么操作？",
            as_of="2026-12-04T08:00:00Z",
        )

        errors: list[BaseException] = []

        def worker(index: int) -> None:
            queries = [
                "112东城线转检修验电挂接地线顺序？",
                "10kV II段母线倒母线备自投压板怎么操作？",
                "那它的验电和挂接地线顺序呢？",
            ]
            try:
                for k in range(4):
                    pipeline.ask_turn(
                        session_id=sid,
                        operator_id="OP-DONGCHENG-01",
                        substation_id="SUB-35KV-DONGCHENG",
                        query=queries[(index + k) % len(queries)],
                        as_of="2026-12-04T08:10:00Z",
                    )
            except BaseException as exc:  # 线程内收集，主线程断言
                errors.append(exc)

        def coordinator() -> None:
            for _ in range(3):
                correction_id: str | None = None
                try:
                    impact = pipeline.apply_device_correction(
                        {
                            "session_id": sid,
                            "target_turn_no": 1,
                            "old_device_tag": "FEEDER_112",
                            "new_device_tag": "FEEDER_113",
                            "old_surface_text": "112东城线",
                            "new_surface_text": "113城西线",
                            "operator_id": "OP-DONGCHENG-01",
                        }
                    )
                    correction_id = impact["correction"]["correction_id"]
                except DeviceCorrectionError:
                    pass
                if correction_id is not None:
                    try:
                        pipeline.undo_device_correction(correction_id, operator_id="OP-DONGCHENG-01")
                    except BaseException as exc:
                        errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        coord = threading.Thread(target=coordinator)
        for thread in threads:
            thread.start()
        coord.start()
        for thread in threads:
            thread.join(timeout=120)
        coord.join(timeout=120)
        self.assertEqual(errors, [], msg=[repr(e) for e in errors[:3]])

        entries = pipeline.journal.list_entries(session_id=sid)
        self.assertGreaterEqual(len(entries), 1 + 6 * 4)
        view = pipeline.correction_session_view(sid)
        self.assertIn("salvage", view)
        # 所有已落账答复都有文本与状态，台账无损坏。
        self.assertTrue(all(entry.answer_text for entry in entries))

    def test_http_correction_routes_full_flow_and_status_codes(self) -> None:
        httpd = create_server(
            "127.0.0.1", 0, config=self.config, sample_dir=SAMPLE_DIR
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"

            def post(path: str, payload: dict) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            def get(path: str) -> tuple[int, dict]:
                with urllib.request.urlopen(f"{base}{path}", timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            status, routes = get("/routes")
            self.assertEqual(status, 200)
            route_paths = {item["path"] for item in routes["routes"]}
            self.assertIn("/api/sessions/{session_id}/device-corrections", route_paths)
            self.assertIn("/api/device-corrections/{correction_id}/undo", route_paths)
            self.assertIn("/api/sessions/{session_id}/salvage", route_paths)

            sid = "HTTP-CORR-S1"
            status, ask = post(
                "/api/sessions/ask",
                {
                    "session_id": sid,
                    "operator_id": "OP-DONGCHENG-01",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "query": "112东城线转检修，验电和挂接地线顺序有什么硬性要求？",
                    "as_of": "2026-12-04T08:40:00Z",
                },
            )
            self.assertEqual(status, 200, ask)
            self.assertEqual(ask["answer"]["answer_status"], "ANSWERED")
            self.assertIn("FEEDER_112", ask["resolved_query"]["equipment_tags"])

            status, conf = post(
                f"/api/sessions/{sid}/device-confirmations",
                {"device_tags": ["10kV_BUS_II"], "operator_id": "OP-DONGCHENG-01"},
            )
            self.assertEqual(status, 201, conf)
            self.assertEqual(conf["confirmations"][0]["device_tag"], "10kV_BUS_II")

            status, impact = post(
                f"/api/sessions/{sid}/device-corrections",
                {
                    "target_turn_no": 1,
                    "old_device_tag": "FEEDER_112",
                    "new_device_tag": "FEEDER_113",
                    "old_surface_text": "112东城线",
                    "new_surface_text": "113城西线",
                    "operator_id": "OP-DONGCHENG-01",
                    "reason": "HTTP 演练纠错",
                },
            )
            self.assertEqual(status, 201, impact)
            self.assertEqual(impact["correction"]["status"], "APPLIED")
            self.assertGreaterEqual(impact["voided_count"], 1)
            correction_id = impact["correction"]["correction_id"]

            status, view = get(f"/api/sessions/{sid}/corrections")
            self.assertEqual(status, 200)
            self.assertEqual(view["reference_state"]["withdrawn_tags"], ["FEEDER_112"])
            self.assertTrue(view["voids"])

            status, salvage = get(f"/api/sessions/{sid}/salvage")
            self.assertEqual(status, 200)
            self.assertEqual(salvage["withdrawn_tags"], ["FEEDER_112"])

            status, recheck = post(f"/api/sessions/{sid}/voids/recheck", {})
            self.assertEqual(status, 200, recheck)
            self.assertEqual(recheck["failed_count"], 0)

            status, undo = post(f"/api/device-corrections/{correction_id}/undo", {})
            self.assertEqual(status, 200, undo)
            self.assertEqual(undo["correction"]["status"], "UNDONE")
            self.assertGreaterEqual(undo["recheck_passed_count"], 1)

            status, _ = post(f"/api/device-corrections/{correction_id}/undo", {})
            self.assertEqual(status, 400)

            status, missing = post("/api/device-corrections/CORR-NOPE/undo", {})
            self.assertEqual(status, 404, missing)

            status, bad = post(
                f"/api/sessions/{sid}/device-corrections",
                {"target_turn_no": 1, "old_device_tag": "X", "new_device_tag": "X"},
            )
            self.assertEqual(status, 400, bad)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

    def test_cli_demo_correction_exit_zero_and_markers(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir / "cli_corr_data"),
                    "--db-path",
                    str(self.data_dir / "cli_corr.sqlite"),
                    "demo-correction",
                    "--sample-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ledger_preservation"]["identical"])
        self.assertTrue(
            parsed["concurrent_followup_emitted"]["device_reference"]["barrier_recomputed"]
        )
        self.assertGreaterEqual(parsed["undo"]["recheck_passed_count"], 1)
        self.assertEqual(parsed["export_entry_count"], 3)


if __name__ == "__main__":
    unittest.main()
