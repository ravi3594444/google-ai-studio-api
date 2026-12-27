"""Safe custom script registry and runner for AI Studio Build Mode Bridge.

Supports:
  - `playbook`: declarative JSON step lists run via BridgeOrchestrator
  - `python`: agent-authored Python scripts run in a bounded subprocess with
    AISTUDIO_BRIDGE_URL, AISTUDIO_BRIDGE_TOKEN, and AISTUDIO_SCRIPT_ARGS env vars
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from aistudio_bridge.store import utc_now_iso

SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9._-]+)\s*\}\}")
REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_template(value: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            key = match.group(1)
            cur: Any = ctx
            for part in key.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
                    cur = cur[int(part)]
                else:
                    return match.group(0)
            return str(cur) if cur is not None else ""

        return TEMPLATE_VAR_RE.sub(_repl, value)
    if isinstance(value, list):
        return [_resolve_template(item, ctx) for item in value]
    if isinstance(value, dict):
        return {k: _resolve_template(v, ctx) for k, v in value.items()}
    return value


class ScriptEngine:
    """Stores and runs agent-written playbooks and Python helper scripts."""

    def __init__(self, scripts_dir: Path, orchestrator: Any):
        self.scripts_dir = Path(scripts_dir)
        self.scripts_dir.mkdir(parents=True, exist_ok=True)
        self.orchestrator = orchestrator

    def _validate_name(self, name: str) -> str:
        clean = (name or "").strip()
        if not SCRIPT_NAME_RE.match(clean) or ".." in clean:
            raise ValueError(f"Invalid script name '{name}'. Use 1-64 chars of [A-Za-z0-9._-].")
        return clean

    def _meta_path(self, name: str) -> Path:
        return self.scripts_dir / f"{name}.meta.json"

    def _body_path(self, name: str, kind: str) -> Path:
        ext = ".py" if kind == "python" else ".json"
        return self.scripts_dir / f"{name}{ext}"

    def save_script(
        self,
        *,
        name: str,
        kind: str,
        content: Any,
        description: str = "",
    ) -> dict[str, Any]:
        clean_name = self._validate_name(name)
        if kind not in {"playbook", "python"}:
            raise ValueError("Script kind must be 'playbook' or 'python'")

        if kind == "playbook":
            if isinstance(content, str):
                parsed = json.loads(content)
            elif isinstance(content, dict):
                parsed = content
            else:
                raise ValueError("Playbook content must be a JSON object or JSON string")
            steps = parsed.get("steps")
            if not isinstance(steps, list) or len(steps) == 0:
                raise ValueError("Playbook must contain a non-empty 'steps' list")
            body_text = json.dumps(parsed, indent=2) + "\n"
        else:
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Python script content must be a non-empty string")
            body_text = content if content.endswith("\n") else content + "\n"

        body_path = self._body_path(clean_name, kind)
        other_ext = ".json" if kind == "python" else ".py"
        (self.scripts_dir / f"{clean_name}{other_ext}").unlink(missing_ok=True)
        body_path.write_text(body_text, encoding="utf-8", newline="\n")

        meta = {
            "name": clean_name,
            "kind": kind,
            "description": description.strip(),
            "path": str(body_path),
            "updated_at": utc_now_iso(),
        }
        self._meta_path(clean_name).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
        return {**meta, "content": body_text if kind == "python" else json.loads(body_text)}

    def get_script(self, name: str) -> dict[str, Any]:
        clean_name = self._validate_name(name)
        meta_path = self._meta_path(clean_name)
        if not meta_path.is_file():
            raise KeyError(f"Script not found: {clean_name}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        body_path = self._body_path(clean_name, meta["kind"])
        raw = body_path.read_text(encoding="utf-8") if body_path.is_file() else ""
        content = raw if meta["kind"] == "python" else (json.loads(raw) if raw else {})
        return {**meta, "content": content}

    def list_scripts(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for meta_path in sorted(self.scripts_dir.glob("*.meta.json")):
            try:
                items.append(json.loads(meta_path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        return items

    def delete_script(self, name: str) -> dict[str, Any]:
        clean_name = self._validate_name(name)
        meta_path = self._meta_path(clean_name)
        if not meta_path.is_file():
            raise KeyError(f"Script not found: {clean_name}")
        meta_path.unlink(missing_ok=True)
        (self.scripts_dir / f"{clean_name}.py").unlink(missing_ok=True)
        (self.scripts_dir / f"{clean_name}.json").unlink(missing_ok=True)
        return {"ok": True, "deleted": clean_name}

    def run_script(
        self,
        name: str,
        *,
        args: dict[str, Any] | None = None,
        bridge_url: str = "",
        bridge_token: str = "",
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        script = self.get_script(name)
        kind = script["kind"]
        run_args = args if isinstance(args, dict) else {}
        bounded_timeout = max(1.0, min(300.0, float(timeout_sec)))

        if kind == "python":
            return self._run_python(
                script=script,
                run_args=run_args,
                bridge_url=bridge_url,
                bridge_token=bridge_token,
                timeout_sec=bounded_timeout,
            )
        return self._run_playbook(script=script, run_args=run_args, timeout_sec=bounded_timeout)

    def _run_python(
        self,
        *,
        script: dict[str, Any],
        run_args: dict[str, Any],
        bridge_url: str,
        bridge_token: str,
        timeout_sec: float,
    ) -> dict[str, Any]:
        script_path = Path(script["path"])
        env = os.environ.copy()
        env["AISTUDIO_BRIDGE_URL"] = bridge_url
        env["AISTUDIO_BRIDGE_TOKEN"] = bridge_token
        env["AISTUDIO_SCRIPT_ARGS"] = json.dumps(run_args)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)

        start = time.monotonic()
        try:
            proc = subprocess.run(
                [sys.executable, str(script_path)],
                cwd=str(self.scripts_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "name": script["name"],
                "kind": "python",
                "error": f"Script timed out after {timeout_sec}s",
                "stdout": (exc.stdout or "")[-4000:] if isinstance(exc.stdout, str) else "",
                "stderr": (exc.stderr or "")[-4000:] if isinstance(exc.stderr, str) else "",
                "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
            }

        stdout = (proc.stdout or "")[-8000:]
        stderr = (proc.stderr or "")[-4000:]
        return {
            "ok": proc.returncode == 0,
            "name": script["name"],
            "kind": "python",
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
        }

    def _run_playbook(
        self,
        *,
        script: dict[str, Any],
        run_args: dict[str, Any],
        timeout_sec: float,
    ) -> dict[str, Any]:
        playbook = script["content"]
        steps = playbook.get("steps", [])
        step_outputs: list[dict[str, Any]] = []
        ctx: dict[str, Any] = {**run_args, "steps": step_outputs}
        start = time.monotonic()
        deadline = start + timeout_sec

        for idx, raw_step in enumerate(steps):
            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "name": script["name"],
                    "kind": "playbook",
                    "error": f"Playbook timed out at step {idx} after {timeout_sec}s",
                    "steps": step_outputs,
                }
            if not isinstance(raw_step, dict):
                return {"ok": False, "name": script["name"], "kind": "playbook", "error": f"Step {idx} must be an object"}

            step = _resolve_template(raw_step, ctx)
            action = str(step.get("action", "")).strip()
            when_kind = step.get("when_prompt_kind")
            if when_kind:
                last_out = step_outputs[-1] if step_outputs else {}
                detected_kind = (last_out.get("pending_prompt") or {}).get("kind")
                if detected_kind != when_kind:
                    step_outputs.append({"index": idx, "action": action, "skipped": True, "reason": "when_prompt_kind_mismatch"})
                    continue

            try:
                out = self._execute_playbook_step(action, step, max(1.0, deadline - time.monotonic()))
            except Exception as exc:
                return {
                    "ok": False,
                    "name": script["name"],
                    "kind": "playbook",
                    "failed_step": idx,
                    "action": action,
                    "error": str(exc),
                    "steps": step_outputs,
                    "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
                }

            step_outputs.append({"index": idx, "action": action, **out})

        return {
            "ok": True,
            "name": script["name"],
            "kind": "playbook",
            "steps": step_outputs,
            "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
        }

    def _execute_playbook_step(self, action: str, step: dict[str, Any], remaining_sec: float) -> dict[str, Any]:
        if action in {"queue_new", "queue_normal", "import_zip"}:
            mode_map = {
                "queue_new": "new_session",
                "queue_normal": "normal_session",
                "import_zip": "import_zip",
            }
            job, deduped = self.orchestrator.queue_job(
                mode=mode_map[action],
                prompt=str(step.get("prompt", "")),
                session_id=step.get("session_id"),
                alias=step.get("alias"),
                app_url=step.get("app_url"),
                attach_active_tab=bool(step.get("attach_active_tab", False)),
                model=step.get("model"),
                platform=step.get("platform"),
                on_prompt=str(step.get("on_prompt", "pause")),
                zip_path=step.get("zip_path"),
                source_dir=step.get("source_dir"),
                import_strategy=str(step.get("import_strategy", "auto")),
                export_zip=bool(step.get("export_zip", False)),
                export_dir=step.get("export_dir"),
            )
            return {
                "job_id": job["job_id"],
                "session_id": job.get("session_id"),
                "deduplicated": deduped,
                "status": job.get("status"),
            }
        if action == "wait_job":
            wait_sec = min(remaining_sec, float(step.get("timeout_sec", remaining_sec)))
            job = self.orchestrator.wait_for_job(
                str(step["job_id"]),
                timeout_sec=wait_sec,
                stop_on_input=bool(step.get("stop_on_input", True)),
            )
            return {
                "job_id": job["job_id"],
                "session_id": job.get("session_id"),
                "app_url": job.get("app_url"),
                "status": job["status"],
                "pending_prompt": job.get("pending_prompt"),
                "result": job.get("result"),
            }
        if action == "respond_prompt":
            res = self.orchestrator.respond_to_prompt(
                session_id=step.get("session_id"),
                job_id=step.get("job_id"),
                option_label=step.get("option_label"),
                option_index=step.get("option_index"),
                reply=step.get("reply"),
                wait=bool(step.get("wait", False)),
                timeout_sec=min(remaining_sec, float(step.get("timeout_sec", remaining_sec))),
            )
            return res
        if action == "inject_message":
            return self.orchestrator.inject_message(
                session_id=step.get("session_id"),
                job_id=step.get("job_id"),
                message=str(step["message"]),
                delivery=str(step.get("delivery", "queue")),
                wait=bool(step.get("wait", False)),
                timeout_sec=min(remaining_sec, float(step.get("timeout_sec", remaining_sec))),
            )
        if action == "run_actions":
            return self.orchestrator.run_session_actions(
                str(step["session_id"]),
                list(step.get("actions", [])),
            )
        if action == "export_zip":
            return self.orchestrator.export_session_zip(
                str(step["session_id"]),
                output_path=step.get("output_path"),
                extract_to=step.get("extract_to"),
                overwrite=bool(step.get("overwrite", False)),
            )
        if action == "screenshot":
            shot = self.orchestrator.capture_screenshot(str(step["session_id"]))
            return {"path": str(shot)}
        raise ValueError(f"Unsupported playbook step action '{action}'")
