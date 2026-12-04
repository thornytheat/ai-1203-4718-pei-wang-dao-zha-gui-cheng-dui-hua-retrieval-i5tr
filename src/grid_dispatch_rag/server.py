from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from grid_dispatch_rag.config import RuntimeConfig
from grid_dispatch_rag.device_correction import (
    CorrectionConflictError,
    CorrectionNotFoundError,
    DeviceCorrectionError,
)
from grid_dispatch_rag.pipeline import GridDispatchRagPipeline
from grid_dispatch_rag.procedure_ver_index import (
    EffectiveOverlapError,
    ProcedureValidationError,
    ProcedureVersion,
    StaleProcedureVersionError,
)
from grid_dispatch_rag.substation_acl_store import (
    AclRule,
    AclValidationError,
    StaleAclVersionError,
)

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与世代状态"},
    {"method": "GET", "path": "/routes", "summary": "列出所有已注册 HTTP API 端点"},
    {"method": "GET", "path": "/api/acl/rules", "summary": "查询变电站分级权限规则"},
    {"method": "POST", "path": "/api/acl/rules", "summary": "新增或基于乐观锁更新权限规则"},
    {"method": "POST", "path": "/api/acl/evaluate", "summary": "执行确定性优先级 ACL 权限裁决"},
    {"method": "GET", "path": "/api/procedures", "summary": "查询配网倒闸规程版本列表"},
    {"method": "POST", "path": "/api/procedures", "summary": "登记新规程版本并检测时间窗重叠"},
    {"method": "POST", "path": "/api/procedures/supersede", "summary": "升版规程并作废旧版递增世代"},
    {"method": "POST", "path": "/api/sessions/ask", "summary": "执行多轮倒闸规程对话检索与重检"},
    {"method": "GET", "path": "/api/sessions/{session_id}/audit", "summary": "审计会话历史依据单现行状态"},
    {"method": "GET", "path": "/api/sessions/{session_id}/corrections", "summary": "查询设备纠错、确认、作废覆盖与残存评估视图"},
    {"method": "GET", "path": "/api/sessions/{session_id}/salvage", "summary": "评估历史答复中仍可用于后续追问的残存内容"},
    {"method": "POST", "path": "/api/sessions/{session_id}/device-confirmations", "summary": "登记值班员已核对确认的设备"},
    {"method": "POST", "path": "/api/sessions/{session_id}/device-corrections", "summary": "纠正某轮认错的设备并作废旧指代引证"},
    {"method": "POST", "path": "/api/sessions/{session_id}/voids/recheck", "summary": "对纠错作废引证执行现行性重检"},
    {"method": "POST", "path": "/api/device-corrections/{correction_id}/undo", "summary": "撤销设备纠错并恢复原指代（作废条款仍重检）"},
    {"method": "POST", "path": "/api/journal/export", "summary": "原子导出问答台账 JSON 快照"},
]


class GridDispatchHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: GridDispatchRagPipeline,
    ) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, GridDispatchRequestHandler)


