"""Background job orchestrator, message injector, and SSE event hub."""

from __future__ import annotations

import base64
import binascii
import queue
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any

SAFE_AUTO_APPROVE_RE = re.compile(
    r"\b(approve|proceed|continue|start building|apply|accept|auto-fix|fix with ai|fix error|confirm|yes)\b",
    re.IGNORECASE,
)
UNSAFE_AUTO_APPROVE_RE = re.compile(
    r"\b(delete|remove|billing|purchase|pay|drop|destroy|revoke|reset)\b",
    re.IGNORECASE,
)

from aistudio_bridge.driver_client import BrowserDriver, DriverError
from aistudio_bridge.store import BridgeStore, new_id, utc_now_iso
from aistudio_bridge.zip_utils import (
    MAX_ZIP_BYTES,
    ZipSecurityError,
    pack_directory_to_zip,
    safe_extract_zip,
    sha256_file,
    validate_zip_file,
)


class BridgeOrchestrator:
    """Executes queued AI Studio Build Mode jobs serially with live monitoring."""

    def __init__(
        self,
        store: BridgeStore,
        driver: BrowserDriver,
        data_dir: Path,
        *,
        base_url: str = "https://aistudio.google.com/apps",
        poll_interval_sec: float = 1.5,
        min_settle_sec: float = 4.0,
        idle_quiescence_sec: float = 5.0,
        job_timeout_sec: float = 1800.0,
    ):
        self.store = store
        self.driver = driver
        self.data_dir = Path(data_dir)
        self.uploads_dir = self.data_dir / "uploads"
        self.staged_dir = self.data_dir / "staged"
        self.exports_dir = self.data_dir / "exports"
        self.screenshots_dir = self.data_dir / "screenshots"
        for d in (self.uploads_dir, self.staged_dir, self.exports_dir, self.screenshots_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.base_url = base_url
        self.poll_interval_sec = float(poll_interval_sec)
        self.min_settle_sec = float(min_settle_sec)
        self.idle_quiescence_sec = float(idle_quiescence_sec)
        self.job_timeout_sec = float(job_timeout_sec)

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

        self._cancel_lock = threading.Lock()
        self._cancel_requested: set[str] = set()

        self._subs_lock = threading.Lock()
        self._subscribers: list[tuple[queue.Queue[dict[str, Any]], str | None, str | None]] = []

    def start(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._worker_loop, name="aistudio-orchestrator", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=5.0)
            self._worker_thread = None
        # Wake any blocked SSE subscribers so HTTP server shutdown returns promptly.
        with self._subs_lock:
            for sub_q, _jid, _sid in list(self._subscribers):
                try:
                    sub_q.put_nowait({"event_type": "_shutdown", "payload": {}})
                except queue.Full:
                    pass

    def subscribe(
        self,
        *,
        job_id: str | None = None,
        session_id: str | None = None,
    ) -> queue.Queue[dict[str, Any]]:
        sub_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._subs_lock:
            self._subscribers.append((sub_q, job_id, session_id))
        return sub_q

    def unsubscribe(self, sub_q: queue.Queue[dict[str, Any]]) -> None:
        with self._subs_lock:
            self._subscribers = [item for item in self._subscribers if item[0] is not sub_q]

    def publish(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        session_id: str | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        event = self.store.append_event(event_type, payload, session_id=session_id, job_id=job_id)
        with self._subs_lock:
            targets = list(self._subscribers)
        for sub_q, filter_jid, filter_sid in targets:
            if filter_jid and event.get("job_id") != filter_jid:
                continue
            if filter_sid and event.get("session_id") != filter_sid:
                continue
            try:
                sub_q.put_nowait(event)
            except queue.Full:
                pass
        return event

    def save_uploaded_zip(self, raw_bytes: bytes, filename: str = "upload.zip") -> dict[str, Any]:
        if not raw_bytes:
            raise ZipSecurityError("Uploaded ZIP body is empty")
        if len(raw_bytes) > MAX_ZIP_BYTES:
            raise ZipSecurityError(f"Uploaded ZIP ({len(raw_bytes)} bytes) exceeds max limit ({MAX_ZIP_BYTES} bytes)")
        safe_stem = "".join(c if c.isalnum() or c in "._-" else "-" for c in Path(filename).stem)[:40] or "upload"
        dest = self.uploads_dir / f"{new_id('zip')}-{safe_stem}.zip"
        dest.write_bytes(raw_bytes)
        try:
            meta = validate_zip_file(dest)
        except ZipSecurityError:
            dest.unlink(missing_ok=True)
            raise
        return meta

    def save_base64_zip(self, encoded: str, filename: str = "upload.zip") -> dict[str, Any]:
        if "," in encoded and encoded.lstrip().startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ZipSecurityError(f"Invalid base64 ZIP payload: {exc}") from exc
        return self.save_uploaded_zip(raw, filename=filename)

    def resolve_or_create_session(
        self,
        *,
        session_id: str | None = None,
        alias: str | None = None,
        app_url: str | None = None,
        model: str | None = None,
        platform: str | None = None,
    ) -> dict[str, Any]:
        for candidate in (session_id, alias, app_url):
            if candidate:
                found = self.store.get_session(candidate)
                if found:
                    return found
        app_id = app_url.rstrip("/").split("/")[-1] if app_url and "/apps/" in app_url else None
        return self.store.create_session(
            alias=alias,
            app_url=app_url,
            app_id=app_id,
            model=model,
            platform=platform,
            status="idle",
            auth_state="unknown",
        )

    def queue_job(
        self,
        *,
        mode: str,
        prompt: str = "",
        session_id: str | None = None,
        alias: str | None = None,
        app_url: str | None = None,
        attach_active_tab: bool = False,
        model: str | None = None,
        platform: str | None = None,
        priority: int = 2,
        dedupe_key: str | None = None,
        zip_path: str | None = None,
        zip_base64: str | None = None,
        zip_filename: str = "upload.zip",
        source_dir: str | None = None,
        import_strategy: str = "auto",
        on_prompt: str = "pause",
        export_zip: bool = False,
        export_dir: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if mode not in {"new_session", "normal_session", "import_zip"}:
            raise ValueError(f"Unsupported job mode '{mode}'. Allowed: new_session, normal_session, import_zip")
        if on_prompt not in {"pause", "auto_approve", "ignore"}:
            raise ValueError(f"Unsupported on_prompt '{on_prompt}'. Allowed: pause, auto_approve, ignore")
        if mode == "new_session" and not prompt.strip():
            raise ValueError("prompt is required for mode='new_session'")
        if mode == "normal_session" and not prompt.strip():
            raise ValueError("prompt is required for mode='normal_session'")

        resolved_zip_path = zip_path
        if mode == "import_zip":
            if zip_base64:
                meta = self.save_base64_zip(zip_base64, filename=zip_filename)
                resolved_zip_path = meta["path"]
            elif resolved_zip_path:
                validate_zip_file(Path(resolved_zip_path))
            elif source_dir:
                src = Path(source_dir)
                if not src.is_dir():
                    raise ZipSecurityError(f"source_dir does not exist: {source_dir}")
            else:
                raise ValueError("import_zip requires zip_path, zip_base64, or source_dir")

        session: dict[str, Any] | None = None
        if mode == "new_session":
            session = self.store.create_session(
                alias=alias,
                model=model,
                platform=platform,
                status="idle",
                auth_state="unknown",
            )
        elif session_id or alias or app_url:
            session = self.resolve_or_create_session(
                session_id=session_id,
                alias=alias,
                app_url=app_url,
                model=model,
                platform=platform,
            )
        elif mode == "import_zip":
            session = self.store.create_session(
                alias=alias,
                model=model,
                platform=platform,
                status="idle",
                auth_state="unknown",
            )

        job, deduplicated = self.store.create_job(
            mode=mode,
            prompt=prompt,
            session_id=session["session_id"] if session else None,
            priority=priority,
            dedupe_key=dedupe_key,
            model=model,
            platform=platform,
            app_url=app_url or (session.get("app_url") if session else None),
            attach_active_tab=attach_active_tab,
            zip_path=resolved_zip_path,
            source_dir=source_dir,
            import_strategy=import_strategy,
            on_prompt=on_prompt,
            export_zip=export_zip,
            export_dir=export_dir,
            metadata=metadata,
        )
        if not deduplicated:
            self.publish(
                "job_queued",
                {"job_id": job["job_id"], "mode": mode, "priority": priority},
                session_id=job.get("session_id"),
                job_id=job["job_id"],
            )
            self._wake_event.set()
        return job, deduplicated

    def inject_message(
        self,
        *,
        session_id: str | None = None,
        job_id: str | None = None,
        message: str,
        delivery: str = "queue",
        attachments: list[str] | None = None,
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        if not message.strip():
            raise ValueError("message must be non-empty")
        if delivery not in {"queue", "immediate", "interrupt"}:
            raise ValueError(f"Unsupported delivery '{delivery}'. Allowed: queue, immediate, interrupt")

        target_session: dict[str, Any] | None = None
        active_job: dict[str, Any] | None = None

        if job_id:
            active_job = self.store.get_job(job_id)
            if not active_job:
                raise KeyError(f"Job not found: {job_id}")
            if active_job.get("session_id"):
                target_session = self.store.get_session(active_job["session_id"])
        elif session_id:
            target_session = self.store.get_session(session_id)
            if not target_session:
                raise KeyError(f"Session not found: {session_id}")
            active_job = self.store.get_active_job_for_session(target_session["session_id"])

        if not target_session:
            raise KeyError("Could not resolve target session for message injection")

        sid = target_session["session_id"]
        if active_job and active_job["status"] == "running":
            msg = self.store.add_message(
                session_id=sid,
                job_id=active_job["job_id"],
                direction="inject",
                delivery=delivery,
                content=message,
                attachments=attachments,
                status="queued",
            )
            self.publish(
                "message_injected",
                {
                    "message_id": msg["message_id"],
                    "delivery": delivery,
                    "content_preview": message[:120],
                    "mode": "attached_to_running_job",
                },
                session_id=sid,
                job_id=active_job["job_id"],
            )
            self._wake_event.set()
            result: dict[str, Any] = {
                "ok": True,
                "message": msg,
                "session_id": sid,
                "job_id": active_job["job_id"],
                "created_followup_job": False,
            }
            if wait:
                result["job"] = self.wait_for_job(active_job["job_id"], timeout_sec=timeout_sec)
            return result

        # Session is idle: schedule a normal_session follow-up job cleanly.
        followup_job, _ = self.queue_job(
            mode="normal_session",
            prompt=message,
            session_id=sid,
            app_url=target_session.get("app_url"),
            priority=1,
            metadata={"injected": True, "delivery": delivery},
        )
        msg = self.store.add_message(
            session_id=sid,
            job_id=followup_job["job_id"],
            direction="inject",
            delivery=delivery,
            content=message,
            attachments=attachments,
            status="queued",
        )
        self.publish(
            "message_injected",
            {
                "message_id": msg["message_id"],
                "delivery": delivery,
                "content_preview": message[:120],
                "mode": "created_followup_job",
                "followup_job_id": followup_job["job_id"],
            },
            session_id=sid,
            job_id=followup_job["job_id"],
        )
        result = {
            "ok": True,
            "message": msg,
            "session_id": sid,
            "job_id": followup_job["job_id"],
            "created_followup_job": True,
        }
        if wait:
            result["job"] = self.wait_for_job(followup_job["job_id"], timeout_sec=timeout_sec)
        return result

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(f"Job not found: {job_id}")
        if job["status"] in {"completed", "failed", "cancelled"}:
            return job
        if job["status"] in {"queued", "awaiting_human"}:
            updated = self.store.update_job(job_id, status="cancelled", finished_at=utc_now_iso())
            if job.get("session_id"):
                self.store.update_session(job["session_id"], status="idle")
            self.publish("cancelled", {"job_id": job_id}, session_id=job.get("session_id"), job_id=job_id)
            return updated or job
        with self._cancel_lock:
            self._cancel_requested.add(job_id)
        self._wake_event.set()
        return self.store.get_job(job_id) or job

    def resume_job(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(f"Job not found: {job_id}")
        if job["status"] != "awaiting_human":
            raise ValueError(f"Job '{job_id}' is in status '{job['status']}', expected 'awaiting_human'")
        updated = self.store.update_job(job_id, status="queued", error=None)
        if job.get("session_id"):
            self.store.update_session(job["session_id"], status="idle", auth_state="unknown")
        self.publish("job_resumed", {"job_id": job_id}, session_id=job.get("session_id"), job_id=job_id)
        self._wake_event.set()
        return updated or job

    def wait_for_job(
        self,
        job_id: str,
        timeout_sec: float = 120.0,
        poll_sec: float = 0.05,
        stop_on_input: bool = True,
    ) -> dict[str, Any]:
        terminal = {"completed", "failed", "cancelled", "awaiting_human"}
        if stop_on_input:
            terminal.add("awaiting_input")
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            job = self.store.get_job(job_id)
            if not job:
                raise KeyError(f"Job not found: {job_id}")
            if job["status"] in terminal:
                return job
            time.sleep(poll_sec)
        raise TimeoutError(f"Timed out waiting for job '{job_id}' after {timeout_sec}s")

    def respond_to_prompt(
        self,
        *,
        session_id: str | None = None,
        job_id: str | None = None,
        option_label: str | None = None,
        option_index: int | None = None,
        reply: str | None = None,
        attachments: list[str] | None = None,
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        target_job: dict[str, Any] | None = None
        target_session: dict[str, Any] | None = None

        if job_id:
            target_job = self.store.get_job(job_id)
            if not target_job:
                raise KeyError(f"Job not found: {job_id}")
            if target_job.get("session_id"):
                target_session = self.store.get_session(target_job["session_id"])
        elif session_id:
            target_session = self.store.get_session(session_id)
            if not target_session:
                raise KeyError(f"Session not found: {session_id}")
            waiting_jobs = self.store.list_jobs(status="awaiting_input", session_id=target_session["session_id"], limit=1)
            if waiting_jobs:
                target_job = waiting_jobs[0]

        if not target_session:
            raise KeyError("Could not resolve target session for prompt response")
        app_url = target_session.get("app_url") or (target_job.get("app_url") if target_job else None)
        if not app_url:
            raise ValueError(f"Session '{target_session['session_id']}' does not have an active app_url")

        driver_res = self.driver.respond_to_prompt(
            app_url,
            option_label=option_label,
            option_index=option_index,
            reply=reply,
            attachments=attachments,
        )

        sid = target_session["session_id"]
        pending = (target_job.get("pending_prompt") if target_job else None) or target_session.get("pending_prompt")
        answered_id = pending.get("prompt_id") if isinstance(pending, dict) else None
        msg_text = reply if reply else f"[option] {driver_res.get('clicked_option') or option_label or option_index}"
        self.store.add_message(
            session_id=sid,
            job_id=target_job["job_id"] if target_job else None,
            direction="inject",
            delivery="queue",
            content=msg_text,
            attachments=attachments,
            status="sent",
        )
        self.store.update_session(sid, pending_prompt=None, status="running" if target_job else "idle")

        resumed_job_id: str | None = None
        if target_job and target_job["status"] == "awaiting_input":
            answered = list(target_job.get("answered_prompts") or [])
            if answered_id and answered_id not in answered:
                answered.append(answered_id)
            meta = dict(target_job.get("metadata") or {})
            meta["_resume_monitor_only"] = True
            self.store.update_job(
                target_job["job_id"],
                status="queued",
                pending_prompt=None,
                answered_prompts=answered,
                metadata=meta,
                error=None,
            )
            resumed_job_id = target_job["job_id"]
            self._wake_event.set()

        self.publish(
            "prompt_answered",
            {
                "prompt_id": answered_id,
                "clicked_option": driver_res.get("clicked_option"),
                "reply_sent": driver_res.get("reply_sent"),
                "resumed_job_id": resumed_job_id,
            },
            session_id=sid,
            job_id=resumed_job_id or (target_job["job_id"] if target_job else None),
        )

        out: dict[str, Any] = {
            "ok": True,
            "session_id": sid,
            "job_id": resumed_job_id or (target_job["job_id"] if target_job else None),
            "resumed": bool(resumed_job_id),
            **driver_res,
        }
        if wait and resumed_job_id:
            out["job"] = self.wait_for_job(resumed_job_id, timeout_sec=timeout_sec, stop_on_input=True)
        return out

    def run_session_actions(self, session_id: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        app_url = session.get("app_url")
        if not app_url:
            raise ValueError(f"Session '{session_id}' does not have an active app_url")
        res = self.driver.run_actions(app_url, actions, screenshot_dir=str(self.screenshots_dir))
        self.publish(
            "actions_completed",
            {"steps_executed": res.get("steps_executed", 0), "extracted_keys": sorted((res.get("extracted") or {}).keys())},
            session_id=session["session_id"],
        )
        return res

    def export_session_zip(
        self,
        session_id: str,
        *,
        output_path: str | None = None,
        extract_to: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        app_url = session.get("app_url")
        if not app_url:
            raise ValueError(f"Session '{session_id}' does not have an active app_url")
        dest = (
            Path(output_path)
            if output_path
            else self.exports_dir / f"{session['session_id']}-{new_id('exp')}.zip"
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.driver.export_zip(app_url, str(dest))
        meta = validate_zip_file(dest)
        self.store.update_session(
            session["session_id"],
            last_export_zip_path=meta["path"],
            last_export_sha256=meta["sha256"],
        )
        payload: dict[str, Any] = {"ok": True, "session_id": session["session_id"], "zip": meta}
        if extract_to:
            payload["extracted"] = safe_extract_zip(dest, Path(extract_to), overwrite=overwrite)
        self.publish("zip_exported", payload, session_id=session["session_id"])
        return payload

    def capture_screenshot(self, session_id: str) -> Path:
        session = self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        app_url = session.get("app_url")
        if not app_url:
            raise ValueError(f"Session '{session_id}' does not have an active app_url")
        out = self.screenshots_dir / f"{session['session_id']}.png"
        self.driver.screenshot(app_url, str(out))
        return out

    def get_session_progress(self, session_id: str, *, include_files: bool = False) -> dict[str, Any]:
        session = self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        app_url = session.get("app_url")
        if not app_url:
            return {
                "session_id": session["session_id"],
                "status": session["status"],
                "auth_state": session["auth_state"],
                "app_url": None,
                "phase": session["status"],
                "is_generating": False,
                "messages": self.store.list_messages(session_id=session["session_id"]),
                "activity": [],
                "console_errors": [],
                "files": [],
            }
        progress = self.driver.get_progress(app_url, include_files=include_files)
        self.store.update_session(
            session["session_id"],
            last_progress=progress,
            auth_state=progress.get("auth_state", session["auth_state"]),
        )
        return {
            "session_id": session["session_id"],
            "status": session["status"],
            **progress,
        }

    def _is_cancel_requested(self, job_id: str) -> bool:
        with self._cancel_lock:
            return job_id in self._cancel_requested

    def _clear_cancel(self, job_id: str) -> None:
        with self._cancel_lock:
            self._cancel_requested.discard(job_id)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            job = self.store.claim_next_queued_job()
            if job is None:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue
            try:
                self._execute_job(job)
            except Exception as exc:
                self._handle_job_exception(job, exc)
            finally:
                self._clear_cancel(job["job_id"])

    def _handle_job_exception(self, job: dict[str, Any], exc: Exception) -> None:
        job_id = job["job_id"]
        sid = job.get("session_id")
        if isinstance(exc, DriverError) and exc.auth_state in {"needs_human_auth", "blocked_verification"}:
            self.store.update_job(job_id, status="awaiting_human", error=str(exc))
            if sid:
                self.store.update_session(sid, status="awaiting_human", auth_state=exc.auth_state)
            self.publish(
                "human_required",
                {
                    "job_id": job_id,
                    "error_code": exc.error_code,
                    "auth_state": exc.auth_state,
                    "message": str(exc),
                },
                session_id=sid,
                job_id=job_id,
            )
            return

        self.store.update_job(job_id, status="failed", error=str(exc), finished_at=utc_now_iso())
        if sid:
            self.store.update_session(sid, status="error")
        self.publish(
            "failed",
            {"job_id": job_id, "error": str(exc)},
            session_id=sid,
            job_id=job_id,
        )

    def _execute_job(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        mode = job["mode"]
        sid = job.get("session_id")

        self.publish("job_started", {"job_id": job_id, "mode": mode}, session_id=sid, job_id=job_id)

        if self._is_cancel_requested(job_id):
            self.store.update_job(job_id, status="cancelled", finished_at=utc_now_iso())
            if sid:
                self.store.update_session(sid, status="idle")
            self.publish("cancelled", {"job_id": job_id}, session_id=sid, job_id=job_id)
            return

        app_url: str | None = job.get("app_url")
        import_result: dict[str, Any] | None = None
        should_monitor = True
        meta = dict(job.get("metadata") or {})
        resume_monitor_only = bool(meta.pop("_resume_monitor_only", False)) and bool(app_url) and bool(sid)
        if resume_monitor_only:
            self.store.update_job(job_id, metadata=meta)
            assert sid is not None
            self.store.update_session(sid, status="running", pending_prompt=None)
        elif mode == "new_session":
            if not sid:
                ses = self.store.create_session(model=job.get("model"), platform=job.get("platform"), status="running")
                sid = ses["session_id"]
                self.store.update_job(job_id, session_id=sid)
            else:
                self.store.update_session(sid, status="running")
            res = self.driver.open_new_session(
                prompt=job["prompt"],
                model=job.get("model"),
                platform=job.get("platform"),
                base_url=self.base_url,
            )
            app_url = res["app_url"]
            self.store.update_session(
                sid,
                app_url=app_url,
                app_id=res.get("app_id"),
                page_id=res.get("page_id"),
                title=res.get("title", ""),
                model=res.get("model") or job.get("model"),
                platform=res.get("platform") or job.get("platform"),
                status="running",
                auth_state=res.get("auth_state", "ok"),
            )
            self.store.update_job(job_id, app_url=app_url)
            self.store.add_message(
                session_id=sid,
                job_id=job_id,
                direction="initial",
                delivery="queue",
                content=job["prompt"],
                status="sent",
            )
            self.publish(
                "session_ready",
                {"session_id": sid, "app_url": app_url, "app_id": res.get("app_id")},
                session_id=sid,
                job_id=job_id,
            )

        elif mode == "normal_session":
            attach_info = self.driver.attach_session(
                app_url=app_url,
                attach_active_tab=bool(job.get("attach_active_tab")),
            )
            app_url = attach_info["app_url"]
            if not sid:
                ses = self.resolve_or_create_session(app_url=app_url, model=attach_info.get("model"))
                sid = ses["session_id"]
                self.store.update_job(job_id, session_id=sid)
            self.store.update_session(
                sid,
                app_url=app_url,
                app_id=attach_info.get("app_id"),
                page_id=attach_info.get("page_id"),
                title=attach_info.get("title", ""),
                status="running",
                auth_state=attach_info.get("auth_state", "ok"),
            )
            self.store.update_job(job_id, app_url=app_url)
            self.driver.send_message(app_url, job["prompt"], delivery="queue")
            # Mark any pre-created followup message for this job as sent.
            for m in self.store.list_messages(job_id=job_id, status="queued"):
                if m["content"] == job["prompt"]:
                    self.store.update_message(m["message_id"], status="sent", sent_at=utc_now_iso())
                    break
            self.publish(
                "message_sent",
                {"app_url": app_url, "content_preview": job["prompt"][:120]},
                session_id=sid,
                job_id=job_id,
            )

        elif mode == "import_zip":
            if not sid:
                ses = self.store.create_session(model=job.get("model"), platform=job.get("platform"), status="running")
                sid = ses["session_id"]
                self.store.update_job(job_id, session_id=sid)
            else:
                self.store.update_session(sid, status="running")

            zip_path_str = job.get("zip_path")
            if not zip_path_str and job.get("source_dir"):
                packed_out = self.uploads_dir / f"{job_id}-source.zip"
                pack_directory_to_zip(Path(job["source_dir"]), packed_out)
                zip_path_str = str(packed_out)
                self.store.update_job(job_id, zip_path=zip_path_str)

            if not zip_path_str:
                raise ZipSecurityError("No zip_path or source_dir available for import_zip job")

            stage_target = self.staged_dir / job_id
            if stage_target.exists():
                shutil.rmtree(stage_target, ignore_errors=True)
            safe_extract_zip(Path(zip_path_str), stage_target, overwrite=True)

            create_new = not bool(app_url)
            import_result = self.driver.import_zip(
                zip_path=str(Path(zip_path_str).resolve()),
                extracted_dir=str(stage_target.resolve()),
                app_url=app_url,
                prompt=job.get("prompt", ""),
                strategy=job.get("import_strategy", "auto"),
                model=job.get("model"),
                create_new=create_new,
            )
            app_url = import_result["app_url"]
            self.store.update_session(
                sid,
                app_url=app_url,
                app_id=import_result.get("app_id"),
                page_id=import_result.get("page_id"),
                title=import_result.get("title", ""),
                status="running",
                auth_state=import_result.get("auth_state", "ok"),
            )
            self.store.update_job(job_id, app_url=app_url)
            self.publish(
                "zip_imported",
                {
                    "app_url": app_url,
                    "strategy_used": import_result.get("strategy_used"),
                    "files_count": len(import_result.get("files_uploaded", [])),
                },
                session_id=sid,
                job_id=job_id,
            )
            should_monitor = bool(import_result.get("prompt_submitted")) or bool(job.get("prompt", "").strip())

        if not app_url or not sid:
            raise RuntimeError("Failed to establish session app_url")

        last_progress: dict[str, Any] | None = None
        if should_monitor:
            status_out, last_progress = self._monitor_session_turn(job_id=job_id, session_id=sid, app_url=app_url)
            if status_out in {"awaiting_human", "awaiting_input", "cancelled"}:
                return

        export_info: dict[str, Any] | None = None
        if job.get("export_zip"):
            export_path = self.exports_dir / f"{job_id}.zip"
            self.driver.export_zip(app_url, str(export_path))
            zip_meta = validate_zip_file(export_path)
            export_info = {"zip": zip_meta, "sha256": sha256_file(export_path)}
            if job.get("export_dir"):
                export_info["extracted"] = safe_extract_zip(
                    export_path,
                    Path(job["export_dir"]),
                    overwrite=True,
                )
            self.store.update_session(
                sid,
                last_export_zip_path=zip_meta["path"],
                last_export_sha256=zip_meta["sha256"],
            )
            self.publish("zip_exported", export_info, session_id=sid, job_id=job_id)

        result_payload: dict[str, Any] = {
            "session_id": sid,
            "app_url": app_url,
            "mode": mode,
            "import": import_result,
            "export": export_info,
            "last_assistant_message": (last_progress or {}).get("last_assistant_message", ""),
            "files": (last_progress or {}).get("files", []),
        }
        self.store.update_job(
            job_id,
            status="completed",
            progress=last_progress,
            result=result_payload,
            finished_at=utc_now_iso(),
        )
        self.store.update_session(sid, status="idle", last_progress=last_progress)
        self.publish("completed", result_payload, session_id=sid, job_id=job_id)

    def _monitor_session_turn(
        self,
        *,
        job_id: str,
        session_id: str,
        app_url: str,
    ) -> tuple[str, dict[str, Any]]:
        turn_start = time.monotonic()
        deadline = turn_start + self.job_timeout_sec
        saw_activity = False
        idle_since: float | None = None
        last_fingerprint: tuple[str, int] | None = None
        last_progress: dict[str, Any] = {}

        while not self._stop_event.is_set() and time.monotonic() < deadline:
            if self._is_cancel_requested(job_id):
                self.driver.stop_generation(app_url)
                self.store.update_job(job_id, status="cancelled", finished_at=utc_now_iso())
                self.store.update_session(session_id, status="idle")
                self.publish("cancelled", {"job_id": job_id}, session_id=session_id, job_id=job_id)
                return "cancelled", last_progress

            # Priority 1: Interrupt messages stop current turn immediately and steer.
            interrupt_msg = self.store.pop_next_pending_message(session_id, deliveries=("interrupt",))
            if interrupt_msg is not None:
                self.driver.stop_generation(app_url)
                self.driver.send_message(
                    app_url,
                    interrupt_msg["content"],
                    attachments=interrupt_msg.get("attachments", []),
                    delivery="interrupt",
                )
                self.store.update_message(interrupt_msg["message_id"], status="sent", sent_at=utc_now_iso())
                self.publish(
                    "message_sent",
                    {
                        "message_id": interrupt_msg["message_id"],
                        "delivery": "interrupt",
                        "content_preview": interrupt_msg["content"][:120],
                    },
                    session_id=session_id,
                    job_id=job_id,
                )
                turn_start = time.monotonic()
                saw_activity = True
                idle_since = None
                last_fingerprint = None
                continue

            progress = self.driver.get_progress(app_url, include_files=True)
            last_progress = progress
            self.store.update_job(job_id, progress=progress)
            self.store.update_session(
                session_id,
                last_progress=progress,
                auth_state=progress.get("auth_state", "ok"),
            )
            self.publish(
                "progress",
                {
                    "phase": progress.get("phase"),
                    "is_generating": progress.get("is_generating"),
                    "composer_enabled": progress.get("composer_enabled"),
                    "activity_count": len(progress.get("activity", [])),
                    "last_assistant_preview": str(progress.get("last_assistant_message", ""))[:160],
                },
                session_id=session_id,
                job_id=job_id,
            )

            auth_state = progress.get("auth_state", "ok")
            if auth_state in {"needs_human_auth", "blocked_verification"}:
                msg = f"Paused fail-closed due to {auth_state}; complete login/verification in Chrome and resume job."
                self.store.update_job(job_id, status="awaiting_human", error=msg)
                self.store.update_session(session_id, status="awaiting_human", auth_state=auth_state)
                self.publish(
                    "human_required",
                    {"job_id": job_id, "auth_state": auth_state, "message": msg},
                    session_id=session_id,
                    job_id=job_id,
                )
                return "awaiting_human", progress

            pending_prompt = progress.get("pending_prompt")
            if isinstance(pending_prompt, dict) and pending_prompt.get("detected"):
                prompt_id = str(pending_prompt.get("prompt_id") or "")
                cur_job = self.store.get_job(job_id) or {}
                answered = list(cur_job.get("answered_prompts") or [])
                on_prompt = str(cur_job.get("on_prompt") or "pause")
                if prompt_id and prompt_id not in answered and on_prompt != "ignore":
                    kind = str(pending_prompt.get("kind") or "")
                    options = pending_prompt.get("options") or []
                    if on_prompt == "auto_approve" and kind in {"confirmation_dialog", "error_fix_prompt"}:
                        chosen_label: str | None = None
                        for opt in options:
                            lbl = str(opt.get("label") or "")
                            if SAFE_AUTO_APPROVE_RE.search(lbl) and not UNSAFE_AUTO_APPROVE_RE.search(lbl):
                                chosen_label = lbl
                                break
                        if chosen_label:
                            self.driver.respond_to_prompt(app_url, option_label=chosen_label)
                            answered.append(prompt_id)
                            self.store.update_job(job_id, answered_prompts=answered, pending_prompt=None)
                            self.store.update_session(session_id, pending_prompt=None)
                            self.publish(
                                "prompt_auto_answered",
                                {"prompt_id": prompt_id, "kind": kind, "clicked_option": chosen_label},
                                session_id=session_id,
                                job_id=job_id,
                            )
                            turn_start = time.monotonic()
                            saw_activity = True
                            idle_since = None
                            last_fingerprint = None
                            continue

                    self.store.update_job(
                        job_id,
                        status="awaiting_input",
                        pending_prompt=pending_prompt,
                        progress=progress,
                    )
                    self.store.update_session(
                        session_id,
                        status="awaiting_input",
                        pending_prompt=pending_prompt,
                        last_progress=progress,
                    )
                    self.publish(
                        "prompt_detected",
                        {"job_id": job_id, "pending_prompt": pending_prompt},
                        session_id=session_id,
                        job_id=job_id,
                    )
                    return "awaiting_input", progress

            # Priority 2: Immediate messages send while composer is enabled.
            if progress.get("composer_enabled"):
                imm_msg = self.store.pop_next_pending_message(session_id, deliveries=("immediate",))
                if imm_msg is not None:
                    self.driver.send_message(
                        app_url,
                        imm_msg["content"],
                        attachments=imm_msg.get("attachments", []),
                        delivery="immediate",
                    )
                    self.store.update_message(imm_msg["message_id"], status="sent", sent_at=utc_now_iso())
                    self.publish(
                        "message_sent",
                        {
                            "message_id": imm_msg["message_id"],
                            "delivery": "immediate",
                            "content_preview": imm_msg["content"][:120],
                        },
                        session_id=session_id,
                        job_id=job_id,
                    )
                    saw_activity = True
                    idle_since = None
                    last_fingerprint = None
                    continue

            is_gen = bool(progress.get("is_generating"))
            fingerprint = (
                str(progress.get("last_assistant_message", "")),
                len(progress.get("activity", [])),
            )
            now_mono = time.monotonic()

            if is_gen:
                saw_activity = True
                idle_since = None
                last_fingerprint = fingerprint
            else:
                if fingerprint != last_fingerprint:
                    last_fingerprint = fingerprint
                    if fingerprint[0] or fingerprint[1] > 0:
                        saw_activity = True
                    idle_since = now_mono
                elif idle_since is None:
                    idle_since = now_mono

                settled = (now_mono - turn_start) >= self.min_settle_sec
                quiesced = idle_since is not None and (now_mono - idle_since) >= self.idle_quiescence_sec
                if (saw_activity or settled) and quiesced:
                    # Drain any queued/deferred injected messages FIFO before completing job.
                    next_msg = self.store.pop_next_pending_message(session_id)
                    if next_msg is not None:
                        self.driver.send_message(
                            app_url,
                            next_msg["content"],
                            attachments=next_msg.get("attachments", []),
                            delivery=next_msg["delivery"],
                        )
                        self.store.update_message(next_msg["message_id"], status="sent", sent_at=utc_now_iso())
                        self.publish(
                            "message_sent",
                            {
                                "message_id": next_msg["message_id"],
                                "delivery": next_msg["delivery"],
                                "content_preview": next_msg["content"][:120],
                            },
                            session_id=session_id,
                            job_id=job_id,
                        )
                        turn_start = time.monotonic()
                        saw_activity = True
                        idle_since = None
                        last_fingerprint = None
                        continue

                    for sent_m in self.store.list_messages(session_id=session_id, job_id=job_id, status="sent"):
                        self.store.update_message(sent_m["message_id"], status="completed", completed_at=utc_now_iso())
                    return "completed", progress

            self._wake_event.wait(timeout=self.poll_interval_sec)
            self._wake_event.clear()

        if self._stop_event.is_set():
            return "cancelled", last_progress
        raise TimeoutError(f"Job '{job_id}' exceeded timeout ({self.job_timeout_sec}s)")
