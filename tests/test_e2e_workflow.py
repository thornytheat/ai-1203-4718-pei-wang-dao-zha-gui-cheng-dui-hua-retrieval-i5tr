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
from grid_dispatch_rag.pipeline import GridDispatchRagPipeline
from grid_dispatch_rag.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class TestE2EWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.config = load_runtime_config(
            config_dir=CONFIG_DIR,
            data_dir=self.data_dir,
            db_path=self.data_dir / "e2e.sqlite",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normal_multi_turn_and_mid_session_revision_recheck(self) -> None:
        pipeline = GridDispatchRagPipeline(config=self.config)
        report = pipeline.run_normal_demo(SAMPLE_DIR)
        turns = report["turns"]
        self.assertEqual(len(turns), 4)
        # 第 1 轮引用 v2.0
        self.assertEqual(turns[0]["answer"]["answer_status"], "ANSWERED")
        self.assertIn("CL-BUS-101-V2", turns[0]["answer"]["cited_clause_ids"])
        # 第 2 轮完成指代消解
        self.assertTrue(turns[1]["resolved_query"]["coreferences"])
        self.assertEqual(turns[1]["answer"]["answer_status"], "ANSWERED")
        # 第 4 轮在规程升版为 v2.1 后自动失效旧引用并重检出 v2.1 新条款
        self.assertTrue(turns[3]["reap_audit"]["retriggered_recall"])
        self.assertTrue(turns[3]["reap_audit"]["stale_notices"])
        self.assertIn("CL-BUS-101-V21", turns[3]["answer"]["cited_clause_ids"])
        self.assertNotIn("CL-BUS-101-V2", turns[3]["answer"]["cited_clause_ids"])

        # 导出 JSON 快照真实落盘
        export_path = Path(report["export_manifest"]["output_path"])
        self.assertTrue(export_path.is_file())

    def test_dirty_cases_all_guarded(self) -> None:
        pipeline = GridDispatchRagPipeline(config=self.config)
        dirty = pipeline.run_dirty_demo(SAMPLE_DIR)
        self.assertTrue(dirty["overlap_guard"]["rejected"])
        self.assertTrue(dirty["stale_acl_guard"]["rejected"])
        self.assertTrue(dirty["mixed_unicode_alignment"]["all_tokens_aligned"])
        self.assertEqual(dirty["unauthorized_query"]["recall_status"], "NO_AUTHORIZED_CORPUS")
        self.assertEqual(dirty["unauthorized_query"]["answer_status"], "ABSTAIN_UNAUTHORIZED")
        self.assertEqual(dirty["empty_hit_query"]["recall_status"], "EMPTY_HIT")
        self.assertTrue(dirty["ood_query"]["ood_rejected"])
        self.assertEqual(dirty["ood_query"]["answer_status"], "REJECT_OOD")

    def test_cli_demo_normal_and_dirty_exit_zero(self) -> None:
        buf_norm = io.StringIO()
        with redirect_stdout(buf_norm):
            code_norm = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir / "cli_norm"),
                    "demo-normal",
                    "--sample-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(code_norm, 0)
        parsed_norm = json.loads(buf_norm.getvalue())
        self.assertEqual(len(parsed_norm["turns"]), 4)

        buf_dirty = io.StringIO()
        with redirect_stdout(buf_dirty):
            code_dirty = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir / "cli_dirty"),
                    "demo-dirty",
                    "--sample-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(code_dirty, 0)
        parsed_dirty = json.loads(buf_dirty.getvalue())
        self.assertTrue(parsed_dirty["overlap_guard"]["rejected"])

    def test_http_server_healthz_routes_and_ask_flow(self) -> None:
        httpd = create_server(
            "127.0.0.1",
            0,
            config=self.config,
            sample_dir=SAMPLE_DIR,
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertGreaterEqual(health["acl_generation"], 2)

            with urllib.request.urlopen(f"{base}/routes", timeout=5) as resp:
                routes_data = json.loads(resp.read().decode("utf-8"))
            paths = {item["path"] for item in routes_data["routes"]}
            self.assertIn("/healthz", paths)
            self.assertIn("/api/sessions/ask", paths)

            req = urllib.request.Request(
                f"{base}/api/sessions/ask",
                data=json.dumps(
                    {
                        "session_id": "HTTP-S1",
                        "operator_id": "OP-DONGCHENG-01",
                        "substation_id": "SUB-35KV-DONGCHENG",
                        "query": "10kV II段母线倒母线前备自投和100母联断路器怎么操作？",
                        "as_of": "2026-12-03T08:30:00Z",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                ask_out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ask_out["answer"]["answer_status"], "ANSWERED")

            with urllib.request.urlopen(f"{base}/api/sessions/HTTP-S1/audit", timeout=5) as resp:
                audit_out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(audit_out["turn_count"], 1)
            self.assertTrue(audit_out["currency_checks"][0]["is_current"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_http_server_returns_409_on_stale_acl_update(self) -> None:
        httpd = create_server(
            "127.0.0.1",
            0,
            config=self.config,
            sample_dir=SAMPLE_DIR,
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/acl/rules",
                data=json.dumps(
                    {
                        "rule_id": "ACL-001",
                        "expected_version": 99,
                        "priority": 75,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
            ctx.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_cli_ask_and_export_journal(self) -> None:
        db_file = self.data_dir / "cli_ask.sqlite"
        export_file = self.data_dir / "exported_journal.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc1 = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "--db-path",
                    str(db_file),
                    "ask",
                    "--session-id",
                    "CLI-S1",
                    "--operator-id",
                    "OP-DONGCHENG-01",
                    "--substation-id",
                    "SUB-35KV-DONGCHENG",
                    "--query",
                    "112东城线转检修前如何验电挂接地线？",
                    "--as-of",
                    "2026-12-03T08:45:00Z",
                    "--bootstrap-sample-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(rc1, 0)
        ask_json = json.loads(buf.getvalue())
        self.assertEqual(ask_json["answer"]["answer_status"], "ANSWERED")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                [
                    "--config-dir",
                    str(CONFIG_DIR),
                    "--data-dir",
                    str(self.data_dir),
                    "--db-path",
                    str(db_file),
                    "export-journal",
                    "--session-id",
                    "CLI-S1",
                    "--output",
                    str(export_file),
                ]
            )
        self.assertEqual(rc2, 0)
        self.assertTrue(export_file.is_file())
        exp_data = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(exp_data["entry_count"], 1)


if __name__ == "__main__":
    unittest.main()