class GridDispatchRequestHandler(BaseHTTPRequestHandler):
    server: GridDispatchHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0"))
        if raw_len <= 0:
            return {}
        raw_bytes = self.rfile.read(raw_len)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        pipe = self.server.pipeline

        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "grid_dispatch_rag",
                    "code_version": pipe.config.code_version,
                    "config_hash": pipe.config.config_hash,
                    "acl_generation": pipe.acl_store.get_generation(),
                    "index_generation": pipe.proc_index.get_generation(),
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
            return

        if path == "/api/acl/rules":
            active_only = query.get("active_only", ["true"])[0].lower() != "false"
            rules = [rule.to_dict() for rule in pipe.acl_store.list_rules(active_only=active_only)]
            self._send_json(
                HTTPStatus.OK,
                {"acl_generation": pipe.acl_store.get_generation(), "rules": rules},
            )
            return

        if path == "/api/procedures":
            substation_id = query.get("substation_id", [None])[0]
            active_only = query.get("active_only", ["true"])[0].lower() != "false"
            versions = [
                item.to_dict()
                for item in pipe.proc_index.list_versions(
                    substation_id=substation_id,
                    active_only=active_only,
                )
            ]
            self._send_json(
                HTTPStatus.OK,
                {"index_generation": pipe.proc_index.get_generation(), "procedures": versions},
            )
            return

        parts = [seg for seg in path.split("/") if seg]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "audit":
            session_id = parts[2]
            self._send_json(HTTPStatus.OK, pipe.audit_session(session_id))
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "corrections":
            self._send_json(HTTPStatus.OK, pipe.correction_session_view(parts[2]))
            return

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "salvage":
            self._send_json(
                HTTPStatus.OK,
                pipe.device_corrections.build_salvage_report(parts[2]).to_dict(),
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到路由: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        pipe = self.server.pipeline
        try:
            body = self._read_json_body()
            if path == "/api/acl/rules":
                if "expected_version" in body:
                    updated = pipe.acl_store.update_rule_optimistic(
                        str(body["rule_id"]),
                        int(body["expected_version"]),
                        priority=body.get("priority"),
                        effect=body.get("effect"),
                        max_clearance=body.get("max_clearance"),
                        active=body.get("active"),
                        note=body.get("note"),
                    )
                    self._send_json(HTTPStatus.OK, {"rule": updated.to_dict()})
                    return
                created = pipe.acl_store.create_rule(AclRule.from_dict(body))
                self._send_json(HTTPStatus.CREATED, {"rule": created.to_dict()})
                return

            if path == "/api/acl/evaluate":
                decision = pipe.acl_store.evaluate_access(
                    operator_id=str(body["operator_id"]),
                    substation_id=str(body["substation_id"]),
                    category=str(body["category"]),
                    requested_clearance=str(body["requested_clearance"]),
                )
                self._send_json(HTTPStatus.OK, decision.to_dict())
                return

            if path == "/api/procedures":
                strict_overlap = bool(body.get("strict_overlap", True))
                proc = ProcedureVersion.from_dict(body)
                stored, conflicts = pipe.proc_index.register_version(proc, strict_overlap=strict_overlap)
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "procedure": stored.to_dict(),
                        "conflicts": [item.to_dict() for item in conflicts],
                    },
                )
                return

            if path == "/api/procedures/supersede":
                new_proc = ProcedureVersion.from_dict(body["new_procedure"])
                published, generation = pipe.proc_index.supersede_and_publish(
                    old_version_label=str(body["old_version_label"]),
                    expected_old_lock_rev=int(body["expected_old_lock_rev"]),
                    new_procedure=new_proc,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"procedure": published.to_dict(), "index_generation": generation},
                )
                return

            if path == "/api/sessions/ask":
                result = pipe.ask_turn(
                    session_id=str(body["session_id"]),
                    operator_id=str(body["operator_id"]),
                    substation_id=str(body["substation_id"]),
                    query=str(body["query"]),
                    as_of=body.get("as_of"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            parts = [seg for seg in path.split("/") if seg]
            if (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "device-corrections"
            ):
                payload = dict(body)
                payload["session_id"] = parts[2]
                self._send_json(HTTPStatus.CREATED, pipe.apply_device_correction(payload))
                return

            if (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "device-confirmations"
            ):
                tags = body.get("device_tags")
                if tags is None:
                    tags = [body["device_tag"]] if body.get("device_tag") else []
                result = pipe.confirm_devices(
                    session_id=parts[2],
                    device_tags=[str(tag) for tag in tags],
                    operator_id=str(body.get("operator_id", "")),
                    turn_no=body.get("turn_no"),
                    surface_by_tag=body.get("surface_texts"),
                )
                self._send_json(HTTPStatus.CREATED, result)
                return

            if (
                len(parts) == 5
                and parts[0] == "api"
                and parts[1] == "sessions"
                and parts[3] == "voids"
                and parts[4] == "recheck"
            ):
                result = pipe.recheck_voided_citations(
                    session_id=parts[2],
                    correction_id=body.get("correction_id"),
                    operator_id=body.get("operator_id"),
                    as_of=body.get("as_of"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if (
                len(parts) == 4
                and parts[0] == "api"
                and parts[1] == "device-corrections"
                and parts[3] == "undo"
            ):
                result = pipe.undo_device_correction(
                    parts[2],
                    undo_reason=str(body.get("undo_reason", "")),
                    operator_id=str(body.get("operator_id", "")),
                    as_of=body.get("as_of"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/journal/export":
                session_id = body.get("session_id")
                filename = str(body.get("filename", "journal_export.json"))
                target = pipe.config.data_dir / Path(filename).name
                manifest = pipe.journal.export_atomic_json(target, session_id=session_id)
                self._send_json(HTTPStatus.OK, manifest.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到路由: {path}"})
        except CorrectionNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc), "correction_id": exc.correction_id})
        except CorrectionConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "session_id": exc.session_id,
                    "expected_generation": exc.expected_generation,
                    "actual_generation": exc.actual_generation,
                },
            )
        except (StaleAclVersionError, StaleProcedureVersionError, EffectiveOverlapError) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except (
            DeviceCorrectionError,
            AclValidationError,
            ProcedureValidationError,
            KeyError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_server(
    host: str,
    port: int,
    *,
    config: RuntimeConfig | None = None,
    sample_dir: str | Path | None = None,
) -> GridDispatchHttpServer:
    pipeline = GridDispatchRagPipeline(config=config)
    if sample_dir is not None and Path(sample_dir).is_dir():
        pipeline.bootstrap_from_sample_dir(sample_dir)
    return GridDispatchHttpServer((host, port), pipeline=pipeline)
