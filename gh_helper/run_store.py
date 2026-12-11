"""
Thread-safe SQLite persistence for autonomous run statuses and logs.

Replaces the external Redis dependency from gh-issue-agent while adhering to
okf:enterprise_production_security_hardening_standard (persistent storage,
parameterized queries, WAL mode).
"""

import json
import os
import sqlite3
import threading
import time
import uuid

from .security import redact_secrets


class RunStore:
    """SQLite-backed store for agent run statuses and real-time logs."""

    def __init__(self, db_path=None):
        self.db_path = db_path or os.environ.get("GH_HELPER_DB_PATH", os.path.join("data", "runs.db"))
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY,
                        issue_ref TEXT NOT NULL,
                        type TEXT NOT NULL,
                        repository TEXT NOT NULL,
                        status TEXT NOT NULL,
                        logs TEXT NOT NULL,
                        error TEXT,
                        result TEXT,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def create_run(self, issue_ref, run_type, repository, run_id=None):
        """Create and persist a new RUNNING run record."""
        run_id = run_id or str(uuid.uuid4())
        now_ms = int(time.time() * 1000)
        record = {
            "id": run_id,
            "issueRef": str(issue_ref),
            "type": str(run_type),
            "repository": str(repository),
            "status": "RUNNING",
            "logs": [],
            "error": None,
            "result": None,
            "createdAt": now_ms,
        }
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO runs (id, issue_ref, type, repository, status, logs, error, result, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        record["issueRef"],
                        record["type"],
                        record["repository"],
                        record["status"],
                        json.dumps(record["logs"]),
                        record["error"],
                        record["result"],
                        record["createdAt"],
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return record

    def append_log(self, run_id, message, extra_secrets=None):
        """Append a redacted log line to an existing run."""
        safe_msg = redact_secrets(message, extra_secrets=extra_secrets)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT logs FROM runs WHERE id = ?", (run_id,)).fetchone()
                if row is None:
                    return
                logs = json.loads(row["logs"])
                logs.append(safe_msg)
                conn.execute(
                    "UPDATE runs SET logs = ? WHERE id = ?",
                    (json.dumps(logs), run_id),
                )
                conn.commit()
            finally:
                conn.close()

    def update_status(self, run_id, status, result=None, error=None, extra_secrets=None):
        """Update run status, result, and/or error."""
        safe_result = redact_secrets(result, extra_secrets=extra_secrets) if result is not None else None
        safe_error = redact_secrets(error, extra_secrets=extra_secrets) if error is not None else None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE runs SET status = ?, result = ?, error = ? WHERE id = ?",
                    (status, safe_result, safe_error, run_id),
                )
                conn.commit()
            finally:
                conn.close()

    def _row_to_dict(self, row):
        return {
            "id": row["id"],
            "issueRef": row["issue_ref"],
            "type": row["type"],
            "repository": row["repository"],
            "status": row["status"],
            "logs": json.loads(row["logs"]),
            "error": row["error"],
            "result": row["result"],
            "createdAt": row["created_at"],
        }

    def get_run(self, run_id):
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
                return self._row_to_dict(row) if row else None
            finally:
                conn.close()

    def list_runs(self):
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
                return [self._row_to_dict(r) for r in rows]
            finally:
                conn.close()

    def delete_run(self, run_id):
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def delete_all_runs(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM runs")
                conn.commit()
            finally:
                conn.close()
