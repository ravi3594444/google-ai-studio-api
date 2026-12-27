"""Stdlib-only Python SDK & CLI client for the AI Studio Build Mode Bridge API."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode


class BridgeClientError(RuntimeError):
    def __init__(self, status: int, message: str, payload: Any = None):
        super().__init__(f"Bridge HTTP {status}: {message}")
        self.status = status
        self.payload = payload


def _default_token() -> str:
    env_tok = os.getenv("AISTUDIO_BRIDGE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_path = Path.home() / ".aistudio-bridge" / "token"
    if token_path.is_file():
        return token_path.read_text(encoding="utf-8").strip()
    return ""


class AistudioBridgeClient:
    """Stdlib-only client for Software Factory agents driving AI Studio Build Mode."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8790",
        token: str | None = None,
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = _default_token() if token is None else token
        self.timeout = timeout

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        if query:
            cleaned = {k: v for k, v in query.items() if v is not None}
            if cleaned:
                url = f"{url}?{urlencode(cleaned)}"
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
            except json.JSONDecodeError:
                parsed = {"raw": raw_err}
            raise BridgeClientError(exc.code, str(parsed.get("error", raw_err)), payload=parsed) from exc

    def _request_bytes(self, method: str, path: str) -> bytes:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            raise BridgeClientError(exc.code, raw_err) from exc

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/health")

    def browser_status(self) -> dict[str, Any]:
        return self._request_json("GET", "/v1/browser/status")

    def inspect_dom(self, app_url: str | None = None) -> dict[str, Any]:
        return self._request_json("POST", "/v1/browser/inspect", {"app_url": app_url})

    def list_sessions(self, status: str | None = None) -> dict[str, Any]:
        return self._request_json("GET", "/v1/sessions", query={"status": status})

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/v1/sessions/{session_id}")

    def list_jobs(self, status: str | None = None, session_id: str | None = None) -> dict[str, Any]:
        return self._request_json("GET", "/v1/jobs", query={"status": status, "session_id": session_id})

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/v1/jobs/{job_id}")

    def queue_job(self, **kwargs: Any) -> dict[str, Any]:
        return self._request_json("POST", "/v1/jobs", kwargs)

    def queue_new_session(
        self,
        prompt: str,
        *,
        model: str | None = None,
        platform: str | None = None,
        alias: str | None = None,
        priority: int = 2,
        dedupe_key: str | None = None,
        export_zip: bool = False,
        export_dir: str | None = None,
    ) -> dict[str, Any]:
        return self.queue_job(
            mode="new_session",
            prompt=prompt,
            model=model,
            platform=platform,
            alias=alias,
            priority=priority,
            dedupe_key=dedupe_key,
            export_zip=export_zip,
            export_dir=export_dir,
        )

    def queue_normal_session(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        alias: str | None = None,
        app_url: str | None = None,
        attach_active_tab: bool = False,
        priority: int = 2,
        export_zip: bool = False,
        export_dir: str | None = None,
    ) -> dict[str, Any]:
        return self.queue_job(
            mode="normal_session",
            prompt=prompt,
            session_id=session_id,
            alias=alias,
            app_url=app_url,
            attach_active_tab=attach_active_tab,
            priority=priority,
            export_zip=export_zip,
            export_dir=export_dir,
        )

    def import_zip(
        self,
        *,
        zip_path: str | None = None,
        source_dir: str | None = None,
        session_id: str | None = None,
        app_url: str | None = None,
        prompt: str = "",
        import_strategy: str = "auto",
        export_zip: bool = False,
        export_dir: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "mode": "import_zip",
            "session_id": session_id,
            "app_url": app_url,
            "prompt": prompt,
            "import_strategy": import_strategy,
            "export_zip": export_zip,
            "export_dir": export_dir,
        }
        if zip_path:
            raw = Path(zip_path).read_bytes()
            body["zip_base64"] = base64.b64encode(raw).decode("ascii")
            body["zip_filename"] = Path(zip_path).name
        elif source_dir:
            body["source_dir"] = source_dir
        return self._request_json("POST", "/v1/jobs", body)

    def get_progress(self, session_id: str, include_files: bool = True) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/v1/sessions/{session_id}/progress",
            query={"include_files": "true" if include_files else "false"},
        )

    def inject_message(
        self,
        *,
        message: str,
        session_id: str | None = None,
        job_id: str | None = None,
        delivery: str = "queue",
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        if job_id:
            return self._request_json(
                "POST",
                f"/v1/jobs/{job_id}/inject",
                {"message": message, "delivery": delivery, "wait": wait, "timeout_sec": timeout_sec},
            )
        if session_id:
            return self._request_json(
                "POST",
                f"/v1/sessions/{session_id}/messages",
                {"message": message, "delivery": delivery, "wait": wait, "timeout_sec": timeout_sec},
            )
        raise ValueError("Provide either session_id or job_id")

    def stop_generation(self, session_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/v1/sessions/{session_id}/stop", {})

    def export_zip(
        self,
        session_id: str,
        *,
        output_path: str | None = None,
        extract_to: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/v1/sessions/{session_id}/export-zip",
            {"output_path": output_path, "extract_to": extract_to, "overwrite": overwrite},
        )

    def download_zip(self, session_id: str, output_path: Path) -> Path:
        raw = self._request_bytes("GET", f"/v1/sessions/{session_id}/download-zip")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw)
        return output_path

    def screenshot(self, session_id: str, output_path: Path) -> Path:
        raw = self._request_bytes("GET", f"/v1/sessions/{session_id}/screenshot")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(raw)
        return output_path

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/v1/jobs/{job_id}/cancel", {})

    def resume_job(self, job_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"/v1/jobs/{job_id}/resume", {})

    def get_pending_prompt(self, session_id: str) -> dict[str, Any]:
        return self._request_json("GET", f"/v1/sessions/{session_id}/pending-prompt")

    def respond_prompt(
        self,
        *,
        session_id: str | None = None,
        job_id: str | None = None,
        option_label: str | None = None,
        option_index: int | None = None,
        reply: str | None = None,
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "option_label": option_label,
            "option_index": option_index,
            "reply": reply,
            "wait": wait,
            "timeout_sec": timeout_sec,
        }
        if job_id:
            return self._request_json("POST", f"/v1/jobs/{job_id}/respond", body)
        if session_id:
            return self._request_json("POST", f"/v1/sessions/{session_id}/respond", body)
        raise ValueError("Provide either session_id or job_id")

    def run_actions(self, session_id: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        return self._request_json("POST", f"/v1/sessions/{session_id}/actions", {"actions": actions})

    def save_script(self, name: str, kind: str, content: Any, description: str = "") -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/v1/scripts",
            {"name": name, "kind": kind, "content": content, "description": description},
        )

    def list_scripts(self) -> dict[str, Any]:
        return self._request_json("GET", "/v1/scripts")

    def get_script(self, name: str) -> dict[str, Any]:
        return self._request_json("GET", f"/v1/scripts/{name}")

    def delete_script(self, name: str) -> dict[str, Any]:
        return self._request_json("DELETE", f"/v1/scripts/{name}")

    def run_script(
        self,
        name: str,
        *,
        args: dict[str, Any] | None = None,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/v1/scripts/{name}/run",
            {"args": args or {}, "timeout_sec": timeout_sec},
        )

    def wait_for_job(
        self,
        job_id: str,
        *,
        poll_interval: float = 1.0,
        timeout: float = 300.0,
        stop_on_input: bool = True,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        terminal = {"completed", "failed", "cancelled", "awaiting_human"}
        if stop_on_input:
            terminal.add("awaiting_input")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            resp = self.get_job(job_id)
            job = resp["job"]
            if on_progress is not None:
                on_progress(job)
            if job["status"] in terminal:
                return job
            time.sleep(poll_interval)
        raise TimeoutError(f"Timed out waiting for job '{job_id}' after {timeout}s")

    def collaborate(
        self,
        job_id: str,
        *,
        on_prompt: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        poll_interval: float = 1.0,
        timeout: float = 600.0,
        max_turns: int = 10,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        for _turn in range(max_turns):
            remaining = max(0.5, deadline - time.monotonic())
            job = self.wait_for_job(
                job_id,
                poll_interval=poll_interval,
                timeout=remaining,
                stop_on_input=True,
            )
            if job["status"] != "awaiting_input":
                return job
            pending = job.get("pending_prompt") or {}
            answer = on_prompt(pending, job) or {}
            self.respond_prompt(
                job_id=job_id,
                option_label=answer.get("option_label"),
                option_index=answer.get("option_index"),
                reply=answer.get("reply"),
                wait=False,
            )
        raise TimeoutError(f"Exceeded max collaboration turns ({max_turns}) for job '{job_id}'")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CLI client for Google AI Studio Build Mode Bridge.")
    parser.add_argument("--url", default=os.getenv("AISTUDIO_BRIDGE_URL", "http://127.0.0.1:8790"))
    parser.add_argument("--token", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("browser-status")

    p_inspect = sub.add_parser("inspect")
    p_inspect.add_argument("--app-url", default=None)

    p_ses = sub.add_parser("sessions")
    p_ses.add_argument("--status", default=None)

    p_jobs = sub.add_parser("jobs")
    p_jobs.add_argument("--status", default=None)
    p_jobs.add_argument("--session-id", default=None)

    p_new = sub.add_parser("queue-new")
    p_new.add_argument("--prompt", required=True)
    p_new.add_argument("--model", default="neon")
    p_new.add_argument("--alias", default=None)
    p_new.add_argument("--export-zip", action="store_true")

    p_norm = sub.add_parser("queue-normal")
    p_norm.add_argument("--prompt", required=True)
    p_norm.add_argument("--session-id", default=None)
    p_norm.add_argument("--app-url", default=None)
    p_norm.add_argument("--active-tab", action="store_true")

    p_imp = sub.add_parser("import-zip")
    p_imp.add_argument("--zip-path", default=None)
    p_imp.add_argument("--source-dir", default=None)
    p_imp.add_argument("--session-id", default=None)
    p_imp.add_argument("--app-url", default=None)
    p_imp.add_argument("--prompt", default="")

    p_prog = sub.add_parser("progress")
    p_prog.add_argument("session_id")
    p_prog.add_argument("--watch", action="store_true")

    p_inj = sub.add_parser("inject")
    p_inj.add_argument("--session-id", default=None)
    p_inj.add_argument("--job-id", default=None)
    p_inj.add_argument("--message", required=True)
    p_inj.add_argument("--delivery", default="queue", choices=["queue", "immediate", "interrupt"])

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("session_id")

    p_exp = sub.add_parser("export-zip")
    p_exp.add_argument("session_id")
    p_exp.add_argument("--output-path", default=None)
    p_exp.add_argument("--extract-to", default=None)

    p_res = sub.add_parser("resume")
    p_res.add_argument("job_id")

    p_can = sub.add_parser("cancel")
    p_can.add_argument("job_id")

    p_resp = sub.add_parser("respond")
    p_resp.add_argument("--session-id", default=None)
    p_resp.add_argument("--job-id", default=None)
    p_resp.add_argument("--option-label", default=None)
    p_resp.add_argument("--option-index", type=int, default=None)
    p_resp.add_argument("--reply", default=None)
    p_resp.add_argument("--wait", action="store_true")

    p_act = sub.add_parser("actions")
    p_act.add_argument("session_id")
    p_act.add_argument("--file", required=True, help="JSON file containing actions list")

    p_save_sc = sub.add_parser("save-script")
    p_save_sc.add_argument("--name", required=True)
    p_save_sc.add_argument("--kind", required=True, choices=["playbook", "python"])
    p_save_sc.add_argument("--file", required=True)
    p_save_sc.add_argument("--description", default="")

    sub.add_parser("list-scripts")

    p_run_sc = sub.add_parser("run-script")
    p_run_sc.add_argument("name")
    p_run_sc.add_argument("--args-json", default="{}")

    args = parser.parse_args(argv)
    client = AistudioBridgeClient(base_url=args.url, token=args.token)

    if args.cmd == "health":
        out = client.health()
    elif args.cmd == "browser-status":
        out = client.browser_status()
    elif args.cmd == "inspect":
        out = client.inspect_dom(app_url=args.app_url)
    elif args.cmd == "sessions":
        out = client.list_sessions(status=args.status)
    elif args.cmd == "jobs":
        out = client.list_jobs(status=args.status, session_id=args.session_id)
    elif args.cmd == "queue-new":
        out = client.queue_new_session(args.prompt, model=args.model, alias=args.alias, export_zip=args.export_zip)
    elif args.cmd == "queue-normal":
        out = client.queue_normal_session(
            args.prompt,
            session_id=args.session_id,
            app_url=args.app_url,
            attach_active_tab=args.active_tab,
        )
    elif args.cmd == "import-zip":
        out = client.import_zip(
            zip_path=args.zip_path,
            source_dir=args.source_dir,
            session_id=args.session_id,
            app_url=args.app_url,
            prompt=args.prompt,
        )
    elif args.cmd == "progress":
        if args.watch:
            while True:
                snap = client.get_progress(args.session_id)
                print(json.dumps(snap))
                if not snap.get("is_generating"):
                    return 0
                time.sleep(1.5)
        out = client.get_progress(args.session_id)
    elif args.cmd == "inject":
        out = client.inject_message(
            session_id=args.session_id,
            job_id=args.job_id,
            message=args.message,
            delivery=args.delivery,
        )
    elif args.cmd == "stop":
        out = client.stop_generation(args.session_id)
    elif args.cmd == "export-zip":
        out = client.export_zip(args.session_id, output_path=args.output_path, extract_to=args.extract_to)
    elif args.cmd == "resume":
        out = client.resume_job(args.job_id)
    elif args.cmd == "cancel":
        out = client.cancel_job(args.job_id)
    elif args.cmd == "respond":
        out = client.respond_prompt(
            session_id=args.session_id,
            job_id=args.job_id,
            option_label=args.option_label,
            option_index=args.option_index,
            reply=args.reply,
            wait=args.wait,
        )
    elif args.cmd == "actions":
        raw_actions = json.loads(Path(args.file).read_text(encoding="utf-8"))
        out = client.run_actions(args.session_id, raw_actions if isinstance(raw_actions, list) else raw_actions.get("actions", []))
    elif args.cmd == "save-script":
        raw_content = Path(args.file).read_text(encoding="utf-8")
        out = client.save_script(args.name, args.kind, raw_content, description=args.description)
    elif args.cmd == "list-scripts":
        out = client.list_scripts()
    elif args.cmd == "run-script":
        out = client.run_script(args.name, args=json.loads(args.args_json))
    else:
        parser.error(f"Unknown command: {args.cmd}")
        return 2

    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
