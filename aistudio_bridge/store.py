"""Thread-safe SQLite persistence for sessions, jobs, messages, and events."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _decode_json(raw: str | None, default: Any = None) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


class BridgeStore:
    """Thread-safe SQLite store for Google AI Studio Build Mode Bridge."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                alias TEXT UNIQUE,
                app_url TEXT,
                app_id TEXT,
                page_id TEXT,
                title TEXT NOT NULL DEFAULT '',
                model TEXT,
                platform TEXT,
                status TEXT NOT NULL DEFAULT 'idle',
                auth_state TEXT NOT NULL DEFAULT 'unknown',
                last_progress_json TEXT,
                pending_prompt_json TEXT,
                last_export_zip_path TEXT,
                last_export_sha256 TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                session_id TEXT,
                mode TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                priority INTEGER NOT NULL DEFAULT 2,
                dedupe_key TEXT UNIQUE,
                prompt TEXT NOT NULL DEFAULT '',
                model TEXT,
                platform TEXT,
                app_url TEXT,
                attach_active_tab INTEGER NOT NULL DEFAULT 0,
                zip_path TEXT,
                source_dir TEXT,
                import_strategy TEXT NOT NULL DEFAULT 'auto',
                on_prompt TEXT NOT NULL DEFAULT 'pause',
                pending_prompt_json TEXT,
                answered_prompts_json TEXT,
                export_zip INTEGER NOT NULL DEFAULT 0,
                export_dir TEXT,
                metadata_json TEXT,
                progress_json TEXT,
                result_json TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                message_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                job_id TEXT,
                direction TEXT NOT NULL,
                delivery TEXT NOT NULL DEFAULT 'queue',
                content TEXT NOT NULL,
                attachments_json TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                error TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT,
                completed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                job_id TEXT,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status_priority
                ON jobs (status, priority, created_at);
            CREATE INDEX IF NOT EXISTS idx_messages_session_status
                ON messages (session_id, status, created_at);
            CREATE INDEX IF NOT EXISTS idx_events_job_seq
                ON events (job_id, seq);
            CREATE INDEX IF NOT EXISTS idx_events_session_seq
                ON events (session_id, seq);
            """
        )
        self._ensure_column("sessions", "pending_prompt_json", "TEXT")
        self._ensure_column("jobs", "on_prompt", "TEXT NOT NULL DEFAULT 'pause'")
        self._ensure_column("jobs", "pending_prompt_json", "TEXT")
        self._ensure_column("jobs", "answered_prompts_json", "TEXT")
        self._conn.commit()

    def _ensure_column(self, table: str, column: str, col_def: str) -> None:
        existing = {
            str(r["name"])
            for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def _row_to_session(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["last_progress"] = _decode_json(d.pop("last_progress_json", None), None)
        d["pending_prompt"] = _decode_json(d.pop("pending_prompt_json", None), None)
        return d

    def _row_to_job(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["attach_active_tab"] = bool(d.get("attach_active_tab"))
        d["export_zip"] = bool(d.get("export_zip"))
        d["on_prompt"] = d.get("on_prompt") or "pause"
        d["pending_prompt"] = _decode_json(d.pop("pending_prompt_json", None), None)
        d["answered_prompts"] = _decode_json(d.pop("answered_prompts_json", None), [])
        d["metadata"] = _decode_json(d.pop("metadata_json", None), {})
        d["progress"] = _decode_json(d.pop("progress_json", None), None)
        d["result"] = _decode_json(d.pop("result_json", None), None)
        return d

    def _row_to_message(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["attachments"] = _decode_json(d.pop("attachments_json", None), [])
        return d

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["payload"] = _decode_json(d.pop("payload_json", "{}"), {})
        return d

    def create_session(
        self,
        *,
        session_id: str | None = None,
        alias: str | None = None,
        app_url: str | None = None,
        app_id: str | None = None,
        page_id: str | None = None,
        title: str = "",
        model: str | None = None,
        platform: str | None = None,
        status: str = "idle",
        auth_state: str = "unknown",
    ) -> dict[str, Any]:
        sid = session_id or new_id("ses")
        now = utc_now_iso()
        clean_alias = alias.strip() if alias else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions (
                    session_id, alias, app_url, app_id, page_id, title, model, platform,
                    status, auth_state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, clean_alias, app_url, app_id, page_id, title, model, platform, status, auth_state, now, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
        return self._row_to_session(row) or {}

    def get_session(self, identifier: str) -> dict[str, Any] | None:
        if not identifier:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ? OR alias = ? OR app_url = ? OR app_id = ?",
                (identifier, identifier, identifier, identifier),
            ).fetchone()
        return self._row_to_session(row)

    def list_sessions(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM sessions WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_session(r) for r in rows if r is not None]

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "alias", "app_url", "app_id", "page_id", "title", "model", "platform",
            "status", "auth_state", "last_progress", "pending_prompt",
            "last_export_zip_path", "last_export_sha256",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in {"last_progress", "pending_prompt"}:
                assignments.append(f"{key}_json = ?")
                values.append(json.dumps(value) if value is not None else None)
            else:
                assignments.append(f"{key} = ?")
                values.append(value)
        if not assignments:
            return self.get_session(session_id)
        assignments.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(session_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE sessions SET {', '.join(assignments)} WHERE session_id = ?",
                values,
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return self._row_to_session(row)

    def create_job(
        self,
        *,
        mode: str,
        prompt: str = "",
        session_id: str | None = None,
        priority: int = 2,
        dedupe_key: str | None = None,
        model: str | None = None,
        platform: str | None = None,
        app_url: str | None = None,
        attach_active_tab: bool = False,
        zip_path: str | None = None,
        source_dir: str | None = None,
        import_strategy: str = "auto",
        on_prompt: str = "pause",
        export_zip: bool = False,
        export_dir: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        clean_dedupe = dedupe_key.strip() if dedupe_key else None
        if clean_dedupe:
            with self._lock:
                existing = self._conn.execute(
                    "SELECT * FROM jobs WHERE dedupe_key = ?",
                    (clean_dedupe,),
                ).fetchone()
            if existing is not None:
                return self._row_to_job(existing) or {}, True

        jid = new_id("job")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    job_id, session_id, mode, status, priority, dedupe_key, prompt,
                    model, platform, app_url, attach_active_tab, zip_path, source_dir,
                    import_strategy, on_prompt, answered_prompts_json,
                    export_zip, export_dir, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    jid,
                    session_id,
                    mode,
                    int(priority),
                    clean_dedupe,
                    prompt,
                    model,
                    platform,
                    app_url,
                    1 if attach_active_tab else 0,
                    zip_path,
                    source_dir,
                    import_strategy,
                    on_prompt,
                    "[]",
                    1 if export_zip else 0,
                    export_dir,
                    json.dumps(metadata or {}),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
        return self._row_to_job(row) or {}, False

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def list_jobs(
        self,
        *,
        status: str | None = None,
        session_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY priority ASC, created_at ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_job(r) for r in rows if r is not None]

    def get_active_job_for_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE session_id = ? AND status = 'running' ORDER BY started_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return self._row_to_job(row)

    def claim_next_queued_job(self) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' ORDER BY priority ASC, created_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE jobs SET status = 'running', started_at = COALESCE(started_at, ?), updated_at = ? WHERE job_id = ? AND status = 'queued'",
                (now, now, row["job_id"]),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
        return self._row_to_job(updated)

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "session_id", "status", "app_url", "progress", "result", "error",
            "started_at", "finished_at", "zip_path", "metadata", "on_prompt",
            "pending_prompt", "answered_prompts",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in {"progress", "result", "metadata", "pending_prompt", "answered_prompts"}:
                assignments.append(f"{key}_json = ?")
                values.append(json.dumps(value) if value is not None else None)
            else:
                assignments.append(f"{key} = ?")
                values.append(value)
        if not assignments:
            return self.get_job(job_id)
        assignments.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(job_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE jobs SET {', '.join(assignments)} WHERE job_id = ?",
                values,
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._row_to_job(row)

    def add_message(
        self,
        *,
        session_id: str,
        content: str,
        direction: str = "inject",
        delivery: str = "queue",
        job_id: str | None = None,
        attachments: list[str] | None = None,
        status: str = "queued",
    ) -> dict[str, Any]:
        mid = new_id("msg")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages (
                    message_id, session_id, job_id, direction, delivery, content,
                    attachments_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (mid, session_id, job_id, direction, delivery, content, json.dumps(attachments or []), status, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM messages WHERE message_id = ?", (mid,)).fetchone()
        return self._row_to_message(row) or {}

    def list_messages(
        self,
        *,
        session_id: str | None = None,
        job_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM messages {where} ORDER BY created_at ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_message(r) for r in rows if r is not None]

    def pop_next_pending_message(
        self,
        session_id: str,
        deliveries: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            if deliveries:
                placeholders = ",".join("?" for _ in deliveries)
                row = self._conn.execute(
                    f"""
                    SELECT * FROM messages
                    WHERE session_id = ? AND status = 'queued' AND delivery IN ({placeholders})
                    ORDER BY created_at ASC LIMIT 1
                    """,
                    (session_id, *deliveries),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE session_id = ? AND status = 'queued'
                    ORDER BY
                        CASE delivery WHEN 'interrupt' THEN 0 WHEN 'immediate' THEN 1 ELSE 2 END,
                        created_at ASC
                    LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
            if row is None:
                return None
            return self._row_to_message(row)

    def update_message(self, message_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"status", "error", "sent_at", "completed_at", "job_id"}
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            assignments.append(f"{key} = ?")
            values.append(value)
        if not assignments:
            return None
        values.append(message_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE messages SET {', '.join(assignments)} WHERE message_id = ?",
                values,
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone()
        return self._row_to_message(row)

    def append_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        session_id: str | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events (session_id, job_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, job_id, event_type, json.dumps(payload), now),
            )
            seq = int(cur.lastrowid or 0)
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM events WHERE seq = ?", (seq,)).fetchone()
        return self._row_to_event(row) if row is not None else {
            "seq": seq,
            "session_id": session_id,
            "job_id": job_id,
            "event_type": event_type,
            "payload": payload,
            "created_at": now,
        }

    def list_events(
        self,
        *,
        session_id: str | None = None,
        job_id: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["seq > ?"]
        params: list[Any] = [int(since_seq)]
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def summary_counts(self) -> dict[str, Any]:
        with self._lock:
            job_rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            ses_rows = self._conn.execute("SELECT status, COUNT(*) AS cnt FROM sessions GROUP BY status").fetchall()
        return {
            "jobs": {str(r["status"]): int(r["cnt"]) for r in job_rows},
            "sessions": {str(r["status"]): int(r["cnt"]) for r in ses_rows},
        }
