"""Browser driver protocol, Node Playwright NDJSON client, and deterministic FakeBrowserDriver."""

from __future__ import annotations

import json
import subprocess
import threading
import uuid
import zipfile
from pathlib import Path
from typing import Any

from aistudio_bridge.selectors import load_selectors

DRIVER_SCRIPT_PATH = Path(__file__).resolve().parent / "driver" / "pw_driver.mjs"

MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class DriverError(RuntimeError):
    """Structured error returned by a browser driver implementation."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "DRIVER_ERROR",
        auth_state: str = "unknown",
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.error_code = error_code
        self.auth_state = auth_state
        self.details = details or {}


class BrowserDriver:
    """Base interface for Google AI Studio Build Mode browser automation."""

    def browser_status(self) -> dict[str, Any]:
        raise NotImplementedError

    def inspect_dom(self, app_url: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def open_new_session(
        self,
        prompt: str,
        model: str | None = None,
        platform: str | None = None,
        base_url: str = "https://aistudio.google.com/apps",
    ) -> dict[str, Any]:
        raise NotImplementedError

    def attach_session(
        self,
        app_url: str | None = None,
        attach_active_tab: bool = False,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def import_zip(
        self,
        zip_path: str,
        extracted_dir: str,
        app_url: str | None = None,
        prompt: str = "",
        strategy: str = "auto",
        model: str | None = None,
        create_new: bool = False,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def send_message(
        self,
        app_url: str,
        message: str,
        attachments: list[str] | None = None,
        delivery: str = "queue",
    ) -> dict[str, Any]:
        raise NotImplementedError

    def stop_generation(self, app_url: str) -> dict[str, Any]:
        raise NotImplementedError

    def get_progress(self, app_url: str, include_files: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    def export_zip(self, app_url: str, output_path: str) -> dict[str, Any]:
        raise NotImplementedError

    def screenshot(self, app_url: str, output_path: str) -> dict[str, Any]:
        raise NotImplementedError

    def respond_to_prompt(
        self,
        app_url: str,
        *,
        option_label: str | None = None,
        option_index: int | None = None,
        reply: str | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def run_actions(
        self,
        app_url: str,
        actions: list[dict[str, Any]],
        *,
        screenshot_dir: str | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def close(self) -> None:
        return None


class NodePlaywrightDriver(BrowserDriver):
    """Persistent stdio NDJSON RPC client backed by Node.js playwright-core."""

    def __init__(
        self,
        *,
        cdp_url: str = "auto",
        devtools_active_port_path: str | None = None,
        mode: str = "cdp",
        user_data_dir: str | None = None,
        chrome_path: str | None = None,
        headless: bool = False,
        selectors_override: Path | None = None,
        command_timeout_sec: float = 120.0,
        node_bin: str = "node",
    ):
        self.cdp_url = cdp_url
        self.devtools_active_port_path = devtools_active_port_path
        self.mode = mode
        self.user_data_dir = user_data_dir
        self.chrome_path = chrome_path
        self.headless = headless
        self.selectors = load_selectors(selectors_override)
        self.command_timeout_sec = command_timeout_sec
        self.node_bin = node_bin
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if not DRIVER_SCRIPT_PATH.is_file():
            raise DriverError(f"Playwright driver script missing: {DRIVER_SCRIPT_PATH}")

        self._stderr_lines = []
        self._proc = subprocess.Popen(
            [self.node_bin, str(DRIVER_SCRIPT_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        proc = self._proc

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for line in proc.stderr:
                self._stderr_lines.append(line.rstrip())
                if len(self._stderr_lines) > 100:
                    del self._stderr_lines[0]

        self._stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        self._stderr_thread.start()

        init_params = {
            "mode": self.mode,
            "cdp_url": self.cdp_url,
            "devtools_active_port_path": self.devtools_active_port_path or "",
            "user_data_dir": self.user_data_dir,
            "chrome_path": self.chrome_path,
            "headless": self.headless,
            "selectors": self.selectors,
        }
        self._rpc_unlocked("init", init_params, timeout=30.0)
        return self._proc

    def _rpc_unlocked(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None = None,
    ) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise DriverError("Driver subprocess not running")

        req_id = uuid.uuid4().hex[:10]
        payload = json.dumps({"id": req_id, "method": method, "params": params}) + "\n"
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except OSError as exc:
            raise DriverError(f"Failed writing to driver stdin: {exc}") from exc

        result_holder: dict[str, Any] = {}
        err_holder: list[Exception] = []

        def _read_line() -> None:
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline()
                if not line:
                    stderr_tail = " | ".join(self._stderr_lines[-5:])
                    err_holder.append(DriverError(f"Driver closed stdout unexpectedly. {stderr_tail}".strip()))
                    return
                result_holder["raw"] = line
            except Exception as exc:
                err_holder.append(exc)

        wait_sec = timeout if timeout is not None else self.command_timeout_sec
        reader = threading.Thread(target=_read_line, daemon=True)
        reader.start()
        reader.join(timeout=wait_sec)
        if reader.is_alive():
            raise DriverError(f"Driver RPC '{method}' timed out after {wait_sec}s", error_code="DRIVER_TIMEOUT")
        if err_holder:
            raise err_holder[0] if isinstance(err_holder[0], DriverError) else DriverError(str(err_holder[0]))

        raw = result_holder.get("raw", "")
        try:
            resp = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise DriverError(f"Invalid JSON from driver: {raw[:200]}") from exc

        if not resp.get("ok"):
            raise DriverError(
                str(resp.get("error", "Unknown driver error")),
                error_code=str(resp.get("error_code", "DRIVER_ERROR")),
                auth_state=str(resp.get("auth_state", "unknown")),
                details=resp.get("details") if isinstance(resp.get("details"), dict) else {},
            )
        res = resp.get("result")
        return res if isinstance(res, dict) else {"value": res}

    def _call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        with self._lock:
            self._ensure_started()
            return self._rpc_unlocked(method, params, timeout=timeout)

    def browser_status(self) -> dict[str, Any]:
        return self._call("browser_status", {})

    def inspect_dom(self, app_url: str | None = None) -> dict[str, Any]:
        return self._call("inspect_dom", {"app_url": app_url})

    def open_new_session(
        self,
        prompt: str,
        model: str | None = None,
        platform: str | None = None,
        base_url: str = "https://aistudio.google.com/apps",
    ) -> dict[str, Any]:
        return self._call(
            "open_new_session",
            {"prompt": prompt, "model": model, "platform": platform, "base_url": base_url},
        )

    def attach_session(
        self,
        app_url: str | None = None,
        attach_active_tab: bool = False,
    ) -> dict[str, Any]:
        return self._call(
            "attach_session",
            {"app_url": app_url, "attach_active_tab": attach_active_tab},
        )

    def import_zip(
        self,
        zip_path: str,
        extracted_dir: str,
        app_url: str | None = None,
        prompt: str = "",
        strategy: str = "auto",
        model: str | None = None,
        create_new: bool = False,
    ) -> dict[str, Any]:
        return self._call(
            "import_zip",
            {
                "zip_path": zip_path,
                "extracted_dir": extracted_dir,
                "app_url": app_url,
                "prompt": prompt,
                "strategy": strategy,
                "model": model,
                "create_new": create_new,
            },
        )

    def send_message(
        self,
        app_url: str,
        message: str,
        attachments: list[str] | None = None,
        delivery: str = "queue",
    ) -> dict[str, Any]:
        return self._call(
            "send_message",
            {
                "app_url": app_url,
                "message": message,
                "attachments": attachments or [],
                "delivery": delivery,
            },
        )

    def stop_generation(self, app_url: str) -> dict[str, Any]:
        return self._call("stop_generation", {"app_url": app_url})

    def get_progress(self, app_url: str, include_files: bool = False) -> dict[str, Any]:
        return self._call("get_progress", {"app_url": app_url, "include_files": include_files})

    def export_zip(self, app_url: str, output_path: str) -> dict[str, Any]:
        return self._call("export_zip", {"app_url": app_url, "output_path": output_path})

    def screenshot(self, app_url: str, output_path: str) -> dict[str, Any]:
        return self._call("screenshot", {"app_url": app_url, "output_path": output_path})

    def respond_to_prompt(
        self,
        app_url: str,
        *,
        option_label: str | None = None,
        option_index: int | None = None,
        reply: str | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "respond_to_prompt",
            {
                "app_url": app_url,
                "option_label": option_label,
                "option_index": option_index,
                "reply": reply,
                "attachments": attachments or [],
            },
        )

    def run_actions(
        self,
        app_url: str,
        actions: list[dict[str, Any]],
        *,
        screenshot_dir: str | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "run_actions",
            {
                "app_url": app_url,
                "actions": actions,
                "screenshot_dir": screenshot_dir,
            },
        )

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"id": "shutdown", "method": "close", "params": {}}) + "\n")
                    proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)


class FakeBrowserDriver(BrowserDriver):
    """Deterministic in-memory simulator for unit tests and --driver-mode mock."""

    def __init__(self, ticks_per_turn: int = 2):
        self._lock = threading.Lock()
        self.ticks_per_turn = max(1, int(ticks_per_turn))
        self.auth_state = "ok"
        self.composer_enabled_while_generating = False
        self.active_app_url = "https://aistudio.google.com/apps/active-mock-001"
        self.sessions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._ensure_session_state(self.active_app_url, model="neon")

    def _ensure_session_state(self, app_url: str, model: str | None = None) -> dict[str, Any]:
        if app_url not in self.sessions:
            app_id = app_url.rstrip("/").split("/")[-1]
            self.sessions[app_url] = {
                "app_url": app_url,
                "app_id": app_id,
                "page_id": f"page_{app_id}",
                "title": f"Mock App {app_id}",
                "model": model or "neon",
                "platform": "web",
                "messages": [],
                "activity": [],
                "files": ["package.json", "src/App.tsx", "index.html"],
                "console_errors": [],
                "ticks_remaining": 0,
                "stopped_count": 0,
            }
        return self.sessions[app_url]

    def set_auth_wall(self, auth_state: str) -> None:
        with self._lock:
            self.auth_state = auth_state

    def queue_simulated_prompt(self, app_url: str | None, prompt_obj: dict[str, Any]) -> None:
        with self._lock:
            target = app_url or self.active_app_url
            state = self._ensure_session_state(target)
            state.setdefault("simulated_prompts", []).append(dict(prompt_obj))

    def _check_auth_wall(self) -> None:
        if self.auth_state == "needs_human_auth":
            raise DriverError(
                "Google sign-in required in visible Chrome window",
                error_code="NEEDS_HUMAN_AUTH",
                auth_state="needs_human_auth",
            )
        if self.auth_state == "blocked_verification":
            raise DriverError(
                "Verification/CAPTCHA challenge detected; human completion required",
                error_code="BLOCKED_VERIFICATION",
                auth_state="blocked_verification",
            )

    def browser_status(self) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("browser_status", {}))
            tabs = [
                {"page_id": s["page_id"], "url": u, "title": s["title"]}
                for u, s in self.sessions.items()
            ]
            return {
                "connected": True,
                "mode": "mock",
                "auth_state": self.auth_state,
                "tabs": tabs,
                "active_tab": tabs[0] if tabs else None,
            }

    def inspect_dom(self, app_url: str | None = None) -> dict[str, Any]:
        with self._lock:
            target = app_url or self.active_app_url
            self.calls.append(("inspect_dom", {"app_url": target}))
            return {
                "url": target,
                "auth_state": self.auth_state,
                "matched_selectors": {
                    "prompt_input": "textarea[data-testid='prompt-input']",
                    "send_button": "button[data-testid='send-button']",
                    "download_button": "button[data-testid='download-app']",
                },
                "buttons": ["Build", "Stop", "Download app", "Add files"],
                "file_inputs": 1,
            }

    def open_new_session(
        self,
        prompt: str,
        model: str | None = None,
        platform: str | None = None,
        base_url: str = "https://aistudio.google.com/apps",
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("open_new_session", {"prompt": prompt, "model": model, "platform": platform}))
            self._check_auth_wall()
            app_id = f"mock-{uuid.uuid4().hex[:8]}"
            app_url = f"{base_url.rstrip('/')}/{app_id}"
            state = self._ensure_session_state(app_url, model=model or "neon")
            state["platform"] = platform or "web"
            state["messages"].append({"role": "user", "text": prompt})
            state["activity"].append(f"Initialized app {app_id} with model {state['model']}")
            state["ticks_remaining"] = self.ticks_per_turn
            self.active_app_url = app_url
            return {
                "app_url": app_url,
                "app_id": app_id,
                "page_id": state["page_id"],
                "title": state["title"],
                "model": state["model"],
                "platform": state["platform"],
                "auth_state": "ok",
            }

    def attach_session(
        self,
        app_url: str | None = None,
        attach_active_tab: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("attach_session", {"app_url": app_url, "attach_active_tab": attach_active_tab}))
            self._check_auth_wall()
            target = self.active_app_url if attach_active_tab or not app_url else app_url
            state = self._ensure_session_state(target)
            self.active_app_url = target
            return {
                "app_url": target,
                "app_id": state["app_id"],
                "page_id": state["page_id"],
                "title": state["title"],
                "model": state["model"],
                "auth_state": "ok",
            }

    def import_zip(
        self,
        zip_path: str,
        extracted_dir: str,
        app_url: str | None = None,
        prompt: str = "",
        strategy: str = "auto",
        model: str | None = None,
        create_new: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(
                (
                    "import_zip",
                    {
                        "zip_path": zip_path,
                        "extracted_dir": extracted_dir,
                        "app_url": app_url,
                        "prompt": prompt,
                        "strategy": strategy,
                        "create_new": create_new,
                    },
                )
            )
            self._check_auth_wall()
            if create_new or not app_url:
                app_id = f"zip-{uuid.uuid4().hex[:8]}"
                target = f"https://aistudio.google.com/apps/{app_id}"
            else:
                target = app_url
            state = self._ensure_session_state(target, model=model)
            extracted_root = Path(extracted_dir)
            imported_files = (
                sorted(p.relative_to(extracted_root).as_posix() for p in extracted_root.rglob("*") if p.is_file())
                if extracted_root.is_dir()
                else []
            )
            if imported_files:
                state["files"] = imported_files
            effective_strategy = "native_zip" if strategy == "auto" else strategy
            state["activity"].append(f"Imported {len(imported_files)} file(s) via {effective_strategy}")
            if prompt:
                state["messages"].append({"role": "user", "text": prompt})
                state["ticks_remaining"] = self.ticks_per_turn
            self.active_app_url = target
            return {
                "app_url": target,
                "app_id": state["app_id"],
                "page_id": state["page_id"],
                "title": state["title"],
                "strategy_used": effective_strategy,
                "files_uploaded": imported_files,
                "prompt_submitted": bool(prompt),
                "auth_state": "ok",
            }

    def send_message(
        self,
        app_url: str,
        message: str,
        attachments: list[str] | None = None,
        delivery: str = "queue",
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(
                (
                    "send_message",
                    {"app_url": app_url, "message": message, "attachments": attachments or [], "delivery": delivery},
                )
            )
            self._check_auth_wall()
            state = self._ensure_session_state(app_url)
            if delivery == "interrupt" and state["ticks_remaining"] > 0:
                state["stopped_count"] += 1
                state["activity"].append("Interrupted previous turn")
            state["messages"].append({"role": "user", "text": message})
            state["activity"].append(f"Processing message ({delivery}): {message[:48]}")
            state["ticks_remaining"] = self.ticks_per_turn
            return {"ok": True, "app_url": app_url, "delivery": delivery, "attachments_count": len(attachments or [])}

    def stop_generation(self, app_url: str) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("stop_generation", {"app_url": app_url}))
            state = self._ensure_session_state(app_url)
            was_generating = state["ticks_remaining"] > 0
            state["ticks_remaining"] = 0
            state["stopped_count"] += 1
            state["activity"].append("Generation stopped by operator/agent")
            return {"ok": True, "stopped": was_generating}

    def get_progress(self, app_url: str, include_files: bool = False) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("get_progress", {"app_url": app_url, "include_files": include_files}))
            state = self._ensure_session_state(app_url)
            if self.auth_state != "ok":
                return {
                    "app_url": app_url,
                    "auth_state": self.auth_state,
                    "is_generating": False,
                    "composer_enabled": False,
                    "phase": "awaiting_human",
                    "messages": list(state["messages"]),
                    "last_assistant_message": "",
                    "activity": list(state["activity"]),
                    "errors": [],
                    "console_errors": list(state["console_errors"]),
                    "preview_ready": False,
                    "files": list(state["files"]) if include_files else [],
                }
            generating = state["ticks_remaining"] > 0
            if generating:
                state["ticks_remaining"] -= 1
                if state["ticks_remaining"] == 0:
                    last_user = next(
                        (m["text"] for m in reversed(state["messages"]) if m["role"] == "user"),
                        "",
                    )
                    reply = f"Built update for: {last_user[:80]}"
                    state["messages"].append({"role": "assistant", "text": reply})
                    state["activity"].append("Turn complete; preview updated")
                    generating = False
            last_assistant = next(
                (m["text"] for m in reversed(state["messages"]) if m["role"] == "assistant"),
                "",
            )
            pending_list = state.get("simulated_prompts") or []
            pending_prompt = dict(pending_list[0]) if (not generating and pending_list) else None
            return {
                "app_url": app_url,
                "auth_state": "ok",
                "is_generating": generating,
                "composer_enabled": (not generating) or self.composer_enabled_while_generating,
                "phase": "awaiting_input" if pending_prompt else ("generating" if generating else "idle"),
                "messages": list(state["messages"]),
                "last_assistant_message": last_assistant,
                "activity": list(state["activity"]),
                "errors": [],
                "console_errors": list(state["console_errors"]),
                "preview_ready": not generating,
                "files": list(state["files"]) if include_files else [],
                "pending_prompt": pending_prompt,
            }

    def export_zip(self, app_url: str, output_path: str) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("export_zip", {"app_url": app_url, "output_path": output_path}))
            self._check_auth_wall()
            state = self._ensure_session_state(app_url)
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("package.json", json.dumps({"name": state["app_id"], "version": "0.1.0"}, indent=2) + "\n")
                zf.writestr("src/App.tsx", f"export default function App() {{ return <h1>{state['title']}</h1>; }}\n")
                zf.writestr("index.html", "<!doctype html><html><body><div id='root'></div></body></html>\n")
            return {"ok": True, "output_path": str(out.resolve()), "bytes": out.stat().st_size}

    def screenshot(self, app_url: str, output_path: str) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("screenshot", {"app_url": app_url, "output_path": output_path}))
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(MINIMAL_PNG_BYTES)
            return {"ok": True, "output_path": str(out.resolve()), "bytes": len(MINIMAL_PNG_BYTES)}

    def respond_to_prompt(
        self,
        app_url: str,
        *,
        option_label: str | None = None,
        option_index: int | None = None,
        reply: str | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(
                (
                    "respond_to_prompt",
                    {
                        "app_url": app_url,
                        "option_label": option_label,
                        "option_index": option_index,
                        "reply": reply,
                    },
                )
            )
            self._check_auth_wall()
            state = self._ensure_session_state(app_url)
            pending_list = state.get("simulated_prompts") or []
            clicked = option_label
            if pending_list:
                popped = pending_list.pop(0)
                opts = popped.get("options") or []
                if clicked is None and option_index is not None and 0 <= option_index < len(opts):
                    clicked = opts[option_index].get("label")
            if clicked:
                state["activity"].append(f"Selected prompt option: {clicked}")
            if reply:
                state["messages"].append({"role": "user", "text": reply})
                state["activity"].append(f"Replied to prompt: {reply[:48]}")
            state["ticks_remaining"] = self.ticks_per_turn
            return {
                "ok": True,
                "app_url": app_url,
                "clicked_option": clicked,
                "reply_sent": bool(reply),
                "auth_state": "ok",
            }

    def run_actions(
        self,
        app_url: str,
        actions: list[dict[str, Any]],
        *,
        screenshot_dir: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(("run_actions", {"app_url": app_url, "count": len(actions)}))
            self._check_auth_wall()
            state = self._ensure_session_state(app_url)
            extracted: dict[str, Any] = {}
            screenshots: list[str] = []
            for idx, step in enumerate(actions[:50]):
                act = str(step.get("action", ""))
                save_as = step.get("save_as") or f"step_{idx}"
                if act == "extract_text":
                    extracted[save_as] = state["title"]
                elif act == "extract_attr":
                    extracted[save_as] = state["app_url"]
                elif act == "read_file":
                    extracted[save_as] = f"// mock contents of {step.get('filename', 'App.tsx')}\n"
                elif act == "inspect":
                    extracted[save_as] = {"url": state["app_url"], "files": list(state["files"])}
                elif act == "screenshot":
                    base = Path(screenshot_dir) if screenshot_dir else Path.cwd()
                    out = base / f"{step.get('name', f'action-{idx}')}.png"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(MINIMAL_PNG_BYTES)
                    screenshots.append(str(out.resolve()))
                else:
                    state["activity"].append(f"Action executed: {act}")
            return {
                "ok": True,
                "app_url": app_url,
                "steps_executed": min(len(actions), 50),
                "extracted": extracted,
                "screenshots": screenshots,
                "auth_state": "ok",
            }
