"""Loopback HTTP REST + SSE + Streamable HTTP MCP server for AI Studio Build Mode Bridge."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import queue
import re
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from aistudio_bridge.driver_client import BrowserDriver, DriverError, FakeBrowserDriver, NodePlaywrightDriver
from aistudio_bridge.orchestrator import BridgeOrchestrator
from aistudio_bridge.scripts_engine import ScriptEngine
from aistudio_bridge.store import BridgeStore
from aistudio_bridge.zip_utils import ZipSecurityError

DEFAULT_DATA_DIR = Path.home() / ".aistudio-bridge"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

MCP_TOOLS = [
    {
        "name": "aistudio_browser_status",
        "description": "Check Chrome CDP connection, open tabs, and auth state.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "aistudio_inspect_dom",
        "description": "Inspect live Google AI Studio Build Mode DOM and selector matches.",
        "inputSchema": {"type": "object", "properties": {"app_url": {"type": "string"}}},
    },
    {
        "name": "aistudio_list_sessions",
        "description": "List tracked Google AI Studio Build Mode sessions.",
        "inputSchema": {"type": "object", "properties": {"status": {"type": "string"}}},
    },
    {
        "name": "aistudio_queue_work",
        "description": "Queue work into Google AI Studio Build Mode (new_session, normal_session, or import_zip).",
        "inputSchema": {
            "type": "object",
            "required": ["mode"],
            "properties": {
                "mode": {"type": "string", "enum": ["new_session", "normal_session", "import_zip"]},
                "prompt": {"type": "string"},
                "session_id": {"type": "string"},
                "alias": {"type": "string"},
                "app_url": {"type": "string"},
                "attach_active_tab": {"type": "boolean"},
                "model": {"type": "string"},
                "platform": {"type": "string"},
                "priority": {"type": "integer"},
                "dedupe_key": {"type": "string"},
                "zip_path": {"type": "string"},
                "zip_base64": {"type": "string"},
                "source_dir": {"type": "string"},
                "import_strategy": {"type": "string"},
                "export_zip": {"type": "boolean"},
                "export_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "aistudio_import_zip",
        "description": "Import a codebase ZIP or local folder into a new or existing AI Studio Build session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "app_url": {"type": "string"},
                "zip_path": {"type": "string"},
                "zip_base64": {"type": "string"},
                "source_dir": {"type": "string"},
                "prompt": {"type": "string"},
                "import_strategy": {"type": "string"},
                "export_zip": {"type": "boolean"},
            },
        },
    },
    {
        "name": "aistudio_export_zip",
        "description": "Export the current AI Studio Build Mode app project as a ZIP file.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "output_path": {"type": "string"},
                "extract_to": {"type": "string"},
                "overwrite": {"type": "boolean"},
            },
        },
    },
    {
        "name": "aistudio_get_progress",
        "description": "Get live build progress, messages, activity steps, files, and console errors for a session.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "include_files": {"type": "boolean"},
            },
        },
    },
    {
        "name": "aistudio_inject_message",
        "description": "Inject a follow-up or interrupting message into a session or running job.",
        "inputSchema": {
            "type": "object",
            "required": ["message"],
            "properties": {
                "session_id": {"type": "string"},
                "job_id": {"type": "string"},
                "message": {"type": "string"},
                "delivery": {"type": "string", "enum": ["queue", "immediate", "interrupt"]},
                "wait": {"type": "boolean"},
            },
        },
    },
    {
        "name": "aistudio_stop_generation",
        "description": "Stop active generation on an AI Studio Build Mode session.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {"session_id": {"type": "string"}},
        },
    },
    {
        "name": "aistudio_list_jobs",
        "description": "List queued, running, awaiting_human, and completed jobs.",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string"}, "session_id": {"type": "string"}},
        },
    },
    {
        "name": "aistudio_get_job",
        "description": "Fetch full state, progress, and result of a specific job.",
        "inputSchema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "aistudio_resume_job",
        "description": "Resume a job paused in awaiting_human after login or verification completes.",
        "inputSchema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}},
    },
    {
        "name": "aistudio_get_pending_prompt",
        "description": "Inspect any pending clarifying question, dialog, or choice chips on a session.",
        "inputSchema": {"type": "object", "required": ["session_id"], "properties": {"session_id": {"type": "string"}}},
    },
    {
        "name": "aistudio_respond_prompt",
        "description": "Answer an AI Studio Build Mode question, click a dialog button/chip, or send a reply and resume.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "job_id": {"type": "string"},
                "option_label": {"type": "string"},
                "option_index": {"type": "integer"},
                "reply": {"type": "string"},
                "wait": {"type": "boolean"},
            },
        },
    },
    {
        "name": "aistudio_run_actions",
        "description": "Run allowlisted declarative browser actions (click, fill, switch_tab, extract_text, read_file, screenshot).",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "actions"],
            "properties": {
                "session_id": {"type": "string"},
                "actions": {"type": "array", "items": {"type": "object"}},
            },
        },
    },
    {
        "name": "aistudio_save_script",
        "description": "Save a custom agent script (JSON playbook or Python SDK script) to the bridge registry.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "kind", "content"],
            "properties": {
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["playbook", "python"]},
                "content": {},
                "description": {"type": "string"},
            },
        },
    },
    {
        "name": "aistudio_list_scripts",
        "description": "List saved custom playbooks and Python scripts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "aistudio_run_script",
        "description": "Execute a saved custom playbook or Python script against the bridge.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "args": {"type": "object"},
                "timeout_sec": {"type": "number"},
            },
        },
    },
]


def load_or_create_token(data_dir: Path, token_env: str = "AISTUDIO_BRIDGE_TOKEN") -> str:
    env_tok = os.getenv(token_env, "").strip()
    if env_tok:
        return env_tok
    token_path = data_dir / "token"
    data_dir.mkdir(parents=True, exist_ok=True)
    if token_path.is_file():
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    generated = secrets.token_urlsafe(32)
    token_path.write_text(generated + "\n", encoding="utf-8", newline="\n")
    return generated


def _is_loopback_origin(origin: str) -> bool:
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in LOOPBACK_HOSTS


class AistudioBridgeServer:
    """Thread-safe loopback HTTP server exposing REST, SSE, and MCP endpoints."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8790,
        data_dir: Path | None = None,
        driver: BrowserDriver | None = None,
        store: BridgeStore | None = None,
        orchestrator: BridgeOrchestrator | None = None,
        token: str | None = None,
        allow_no_auth: bool = False,
        poll_interval_sec: float = 1.5,
        min_settle_sec: float = 4.0,
        idle_quiescence_sec: float = 5.0,
        job_timeout_sec: float = 1800.0,
    ):
        self.host = host
        self.requested_port = int(port)
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_DIR
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.allow_no_auth = allow_no_auth
        self.token = token if token is not None else ("" if allow_no_auth else load_or_create_token(self.data_dir))

        self.store = store if store is not None else BridgeStore(self.data_dir / "bridge.sqlite3")
        self._owns_store = store is None
        self.driver = driver if driver is not None else FakeBrowserDriver()
        self._owns_driver = driver is None
        self.orchestrator = orchestrator if orchestrator is not None else BridgeOrchestrator(
            self.store,
            self.driver,
            self.data_dir,
            poll_interval_sec=poll_interval_sec,
            min_settle_sec=min_settle_sec,
            idle_quiescence_sec=idle_quiescence_sec,
            job_timeout_sec=job_timeout_sec,
        )
        self._owns_orchestrator = orchestrator is None
        self.scripts = ScriptEngine(self.data_dir / "custom_scripts", self.orchestrator)

        self._httpd: ThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self.requested_port
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        bridge = self

        class BridgeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format: str, *_args: Any) -> None:
                return

            def _send_json(self, payload: Any, status: int = 200) -> None:
                body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_bytes(self, raw: bytes, content_type: str, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> bytes:
                length_raw = self.headers.get("Content-Length", "0")
                try:
                    length = int(length_raw)
                except ValueError:
                    return b""
                if length <= 0:
                    return b""
                return self.rfile.read(length)

            def _read_json(self) -> dict[str, Any]:
                raw = self._read_body()
                if not raw:
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}

            def _check_origin_and_auth(self) -> bool:
                origin = self.headers.get("Origin")
                if origin and not _is_loopback_origin(origin):
                    self._send_json({"ok": False, "error": "CSRF_ORIGIN_REJECTED"}, 403)
                    return False
                if bridge.allow_no_auth:
                    return True
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer "):
                    self._send_json({"ok": False, "error": "UNAUTHORIZED"}, 401)
                    return False
                supplied = auth[7:].strip()
                if not supplied or not hmac.compare_digest(supplied, bridge.token):
                    self._send_json({"ok": False, "error": "UNAUTHORIZED"}, 401)
                    return False
                return True

            def _stream_sse(self, *, job_id: str | None = None, session_id: str | None = None, query: dict[str, list[str]]) -> None:
                since_seq = int((query.get("since_seq") or ["0"])[0] or "0")
                max_events_raw = (query.get("max_events") or ["0"])[0]
                max_events = int(max_events_raw) if max_events_raw.isdigit() else 0
                timeout_sec = float((query.get("timeout_sec") or ["30"])[0] or "30")

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                terminal_types = {"completed", "failed", "cancelled", "human_required"}
                if (query.get("stop_on_prompt") or ["false"])[0].lower() == "true":
                    terminal_types.add("prompt_detected")
                sent = 0
                sub_q = bridge.orchestrator.subscribe(job_id=job_id, session_id=session_id)
                try:
                    backlog = bridge.store.list_events(job_id=job_id, session_id=session_id, since_seq=since_seq, limit=200)
                    for ev in backlog:
                        frame = f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev)}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()
                        sent += 1
                        if max_events and sent >= max_events:
                            return
                        if job_id and ev["event_type"] in terminal_types:
                            return

                    deadline = queue.Full
                    import time
                    end_at = time.monotonic() + max(0.5, min(300.0, timeout_sec))
                    while time.monotonic() < end_at:
                        remaining = max(0.05, min(1.0, end_at - time.monotonic()))
                        try:
                            ev = sub_q.get(timeout=remaining)
                        except queue.Empty:
                            continue
                        if ev.get("event_type") == "_shutdown":
                            return
                        frame = f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev)}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()
                        sent += 1
                        if max_events and sent >= max_events:
                            return
                        if job_id and ev["event_type"] in terminal_types:
                            return
                    _ = deadline
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                finally:
                    bridge.orchestrator.unsubscribe(sub_q)

            def _handle_mcp_tool(self, name: str, args: dict[str, Any]) -> tuple[bool, Any]:
                try:
                    if name == "aistudio_browser_status":
                        return True, bridge.driver.browser_status()
                    if name == "aistudio_inspect_dom":
                        return True, bridge.driver.inspect_dom(args.get("app_url"))
                    if name == "aistudio_list_sessions":
                        return True, {"sessions": bridge.store.list_sessions(status=args.get("status"))}
                    if name == "aistudio_queue_work":
                        job, deduped = bridge.orchestrator.queue_job(**args)
                        return True, {"ok": True, "deduplicated": deduped, "job": job}
                    if name == "aistudio_import_zip":
                        job, deduped = bridge.orchestrator.queue_job(mode="import_zip", **args)
                        return True, {"ok": True, "deduplicated": deduped, "job": job}
                    if name == "aistudio_export_zip":
                        return True, bridge.orchestrator.export_session_zip(
                            args["session_id"],
                            output_path=args.get("output_path"),
                            extract_to=args.get("extract_to"),
                            overwrite=bool(args.get("overwrite", False)),
                        )
                    if name == "aistudio_get_progress":
                        return True, bridge.orchestrator.get_session_progress(
                            args["session_id"],
                            include_files=bool(args.get("include_files", False)),
                        )
                    if name == "aistudio_inject_message":
                        return True, bridge.orchestrator.inject_message(
                            session_id=args.get("session_id"),
                            job_id=args.get("job_id"),
                            message=str(args.get("message", "")),
                            delivery=str(args.get("delivery", "queue")),
                            wait=bool(args.get("wait", False)),
                        )
                    if name == "aistudio_stop_generation":
                        ses = bridge.store.get_session(str(args["session_id"]))
                        if not ses or not ses.get("app_url"):
                            return False, {"error": "SESSION_OR_APP_URL_NOT_FOUND"}
                        return True, bridge.driver.stop_generation(ses["app_url"])
                    if name == "aistudio_list_jobs":
                        return True, {
                            "jobs": bridge.store.list_jobs(
                                status=args.get("status"),
                                session_id=args.get("session_id"),
                            )
                        }
                    if name == "aistudio_get_job":
                        job = bridge.store.get_job(str(args["job_id"]))
                        return (True, {"job": job}) if job else (False, {"error": "JOB_NOT_FOUND"})
                    if name == "aistudio_resume_job":
                        return True, {"job": bridge.orchestrator.resume_job(str(args["job_id"]))}
                    if name == "aistudio_get_pending_prompt":
                        prog = bridge.orchestrator.get_session_progress(str(args["session_id"]), include_files=False)
                        return True, {"session_id": prog["session_id"], "pending_prompt": prog.get("pending_prompt")}
                    if name == "aistudio_respond_prompt":
                        return True, bridge.orchestrator.respond_to_prompt(
                            session_id=args.get("session_id"),
                            job_id=args.get("job_id"),
                            option_label=args.get("option_label"),
                            option_index=args.get("option_index"),
                            reply=args.get("reply"),
                            wait=bool(args.get("wait", False)),
                        )
                    if name == "aistudio_run_actions":
                        return True, bridge.orchestrator.run_session_actions(
                            str(args["session_id"]),
                            list(args.get("actions", [])),
                        )
                    if name == "aistudio_save_script":
                        return True, {
                            "ok": True,
                            "script": bridge.scripts.save_script(
                                name=str(args["name"]),
                                kind=str(args["kind"]),
                                content=args["content"],
                                description=str(args.get("description", "")),
                            ),
                        }
                    if name == "aistudio_list_scripts":
                        return True, {"ok": True, "scripts": bridge.scripts.list_scripts()}
                    if name == "aistudio_run_script":
                        return True, bridge.scripts.run_script(
                            str(args["name"]),
                            args=args.get("args") if isinstance(args.get("args"), dict) else {},
                            bridge_url=bridge.base_url,
                            bridge_token=bridge.token,
                            timeout_sec=float(args.get("timeout_sec", 120.0)),
                        )
                    return False, {"error": f"UNKNOWN_TOOL: {name}"}
                except Exception as exc:
                    return False, {"error": str(exc)}

            def _handle_mcp(self) -> None:
                try:
                    msg = self._read_json()
                except json.JSONDecodeError:
                    self._send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
                    return
                rpc_method = str(msg.get("method", ""))
                rpc_id = msg.get("id")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

                if rpc_method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if rpc_method == "initialize":
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "aistudio-build-bridge", "version": "0.1.0"},
                            },
                        }
                    )
                    return
                if rpc_method == "ping":
                    self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {}})
                    return
                if rpc_method == "tools/list":
                    self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": MCP_TOOLS}})
                    return
                if rpc_method == "tools/call":
                    tool_name = str(params.get("name", ""))
                    tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                    ok, payload = self._handle_mcp_tool(tool_name, tool_args)
                    self._send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "isError": not ok,
                                "content": [{"type": "text", "text": json.dumps(payload)}],
                            },
                        }
                    )
                    return
                self._send_json(
                    {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"Method not found: {rpc_method}"}}
                )

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)

                if path == "/health":
                    self._send_json(
                        {
                            "ok": True,
                            "service": "aistudio-build-bridge",
                            "counts": bridge.store.summary_counts(),
                        }
                    )
                    return

                if not self._check_origin_and_auth():
                    return

                try:
                    if path == "/v1/browser/status":
                        self._send_json({"ok": True, **bridge.driver.browser_status()})
                        return
                    if path == "/v1/sessions":
                        status = (query.get("status") or [None])[0]
                        self._send_json({"ok": True, "sessions": bridge.store.list_sessions(status=status)})
                        return
                    if path == "/v1/jobs":
                        status = (query.get("status") or [None])[0]
                        sid = (query.get("session_id") or [None])[0]
                        self._send_json({"ok": True, "jobs": bridge.store.list_jobs(status=status, session_id=sid)})
                        return
                    if path == "/v1/scripts":
                        self._send_json({"ok": True, "scripts": bridge.scripts.list_scripts()})
                        return

                    m = re.fullmatch(r"/v1/scripts/([A-Za-z0-9._-]+)", path)
                    if m:
                        self._send_json({"ok": True, "script": bridge.scripts.get_script(m.group(1))})
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)", path)
                    if m:
                        ses = bridge.store.get_session(m.group(1))
                        if not ses:
                            self._send_json({"ok": False, "error": "SESSION_NOT_FOUND"}, 404)
                            return
                        messages = bridge.store.list_messages(session_id=ses["session_id"])
                        jobs = bridge.store.list_jobs(session_id=ses["session_id"])
                        self._send_json({"ok": True, "session": ses, "messages": messages, "jobs": jobs})
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/pending-prompt", path)
                    if m:
                        prog = bridge.orchestrator.get_session_progress(m.group(1), include_files=False)
                        self._send_json({"ok": True, "session_id": prog["session_id"], "pending_prompt": prog.get("pending_prompt")})
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/progress", path)
                    if m:
                        include_files = (query.get("include_files") or ["true"])[0].lower() != "false"
                        self._send_json(
                            {"ok": True, **bridge.orchestrator.get_session_progress(m.group(1), include_files=include_files)}
                        )
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/events", path)
                    if m:
                        ses = bridge.store.get_session(m.group(1))
                        if not ses:
                            self._send_json({"ok": False, "error": "SESSION_NOT_FOUND"}, 404)
                            return
                        self._stream_sse(session_id=ses["session_id"], query=query)
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/screenshot", path)
                    if m:
                        shot_path = bridge.orchestrator.capture_screenshot(m.group(1))
                        self._send_bytes(shot_path.read_bytes(), "image/png")
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/download-zip", path)
                    if m:
                        ses = bridge.store.get_session(m.group(1))
                        if not ses:
                            self._send_json({"ok": False, "error": "SESSION_NOT_FOUND"}, 404)
                            return
                        zp = ses.get("last_export_zip_path")
                        if not zp or not Path(zp).is_file():
                            self._send_json({"ok": False, "error": "NO_EXPORTED_ZIP"}, 404)
                            return
                        p = Path(zp)
                        self._send_bytes(
                            p.read_bytes(),
                            "application/zip",
                            extra_headers={
                                "Content-Disposition": f'attachment; filename="{p.name}"',
                                "X-Zip-SHA256": str(ses.get("last_export_sha256", "")),
                            },
                        )
                        return

                    m = re.fullmatch(r"/v1/jobs/([A-Za-z0-9._-]+)", path)
                    if m:
                        job = bridge.store.get_job(m.group(1))
                        if not job:
                            self._send_json({"ok": False, "error": "JOB_NOT_FOUND"}, 404)
                            return
                        events = bridge.store.list_events(job_id=job["job_id"], limit=100)
                        messages = bridge.store.list_messages(job_id=job["job_id"])
                        self._send_json({"ok": True, "job": job, "messages": messages, "events": events})
                        return

                    m = re.fullmatch(r"/v1/jobs/([A-Za-z0-9._-]+)/events", path)
                    if m:
                        job = bridge.store.get_job(m.group(1))
                        if not job:
                            self._send_json({"ok": False, "error": "JOB_NOT_FOUND"}, 404)
                            return
                        self._stream_sse(job_id=job["job_id"], query=query)
                        return

                    self._send_json({"ok": False, "error": "NOT_FOUND", "path": path}, 404)
                except KeyError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                except DriverError as exc:
                    self._send_json({"ok": False, "error": str(exc), "error_code": exc.error_code, "auth_state": exc.auth_state}, 502)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path

                if not self._check_origin_and_auth():
                    return

                try:
                    if path == "/mcp":
                        self._handle_mcp()
                        return

                    if path == "/v1/browser/inspect":
                        body = self._read_json()
                        self._send_json({"ok": True, **bridge.driver.inspect_dom(body.get("app_url"))})
                        return

                    if path == "/v1/uploads/zip":
                        ctype = (self.headers.get("Content-Type") or "").lower()
                        if "application/zip" in ctype or "application/octet-stream" in ctype:
                            raw = self._read_body()
                            filename = self.headers.get("X-Filename", "upload.zip")
                            meta = bridge.orchestrator.save_uploaded_zip(raw, filename=filename)
                        else:
                            body = self._read_json()
                            meta = bridge.orchestrator.save_base64_zip(
                                str(body.get("zip_base64", "")),
                                filename=str(body.get("filename", "upload.zip")),
                            )
                        self._send_json({"ok": True, "zip": meta}, 201)
                        return

                    if path == "/v1/sessions":
                        body = self._read_json()
                        ses = bridge.orchestrator.resolve_or_create_session(
                            alias=body.get("alias"),
                            app_url=body.get("app_url"),
                            model=body.get("model"),
                            platform=body.get("platform"),
                        )
                        self._send_json({"ok": True, "session": ses}, 201)
                        return

                    if path == "/v1/jobs":
                        body = self._read_json()
                        job, deduped = bridge.orchestrator.queue_job(
                            mode=str(body.get("mode", "")),
                            prompt=str(body.get("prompt", "")),
                            session_id=body.get("session_id"),
                            alias=body.get("alias"),
                            app_url=body.get("app_url"),
                            attach_active_tab=bool(body.get("attach_active_tab", False)),
                            model=body.get("model"),
                            platform=body.get("platform"),
                            priority=int(body.get("priority", 2)),
                            dedupe_key=body.get("dedupe_key"),
                            zip_path=body.get("zip_path"),
                            zip_base64=body.get("zip_base64"),
                            zip_filename=str(body.get("zip_filename", "upload.zip")),
                            source_dir=body.get("source_dir"),
                            import_strategy=str(body.get("import_strategy", "auto")),
                            on_prompt=str(body.get("on_prompt", "pause")),
                            export_zip=bool(body.get("export_zip", False)),
                            export_dir=body.get("export_dir"),
                            metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
                        )
                        self._send_json({"ok": True, "deduplicated": deduped, "job": job}, 200 if deduped else 201)
                        return

                    if path == "/v1/scripts":
                        body = self._read_json()
                        saved = bridge.scripts.save_script(
                            name=str(body.get("name", "")),
                            kind=str(body.get("kind", "")),
                            content=body.get("content"),
                            description=str(body.get("description", "")),
                        )
                        self._send_json({"ok": True, "script": saved}, 201)
                        return

                    m = re.fullmatch(r"/v1/scripts/([A-Za-z0-9._-]+)/run", path)
                    if m:
                        body = self._read_json()
                        res = bridge.scripts.run_script(
                            m.group(1),
                            args=body.get("args") if isinstance(body.get("args"), dict) else {},
                            bridge_url=bridge.base_url,
                            bridge_token=bridge.token,
                            timeout_sec=float(body.get("timeout_sec", 120.0)),
                        )
                        self._send_json(res, 200 if res.get("ok") else 500)
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/respond", path)
                    if m:
                        body = self._read_json()
                        res = bridge.orchestrator.respond_to_prompt(
                            session_id=m.group(1),
                            option_label=body.get("option_label"),
                            option_index=body.get("option_index"),
                            reply=body.get("reply"),
                            attachments=body.get("attachments") if isinstance(body.get("attachments"), list) else None,
                            wait=bool(body.get("wait", False)),
                            timeout_sec=float(body.get("timeout_sec", 120.0)),
                        )
                        self._send_json(res, 200)
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/actions", path)
                    if m:
                        body = self._read_json()
                        res = bridge.orchestrator.run_session_actions(
                            m.group(1),
                            list(body.get("actions", [])),
                        )
                        self._send_json(res, 200)
                        return

                    m = re.fullmatch(r"/v1/jobs/([A-Za-z0-9._-]+)/respond", path)
                    if m:
                        body = self._read_json()
                        res = bridge.orchestrator.respond_to_prompt(
                            job_id=m.group(1),
                            option_label=body.get("option_label"),
                            option_index=body.get("option_index"),
                            reply=body.get("reply"),
                            attachments=body.get("attachments") if isinstance(body.get("attachments"), list) else None,
                            wait=bool(body.get("wait", False)),
                            timeout_sec=float(body.get("timeout_sec", 120.0)),
                        )
                        self._send_json(res, 200)
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/messages", path)
                    if m:
                        body = self._read_json()
                        res = bridge.orchestrator.inject_message(
                            session_id=m.group(1),
                            message=str(body.get("message", "")),
                            delivery=str(body.get("delivery", "queue")),
                            attachments=body.get("attachments") if isinstance(body.get("attachments"), list) else None,
                            wait=bool(body.get("wait", False)),
                            timeout_sec=float(body.get("timeout_sec", 120.0)),
                        )
                        self._send_json(res, 202 if not res.get("wait") else 200)
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/stop", path)
                    if m:
                        ses = bridge.store.get_session(m.group(1))
                        if not ses or not ses.get("app_url"):
                            self._send_json({"ok": False, "error": "SESSION_OR_APP_URL_NOT_FOUND"}, 404)
                            return
                        self._send_json({"ok": True, **bridge.driver.stop_generation(ses["app_url"])})
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/import-zip", path)
                    if m:
                        ctype = (self.headers.get("Content-Type") or "").lower()
                        if "application/zip" in ctype or "application/octet-stream" in ctype:
                            raw = self._read_body()
                            meta = bridge.orchestrator.save_uploaded_zip(raw, filename=self.headers.get("X-Filename", "import.zip"))
                            job, deduped = bridge.orchestrator.queue_job(
                                mode="import_zip",
                                session_id=m.group(1),
                                zip_path=meta["path"],
                                prompt=self.headers.get("X-Prompt", ""),
                                import_strategy=self.headers.get("X-Import-Strategy", "auto"),
                            )
                        else:
                            body = self._read_json()
                            job, deduped = bridge.orchestrator.queue_job(
                                mode="import_zip",
                                session_id=m.group(1),
                                prompt=str(body.get("prompt", "")),
                                zip_path=body.get("zip_path"),
                                zip_base64=body.get("zip_base64"),
                                zip_filename=str(body.get("zip_filename", "import.zip")),
                                source_dir=body.get("source_dir"),
                                import_strategy=str(body.get("import_strategy", "auto")),
                                export_zip=bool(body.get("export_zip", False)),
                                export_dir=body.get("export_dir"),
                            )
                        self._send_json({"ok": True, "deduplicated": deduped, "job": job}, 200 if deduped else 201)
                        return

                    m = re.fullmatch(r"/v1/sessions/([A-Za-z0-9._-]+)/export-zip", path)
                    if m:
                        body = self._read_json()
                        res = bridge.orchestrator.export_session_zip(
                            m.group(1),
                            output_path=body.get("output_path"),
                            extract_to=body.get("extract_to"),
                            overwrite=bool(body.get("overwrite", False)),
                        )
                        self._send_json(res)
                        return

                    m = re.fullmatch(r"/v1/jobs/([A-Za-z0-9._-]+)/inject", path)
                    if m:
                        body = self._read_json()
                        res = bridge.orchestrator.inject_message(
                            job_id=m.group(1),
                            message=str(body.get("message", "")),
                            delivery=str(body.get("delivery", "queue")),
                            attachments=body.get("attachments") if isinstance(body.get("attachments"), list) else None,
                            wait=bool(body.get("wait", False)),
                            timeout_sec=float(body.get("timeout_sec", 120.0)),
                        )
                        self._send_json(res, 202)
                        return

                    m = re.fullmatch(r"/v1/jobs/([A-Za-z0-9._-]+)/cancel", path)
                    if m:
                        self._send_json({"ok": True, "job": bridge.orchestrator.cancel_job(m.group(1))})
                        return

                    m = re.fullmatch(r"/v1/jobs/([A-Za-z0-9._-]+)/resume", path)
                    if m:
                        self._send_json({"ok": True, "job": bridge.orchestrator.resume_job(m.group(1))})
                        return

                    self._send_json({"ok": False, "error": "NOT_FOUND", "path": path}, 404)
                except KeyError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                except (ValueError, ZipSecurityError, json.JSONDecodeError) as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except DriverError as exc:
                    self._send_json({"ok": False, "error": str(exc), "error_code": exc.error_code, "auth_state": exc.auth_state}, 502)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)

            def do_DELETE(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                if not self._check_origin_and_auth():
                    return
                try:
                    m = re.fullmatch(r"/v1/scripts/([A-Za-z0-9._-]+)", path)
                    if m:
                        self._send_json(bridge.scripts.delete_script(m.group(1)))
                        return
                    self._send_json({"ok": False, "error": "NOT_FOUND", "path": path}, 404)
                except KeyError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 404)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)

        return BridgeHandler

    def start(self) -> None:
        if self._httpd is not None:
            return
        self.orchestrator.start()
        self._httpd = ThreadingHTTPServer((self.host, self.requested_port), self._build_handler())
        self._server_thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="aistudio-http",
            daemon=True,
        )
        self._server_thread.start()

    def stop(self) -> None:
        if self._owns_orchestrator:
            self.orchestrator.stop()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._server_thread is not None:
            self._server_thread.join(timeout=3.0)
            self._server_thread = None
        if self._owns_driver:
            self.driver.close()
        if self._owns_store:
            self.store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Google AI Studio Build Mode Bridge API Server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default loopback 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8790, help="Bind port (default 8790)")
    parser.add_argument("--driver-mode", default="cdp", choices=["cdp", "persistent", "mock"], help="Browser driver mode")
    parser.add_argument(
        "--cdp-url",
        default="auto",
        help="CDP URL or 'auto' to auto-connect to Chrome 144+ chrome://inspect/#remote-debugging or port 9222",
    )
    parser.add_argument("--user-data-dir", default=str(Path.home() / "chrome_debug_profile"), help="Chrome profile dir for persistent mode")
    parser.add_argument("--chrome-path", default=r"C:\Program Files\Google\Chrome\Application\chrome.exe", help="Path to Chrome executable")
    parser.add_argument("--headless", action="store_true", help="Launch persistent Chrome headless")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="State directory for SQLite DB, token, uploads, exports")
    parser.add_argument("--selectors-file", default="", help="Optional selectors override JSON file")
    parser.add_argument("--token-env", default="AISTUDIO_BRIDGE_TOKEN", help="Env var holding bearer token")
    parser.add_argument("--allow-no-auth", action="store_true", help="Disable bearer auth (local dev/tests only)")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir)
    if args.driver_mode == "mock":
        driver: BrowserDriver = FakeBrowserDriver()
    else:
        driver = NodePlaywrightDriver(
            cdp_url=args.cdp_url,
            mode=args.driver_mode,
            user_data_dir=args.user_data_dir,
            chrome_path=args.chrome_path,
            headless=args.headless,
            selectors_override=Path(args.selectors_file) if args.selectors_file else None,
        )

    token = "" if args.allow_no_auth else load_or_create_token(data_dir, token_env=args.token_env)
    server = AistudioBridgeServer(
        host=args.host,
        port=args.port,
        data_dir=data_dir,
        driver=driver,
        token=token,
        allow_no_auth=args.allow_no_auth,
    )
    server.start()
    print(f"[aistudio-bridge] listening on {server.base_url} | driver={args.driver_mode} | data_dir={data_dir}")
    if not args.allow_no_auth:
        print(f"[aistudio-bridge] token file: {data_dir / 'token'} (or set {args.token_env})")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        print("\n[aistudio-bridge] shutting down...")
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
