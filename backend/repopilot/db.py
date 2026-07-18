from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .schemas import AgentName, AgentStatus, RunStatus


PROMPT_VERSION = "repopilot-prompts-2026-07-16-p1"
SCHEMA_VERSION = "repopilot-agent-schema-v2"


class LeaseLostError(RuntimeError):
    """Raised when a worker tries to continue after its durable lease is lost."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._active_lease: ContextVar[tuple[int, str, str] | None] = ContextVar(
            f"repopilot_db_lease_{id(self)}", default=None
        )

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def lease_fence(self, lease: tuple[int, str, str]) -> Iterator[None]:
        """Atomically fence mutations performed for one claimed worker job."""

        token = self._active_lease.set(lease)
        try:
            yield
        finally:
            self._active_lease.reset(token)

    def _begin_fenced_write(
        self,
        conn: sqlite3.Connection,
        expected_run_id: str | None = None,
    ) -> None:
        conn.execute("BEGIN IMMEDIATE")
        self._assert_active_lease_in_conn(conn, expected_run_id)

    def _assert_active_lease_in_conn(
        self,
        conn: sqlite3.Connection,
        expected_run_id: str | None,
    ) -> None:
        lease = self._active_lease.get()
        if lease is not None:
            self._assert_job_lease_in_conn(
                conn, *lease, expected_run_id=expected_run_id
            )

    def _assert_job_lease_in_conn(
        self,
        conn: sqlite3.Connection,
        job_id: int,
        worker_id: str,
        lease_token: str,
        *,
        expected_run_id: str | None = None,
    ) -> None:
        row = conn.execute(
            """SELECT run_id FROM workflow_jobs
               WHERE id=? AND status='running' AND lease_owner=? AND lease_token=?
                 AND lease_expires_at>=?""",
            (job_id, worker_id, lease_token, now_iso()),
        ).fetchone()
        if not row or (
            expected_run_id is not None and row["run_id"] != expected_run_id
        ):
            raise LeaseLostError("worker lease was lost; workflow execution fenced")

    def _ensure_column(self, conn: sqlite3.Connection, table: str, definition: str) -> None:
        name = definition.split()[0]
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")

    def init(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, requirement TEXT NOT NULL,
                    acceptance_criteria TEXT NOT NULL, repository TEXT NOT NULL,
                    status TEXT NOT NULL, provider_mode TEXT NOT NULL,
                    current_node TEXT, failed_node TEXT, error TEXT,
                    approval_note TEXT, iterations INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    approval_checkpoint TEXT, checkpoint TEXT NOT NULL DEFAULT 'none',
                    version INTEGER NOT NULL DEFAULT 0,
                    approved_patch_artifact_id INTEGER, active_attempt_id TEXT
                );
                CREATE TABLE IF NOT EXISTS agents (
                    run_id TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 0, started_at TEXT, finished_at TEXT, error TEXT,
                    PRIMARY KEY (run_id, name), FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL, event_type TEXT NOT NULL, node TEXT,
                    message TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
                    attempt_id TEXT, FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    kind TEXT NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL,
                    created_at TEXT NOT NULL, attempt_id TEXT, node TEXT,
                    revision INTEGER NOT NULL DEFAULT 1, content_sha256 TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                CREATE TABLE IF NOT EXISTS model_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    agent TEXT NOT NULL, model TEXT NOT NULL, simulated INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                    duration_ms INTEGER NOT NULL, success INTEGER NOT NULL, error TEXT,
                    created_at TEXT NOT NULL, attempt_id TEXT, provider TEXT,
                    prompt_version TEXT, schema_version TEXT,
                    FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                CREATE TABLE IF NOT EXISTS workflow_attempts (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, node TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL, trigger TEXT NOT NULL, status TEXT NOT NULL,
                    checkpoint_before TEXT, checkpoint_after TEXT,
                    provider_mode TEXT NOT NULL, model TEXT NOT NULL,
                    prompt_version TEXT NOT NULL, schema_version TEXT NOT NULL,
                    started_at TEXT, finished_at TEXT, error TEXT, created_at TEXT NOT NULL,
                    UNIQUE(run_id,node,attempt_no), FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                CREATE TABLE IF NOT EXISTS workflow_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    action TEXT NOT NULL, status TEXT NOT NULL, attempt_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE, lease_owner TEXT,
                    lease_token TEXT, lease_expires_at TEXT, heartbeat_at TEXT,
                    recovered INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT, finished_at TEXT, error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(id),
                    FOREIGN KEY(attempt_id) REFERENCES workflow_attempts(id)
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    checkpoint TEXT NOT NULL, artifact_id INTEGER,
                    artifact_sha256 TEXT, decision TEXT NOT NULL, note TEXT,
                    decided_at TEXT NOT NULL, created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(id),
                    FOREIGN KEY(artifact_id) REFERENCES artifacts(id)
                );
                CREATE TABLE IF NOT EXISTS evaluation_reports (
                    id TEXT PRIMARY KEY, report TEXT NOT NULL, created_at TEXT NOT NULL
                );
                """
            )
            for definition in (
                "approval_checkpoint TEXT",
                "checkpoint TEXT NOT NULL DEFAULT 'none'",
                "version INTEGER NOT NULL DEFAULT 0",
                "approved_patch_artifact_id INTEGER",
                "active_attempt_id TEXT",
            ):
                self._ensure_column(conn, "runs", definition)
            self._ensure_column(conn, "events", "attempt_id TEXT")
            for definition in (
                "attempt_id TEXT", "node TEXT", "revision INTEGER NOT NULL DEFAULT 1", "content_sha256 TEXT"
            ):
                self._ensure_column(conn, "artifacts", definition)
            for definition in (
                "attempt_id TEXT", "provider TEXT", "prompt_version TEXT", "schema_version TEXT"
            ):
                self._ensure_column(conn, "model_calls", definition)
            self._ensure_column(conn, "workflow_jobs", "lease_token TEXT")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_events_run_sequence ON events(run_id,sequence)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_claim ON workflow_jobs(status,created_at)")
            conn.execute("PRAGMA user_version = 3")

    def create_run(self, run_id: str, requirement: str, criteria: list[str], repository: str, provider_mode: str) -> None:
        now = now_iso()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO runs(
                    id,requirement,acceptance_criteria,repository,status,provider_mode,
                    current_node,failed_node,error,approval_note,iterations,created_at,updated_at,
                    approval_checkpoint,checkpoint,version,approved_patch_artifact_id,active_attempt_id
                ) VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL,0,?,?,NULL,'none',0,NULL,NULL)""",
                (run_id, requirement, json.dumps(criteria), repository, RunStatus.CREATED, provider_mode, now, now),
            )
            conn.executemany(
                "INSERT INTO agents(run_id,name,status) VALUES(?,?,?)",
                [(run_id, name.value, AgentStatus.PENDING.value) for name in AgentName],
            )
        self.add_event(run_id, "run.created", None, "Workflow run created", {"provider_mode": provider_mode})

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
        return [dict(row) for row in rows]

    def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        keys = list(fields)
        sql = ", ".join(f"{key}=?" for key in keys)
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            conn.execute(f"UPDATE runs SET {sql} WHERE id=?", [fields[key] for key in keys] + [run_id])

    def update_agent(self, run_id: str, name: str, **fields: Any) -> None:
        if not fields:
            return
        keys = list(fields)
        sql = ", ".join(f"{key}=?" for key in keys)
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            conn.execute(f"UPDATE agents SET {sql} WHERE run_id=? AND name=?", [fields[key] for key in keys] + [run_id, name])

    def _add_event_in_conn(self, conn: sqlite3.Connection, run_id: str, event_type: str, node: str | None, message: str, payload: dict[str, Any], attempt_id: str | None = None) -> None:
        sequence = conn.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO events(run_id,sequence,event_type,node,message,payload,created_at,attempt_id) VALUES(?,?,?,?,?,?,?,?)",
            (run_id, sequence, event_type, node, message, json.dumps(payload), now_iso(), attempt_id),
        )

    def add_event(self, run_id: str, event_type: str, node: str | None, message: str, payload: dict[str, Any] | None = None, *, attempt_id: str | None = None) -> None:
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            self._add_event_in_conn(conn, run_id, event_type, str(node) if node is not None else None, message, payload or {}, attempt_id)

    def list_events_after(self, run_id: str, sequence: int, *, limit: int = 100) -> list[dict[str, Any]]:
        """Read one replay page without retaining a SQLite connection between polls."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT id,sequence,event_type,node,message,payload,created_at,attempt_id
                   FROM events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?""",
                (run_id, sequence, limit),
            ).fetchall()
        events = [dict(row) for row in rows]
        for event in events:
            event["payload"] = json.loads(event["payload"])
        return events

    def has_terminal_event(self, run_id: str, through_sequence: int) -> bool:
        """Check the persisted event log, rather than mutable run state, before closing a stream."""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT 1 FROM events
                   WHERE run_id=? AND sequence<=?
                     AND event_type IN ('run.completed','run.failed','approval.rejected')
                   LIMIT 1""",
                (run_id, through_sequence),
            ).fetchone()
        return row is not None

    def add_artifact(self, run_id: str, kind: str, name: str, content: Any, *, attempt_id: str | None = None, node: str | None = None) -> dict[str, Any]:
        encoded = _json(content)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            revision = conn.execute("SELECT COALESCE(MAX(revision),0)+1 FROM artifacts WHERE run_id=? AND kind=?", (run_id, kind)).fetchone()[0]
            cursor = conn.execute(
                "INSERT INTO artifacts(run_id,kind,name,content,created_at,attempt_id,node,revision,content_sha256) VALUES(?,?,?,?,?,?,?,?,?)",
                (run_id, kind, name, encoded, now_iso(), attempt_id, node, revision, digest),
            )
            artifact_id = int(cursor.lastrowid)
        return {"id": artifact_id, "run_id": run_id, "kind": kind, "content": content, "content_sha256": digest, "revision": revision}

    def get_artifact(self, artifact_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["content"] = json.loads(item["content"])
        return item

    def add_model_call(self, run_id: str, agent: str, model: str, simulated: bool, input_tokens: int, output_tokens: int, duration_ms: int, success: bool, error: str | None = None, *, attempt_id: str | None = None, provider: str | None = None, prompt_version: str | None = None, schema_version: str | None = None) -> None:
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            conn.execute(
                """INSERT INTO model_calls(
                    run_id,agent,model,simulated,input_tokens,output_tokens,duration_ms,success,error,created_at,
                    attempt_id,provider,prompt_version,schema_version
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, str(agent), model, int(simulated), input_tokens, output_tokens, duration_ms, int(success), error, now_iso(), attempt_id, provider, prompt_version, schema_version),
            )

    def detail_parts(self, run_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
        with self.connect() as conn:
            agents = [dict(r) for r in conn.execute("SELECT * FROM agents WHERE run_id=? ORDER BY rowid", (run_id,))]
            events = [dict(r) for r in conn.execute("SELECT * FROM events WHERE run_id=? ORDER BY sequence", (run_id,))]
            artifacts = [dict(r) for r in conn.execute("SELECT * FROM artifacts WHERE run_id=? ORDER BY id", (run_id,))]
            stats = dict(conn.execute(
                "SELECT COUNT(*) model_calls, COALESCE(SUM(input_tokens),0) input_tokens, COALESCE(SUM(output_tokens),0) output_tokens, COALESCE(SUM(simulated),0) simulated_calls FROM model_calls WHERE run_id=?",
                (run_id,),
            ).fetchone())
        for item in events:
            item["payload"] = json.loads(item["payload"])
        for item in artifacts:
            item["content"] = json.loads(item["content"])
            item["revision"] = item.get("revision") or 1
        return agents, events, artifacts, stats

    def _action_node(self, action: str) -> str:
        return {"plan": "planner", "generate_diff": "developer", "apply_diff": "apply_diff", "test": "test", "reviewer": "reviewer", "report": "reporter"}.get(action, action)

    def _enqueue_in_conn(self, conn: sqlite3.Connection, run_id: str, action: str, trigger: str, idempotency_key: str | None = None) -> dict[str, Any]:
        run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise ValueError("run not found")
        node = self._action_node(action)
        attempt_no = conn.execute("SELECT COALESCE(MAX(attempt_no),0)+1 FROM workflow_attempts WHERE run_id=? AND node=?", (run_id, node)).fetchone()[0]
        attempt_id = str(uuid.uuid4())
        created = now_iso()
        conn.execute(
            """INSERT INTO workflow_attempts(
                id,run_id,node,attempt_no,trigger,status,checkpoint_before,checkpoint_after,
                provider_mode,model,prompt_version,schema_version,created_at
            ) VALUES(?,?,?,?,?,'queued',?,NULL,?,?,?,?,?)""",
            (attempt_id, run_id, node, attempt_no, trigger, run["checkpoint"], run["provider_mode"], run["provider_mode"], PROMPT_VERSION, SCHEMA_VERSION, created),
        )
        cursor = conn.execute(
            """INSERT INTO workflow_jobs(
                run_id,action,status,attempt_id,idempotency_key,created_at,updated_at
            ) VALUES(?,?,'queued',?,?,?,?)""",
            (run_id, action, attempt_id, idempotency_key or str(uuid.uuid4()), created, created),
        )
        conn.execute("UPDATE runs SET status=?, active_attempt_id=?, updated_at=? WHERE id=?", (RunStatus.QUEUED, attempt_id, created, run_id))
        self._add_event_in_conn(conn, run_id, "job.queued", node, f"Worker job queued: {action}", {"action": action, "attempt_id": attempt_id}, attempt_id)
        return {"id": int(cursor.lastrowid), "run_id": run_id, "action": action, "attempt_id": attempt_id, "status": "queued"}

    def enqueue_job(self, run_id: str, action: str, *, trigger: str = "initial", idempotency_key: str | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            return self._enqueue_in_conn(conn, run_id, action, trigger, idempotency_key)

    def recover_expired_jobs(self) -> int:
        now = now_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT id,attempt_id FROM workflow_jobs WHERE status='running' AND lease_expires_at < ?", (now,)).fetchall()
            for row in rows:
                conn.execute("UPDATE workflow_jobs SET status='queued',lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,recovered=1,updated_at=? WHERE id=?", (now, row["id"]))
                conn.execute("UPDATE workflow_attempts SET status='queued',trigger='recovery',started_at=NULL WHERE id=?", (row["attempt_id"],))
            return len(rows)

    def claim_job(self, worker_id: str, lease_seconds: float) -> dict[str, Any] | None:
        self.recover_expired_jobs()
        now = datetime.now(UTC)
        now_value = now.isoformat()
        expires = (now + timedelta(seconds=lease_seconds)).isoformat()
        lease_token = str(uuid.uuid4())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM workflow_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if not row:
                return None
            changed = conn.execute(
                "UPDATE workflow_jobs SET status='running',lease_owner=?,lease_token=?,lease_expires_at=?,heartbeat_at=?,started_at=COALESCE(started_at,?),updated_at=? WHERE id=? AND status='queued'",
                (worker_id, lease_token, expires, now_value, now_value, now_value, row["id"]),
            ).rowcount
            if changed != 1:
                return None
            conn.execute("UPDATE workflow_attempts SET status='running',started_at=COALESCE(started_at,?) WHERE id=?", (now_value, row["attempt_id"]))
            claimed = conn.execute("SELECT * FROM workflow_jobs WHERE id=?", (row["id"],)).fetchone()
            return dict(claimed)

    def heartbeat_job(self, job_id: int, worker_id: str, lease_token: str, lease_seconds: float) -> bool:
        now = datetime.now(UTC)
        now_value = now.isoformat()
        with self.connect() as conn:
            return conn.execute(
                """UPDATE workflow_jobs SET heartbeat_at=?,lease_expires_at=?,updated_at=?
                   WHERE id=? AND status='running' AND lease_owner=? AND lease_token=?
                     AND lease_expires_at>=?""",
                (now_value, (now + timedelta(seconds=lease_seconds)).isoformat(), now_value, job_id, worker_id, lease_token, now_value),
            ).rowcount == 1

    def assert_job_lease(self, job_id: int, worker_id: str, lease_token: str) -> None:
        """Fence cooperative workflow side effects with the current lease claim.

        This does not make an already-issued provider request exactly-once. It
        ensures its result and later workflow side effects are discarded when
        the worker no longer owns the job.
        """
        with self.connect() as conn:
            self._assert_job_lease_in_conn(conn, job_id, worker_id, lease_token)

    def complete_job(self, job_id: int, worker_id: str, lease_token: str) -> None:
        now = now_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                """SELECT * FROM workflow_jobs
                   WHERE id=? AND status='running' AND lease_owner=? AND lease_token=?
                     AND lease_expires_at>=?""",
                (job_id, worker_id, lease_token, now),
            ).fetchone()
            if not job:
                raise ValueError("worker no longer owns this job")
            run = conn.execute("SELECT checkpoint FROM runs WHERE id=?", (job["run_id"],)).fetchone()
            conn.execute("UPDATE workflow_jobs SET status='succeeded',finished_at=?,lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,updated_at=? WHERE id=?", (now, now, job_id))
            conn.execute("UPDATE workflow_attempts SET status='succeeded',checkpoint_after=?,finished_at=? WHERE id=?", (run["checkpoint"] if run else None, now, job["attempt_id"]))
            conn.execute("UPDATE runs SET active_attempt_id=NULL,updated_at=? WHERE id=? AND active_attempt_id=?", (now, job["run_id"], job["attempt_id"]))

    def fail_job(self, job_id: int, worker_id: str, lease_token: str, error: str) -> None:
        now = now_iso()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                """SELECT * FROM workflow_jobs
                   WHERE id=? AND status='running' AND lease_owner=? AND lease_token=?
                     AND lease_expires_at>=?""",
                (job_id, worker_id, lease_token, now),
            ).fetchone()
            if not job:
                return
            conn.execute("UPDATE workflow_jobs SET status='failed',error=?,finished_at=?,lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL,updated_at=? WHERE id=?", (error[:2000], now, now, job_id))
            conn.execute("UPDATE workflow_attempts SET status='failed',error=?,finished_at=? WHERE id=?", (error[:2000], now, job["attempt_id"]))

    def list_jobs(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM workflow_jobs WHERE run_id=? ORDER BY id", (run_id,))]

    def list_attempts(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM workflow_attempts WHERE run_id=? ORDER BY created_at,id", (run_id,))]

    def start_attempt(self, run_id: str, node: str, *, trigger: str = "agent") -> str:
        with self.connect() as conn:
            self._begin_fenced_write(conn, run_id)
            run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not run:
                raise ValueError("run not found")
            attempt_no = conn.execute("SELECT COALESCE(MAX(attempt_no),0)+1 FROM workflow_attempts WHERE run_id=? AND node=?", (run_id, node)).fetchone()[0]
            attempt_id = str(uuid.uuid4())
            now = now_iso()
            conn.execute(
                """INSERT INTO workflow_attempts(
                    id,run_id,node,attempt_no,trigger,status,checkpoint_before,checkpoint_after,
                    provider_mode,model,prompt_version,schema_version,started_at,created_at
                ) VALUES(?,?,?,?,?,'running',?,NULL,?,?,?,?,?,?)""",
                (attempt_id, run_id, node, attempt_no, trigger, run["checkpoint"], run["provider_mode"], run["provider_mode"], PROMPT_VERSION, SCHEMA_VERSION, now, now),
            )
            return attempt_id

    def complete_attempt(self, attempt_id: str, checkpoint_after: str | None = None) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = conn.execute(
                "SELECT run_id FROM workflow_attempts WHERE id=?", (attempt_id,)
            ).fetchone()
            self._assert_active_lease_in_conn(
                conn, attempt["run_id"] if attempt else None
            )
            conn.execute("UPDATE workflow_attempts SET status='succeeded',checkpoint_after=?,finished_at=? WHERE id=?", (checkpoint_after, now_iso(), attempt_id))

    def fail_attempt(self, attempt_id: str, error: str) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = conn.execute(
                "SELECT run_id FROM workflow_attempts WHERE id=?", (attempt_id,)
            ).fetchone()
            self._assert_active_lease_in_conn(
                conn, attempt["run_id"] if attempt else None
            )
            conn.execute("UPDATE workflow_attempts SET status='failed',error=?,finished_at=? WHERE id=?", (error[:2000], now_iso(), attempt_id))

    def list_approvals(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM approvals WHERE run_id=? ORDER BY id", (run_id,))]

    def execution_detail(self, run_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM workflow_jobs WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()
        if not row or row["status"] in {"succeeded", "failed"}:
            return {"state": "idle", "attempt_id": row["attempt_id"] if row else None, "node": self._action_node(row["action"]) if row else None, "lease_expires_at": None, "resumed": bool(row["recovered"]) if row else False}
        return {"state": "running" if row["status"] == "running" else "queued", "attempt_id": row["attempt_id"], "node": self._action_node(row["action"]), "lease_expires_at": row["lease_expires_at"], "resumed": bool(row["recovered"])}

    def _latest_artifact_in_conn(self, conn: sqlite3.Connection, run_id: str, kind: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM artifacts WHERE run_id=? AND kind=? ORDER BY id DESC LIMIT 1", (run_id, kind)).fetchone()

    def approve_run_checkpoint(self, run_id: str, checkpoint: str, note: str | None) -> dict[str, Any]:
        action = {"plan": "generate_diff", "diff": "apply_diff", "reviewer_confirmation": "report"}.get(checkpoint)
        if not action:
            raise ValueError("unknown approval checkpoint")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not run or run["status"] != RunStatus.AWAITING_APPROVAL or run["approval_checkpoint"] != checkpoint:
                raise ValueError("run is not waiting at this approval checkpoint")
            kind = {"plan": "plan", "diff": "patch", "reviewer_confirmation": "review"}[checkpoint]
            artifact = self._latest_artifact_in_conn(conn, run_id, kind)
            if not artifact:
                raise ValueError("approval artifact is missing")
            now = now_iso()
            conn.execute(
                "INSERT INTO approvals(run_id,checkpoint,artifact_id,artifact_sha256,decision,note,decided_at,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, checkpoint, artifact["id"], artifact["content_sha256"], "approved", note, now, now),
            )
            fields = {"approval_note": note, "approval_checkpoint": None, "checkpoint": f"{checkpoint}_approved", "version": int(run["version"]) + 1, "approved_patch_artifact_id": artifact["id"] if checkpoint == "diff" else run["approved_patch_artifact_id"], "current_node": self._action_node(action)}
            conn.execute("UPDATE runs SET approval_note=?,approval_checkpoint=?,checkpoint=?,version=?,approved_patch_artifact_id=?,current_node=?,updated_at=? WHERE id=? AND version=?", (*fields.values(), now, run_id, run["version"]))
            self._add_event_in_conn(conn, run_id, "approval.granted", run["current_node"], "Human approval granted", {"stage": checkpoint, "artifact_id": artifact["id"], "sha256": artifact["content_sha256"], "note": note})
            return self._enqueue_in_conn(conn, run_id, action, "approval", f"approval:{run_id}:{checkpoint}:{run['version']}")

    def reject_run_checkpoint(self, run_id: str, checkpoint: str, note: str | None) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not run or run["status"] != RunStatus.AWAITING_APPROVAL or run["approval_checkpoint"] != checkpoint:
                raise ValueError("run is not waiting at this approval checkpoint")
            kind = {"plan": "plan", "diff": "patch", "reviewer_confirmation": "review"}.get(checkpoint)
            artifact = self._latest_artifact_in_conn(conn, run_id, kind) if kind else None
            now = now_iso()
            conn.execute("INSERT INTO approvals(run_id,checkpoint,artifact_id,artifact_sha256,decision,note,decided_at,created_at) VALUES(?,?,?,?,?,?,?,?)", (run_id, checkpoint, artifact["id"] if artifact else None, artifact["content_sha256"] if artifact else None, "rejected", note, now, now))
            conn.execute("UPDATE runs SET status=?,approval_note=?,approval_checkpoint=NULL,current_node=NULL,version=version+1,updated_at=? WHERE id=? AND version=?", (RunStatus.REJECTED, note, now, run_id, run["version"]))
            self._add_event_in_conn(conn, run_id, "approval.rejected", run["current_node"], "Human rejected the workflow", {"stage": checkpoint, "note": note})

    def retry_run_checkpoint(self, run_id: str, from_node: str | None) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not run or run["status"] != RunStatus.FAILED:
                raise ValueError("only failed runs can be retried")
            node = from_node or run["failed_node"]
            action = {"planner": "plan", "developer": "generate_diff", "test": "test", "reviewer": "reviewer", "reporter": "report"}.get(node)
            if not action:
                raise ValueError("retry node is unavailable")
            conn.execute("UPDATE runs SET error=NULL,failed_node=NULL,approval_checkpoint=NULL,version=version+1,updated_at=? WHERE id=?", (now_iso(), run_id))
            self._add_event_in_conn(conn, run_id, "run.retry_requested", node, f"Retrying from {node}", {})
            return self._enqueue_in_conn(conn, run_id, action, "retry", f"retry:{run_id}:{node}:{run['version']}")

    def save_evaluation(self, evaluation_id: str, report: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO evaluation_reports(id,report,created_at) VALUES(?,?,?)", (evaluation_id, json.dumps(report), report["created_at"]))

    def get_evaluation(self, evaluation_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT report FROM evaluation_reports WHERE id=?", (evaluation_id,)).fetchone()
        return json.loads(row["report"]) if row else None

    def list_evaluations(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT report FROM evaluation_reports ORDER BY created_at DESC").fetchall()
        return [json.loads(row["report"]) for row in rows]
