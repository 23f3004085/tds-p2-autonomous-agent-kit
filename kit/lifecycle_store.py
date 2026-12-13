"""
Sanitised SQLite WAL reference store demonstrating persistent question identity,
recorded-answer protection, per-message once-only decision caching, and crash recovery.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from kit.protocol_classifier import MessageCategory, classify_message


PROTECTED_QUESTION_STATES = frozenset({
    "PROCESSING",
    "SOLUTION_VERIFIED",
    "SUBMISSION_PENDING",
    "SUBMISSION_UNKNOWN",
    "ANSWER_RECORDED",
    "ACCEPTED",
    "EXPIRED",
    "CLOSED",
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LifecycleStore:
    """Thread-safe SQLite store for questions, tasks, per-message decisions, and AI cache."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        os.umask(0o077)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    question TEXT NOT NULL,
                    question_key TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    answer TEXT,
                    verified INTEGER DEFAULT 0,
                    error TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    retry_after TEXT,
                    provider TEXT,
                    model TEXT,
                    verification_evidence TEXT,
                    confidence REAL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS agent_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_key TEXT NOT NULL UNIQUE,
                    chat_id INTEGER NOT NULL,
                    canonical_title TEXT,
                    slug TEXT,
                    source_msg_id INTEGER,
                    reply_target_msg_id INTEGER,
                    submission_prefix TEXT,
                    question_text TEXT,
                    status TEXT NOT NULL DEFAULT 'DISCOVERED',
                    answer TEXT,
                    recorded_answer TEXT,
                    feedback TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    retry_allowed INTEGER NOT NULL DEFAULT 1,
                    manual_protected INTEGER NOT NULL DEFAULT 0,
                    active_task_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS question_sent_msgs (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    question_key TEXT NOT NULL,
                    task_id INTEGER,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS question_continuations (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    question_key TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS message_decisions (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    category TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    question_key TEXT,
                    explanation TEXT NOT NULL,
                    classification_source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS classification_cache (
                    content_hash TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    recommended_action TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS question_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question_key TEXT NOT NULL,
                    chat_id INTEGER,
                    message_id INTEGER,
                    category TEXT NOT NULL,
                    summary TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    provider TEXT,
                    model TEXT,
                    attempt INTEGER,
                    effort TEXT,
                    duration REAL,
                    accepted INTEGER,
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(id)
                );

                CREATE TABLE IF NOT EXISTS discovery_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    command TEXT NOT NULL,
                    message_id INTEGER,
                    status TEXT NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_questions_status ON questions(status);
                """
            )
            self._ensure_column(conn, "tasks", "retry_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "tasks", "retry_after", "TEXT")
            self._ensure_column(conn, "tasks", "provider", "TEXT")
            self._ensure_column(conn, "tasks", "model", "TEXT")
            self._ensure_column(conn, "tasks", "verification_evidence", "TEXT")
            self._ensure_column(conn, "tasks", "confidence", "REAL")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_retry ON tasks(status, retry_after)")

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def get_message_decision(self, chat_id: int, message_id: int) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM message_decisions WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
            return dict(row) if row else None

    def save_message_decision(
        self,
        chat_id: int,
        message_id: int,
        *,
        content_hash: str,
        category: str,
        decision: str,
        question_key: Optional[str] = None,
        explanation: str = "",
        classification_source: str = "deterministic",
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO message_decisions (
                    chat_id, message_id, content_hash, category, decision,
                    question_key, explanation, classification_source, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (chat_id, message_id, content_hash, category, decision, question_key, explanation[:500], classification_source, _utc_now()),
            )
            return cur.rowcount == 1

    def get_cached_classification(self, content_hash: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM classification_cache WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
            return dict(row) if row else None

    def save_cached_classification(self, content_hash: str, *, category: str, recommended_action: str = "NO_REPLY", reason: Optional[str] = None) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO classification_cache (content_hash, category, recommended_action, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(content_hash) DO NOTHING
                """,
                (content_hash, category, recommended_action, (reason or "")[:300] or None, _utc_now()),
            )

    def get_question(self, question_key: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM questions WHERE question_key = ?", (question_key,)).fetchone()
            return dict(row) if row else None

    def list_question_source_msg_ids(self, chat_id: Optional[int] = None) -> dict[int, str]:
        with self.connect() as conn:
            if chat_id is None:
                rows = conn.execute(
                    """
                    SELECT source_msg_id AS message_id, question_key
                    FROM questions WHERE source_msg_id IS NOT NULL
                    UNION
                    SELECT message_id, question_key FROM question_continuations
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT source_msg_id AS message_id, question_key
                    FROM questions WHERE chat_id = ? AND source_msg_id IS NOT NULL
                    UNION
                    SELECT message_id, question_key FROM question_continuations WHERE chat_id = ?
                    """,
                    (chat_id, chat_id),
                ).fetchall()
            return {int(row["message_id"]): str(row["question_key"]) for row in rows}

    def append_question_continuation(
        self,
        question_key: str,
        chat_id: int,
        message_id: int,
        text: str,
    ) -> bool:
        """Append a related fragment once, updating a queued task's prompt too."""
        safe_text = (text or "").strip()
        if not safe_text:
            return False
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            question = conn.execute(
                "SELECT question_text, status, manual_protected, chat_id FROM questions WHERE question_key = ?",
                (question_key,),
            ).fetchone()
            if (
                question is None
                or int(question["chat_id"]) != chat_id
                or question["manual_protected"]
                or str(question["status"]).upper() in {
                    "SOLUTION_VERIFIED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN",
                    "ANSWER_RECORDED", "ACCEPTED", "EXPIRED", "CLOSED",
                }
            ):
                return False
            inserted = conn.execute(
                """
                INSERT INTO question_continuations (chat_id, message_id, question_key, text, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (chat_id, message_id, question_key, safe_text[:50000], ts),
            ).rowcount
            if not inserted:
                return False
            old_text = str(question["question_text"] or "")
            updated_text = (old_text + "\n" + safe_text).strip()[:100000]
            conn.execute(
                "UPDATE questions SET question_text = ?, updated_at = ? WHERE question_key = ?",
                (updated_text, ts, question_key),
            )
            conn.execute(
                "UPDATE tasks SET question = ?, updated_at = ? WHERE question_key = ? AND status = 'pending'",
                (updated_text, ts, question_key),
            )
            return True

    def upsert_question(
        self,
        question_key: str,
        chat_id: int,
        *,
        canonical_title: Optional[str] = None,
        slug: Optional[str] = None,
        source_msg_id: Optional[int] = None,
        question_text: Optional[str] = None,
        status: str = "DISCOVERED",
        answer: Optional[str] = None,
        recorded_answer: Optional[str] = None,
        manual_protected: bool = False,
        submission_prefix: Optional[str] = None,
    ) -> str:
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM questions WHERE question_key = ?", (question_key,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO questions (
                        question_key, chat_id, canonical_title, slug, source_msg_id,
                        reply_target_msg_id, submission_prefix, question_text, status, answer, recorded_answer,
                        manual_protected, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (question_key, chat_id, canonical_title, slug, source_msg_id, source_msg_id, submission_prefix, question_text, status, answer, recorded_answer, int(manual_protected), ts, ts),
                )
                return status

            cur_status = str(existing["status"])
            new_status = cur_status
            new_manual = bool(existing["manual_protected"]) or manual_protected
            new_rec = existing["recorded_answer"] or recorded_answer

            if new_manual or cur_status in PROTECTED_QUESTION_STATES:
                if status in {"ACCEPTED", "EXPIRED", "CLOSED"} and cur_status != "ACCEPTED":
                    new_status = status
                elif status == "ANSWER_RECORDED" and cur_status in {"DISCOVERED", "UNANSWERED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN", "SOLUTION_VERIFIED"}:
                    new_status = status
                    if existing["active_task_id"]:
                        conn.execute("UPDATE tasks SET status = 'submitted', updated_at = ? WHERE id = ? AND status IN ('submission_unknown', 'verified')", (ts, existing["active_task_id"]))
            else:
                new_status = status

            conn.execute(
                """
                UPDATE questions
                SET canonical_title = COALESCE(?, canonical_title),
                    slug = COALESCE(?, slug),
                    source_msg_id = COALESCE(?, source_msg_id),
                    reply_target_msg_id = COALESCE(?, reply_target_msg_id),
                    submission_prefix = COALESCE(?, submission_prefix),
                    question_text = COALESCE(?, question_text),
                    status = ?,
                    answer = COALESCE(?, answer),
                    recorded_answer = ?,
                    manual_protected = ?,
                    updated_at = ?
                WHERE question_key = ?
                """,
                (canonical_title, slug, source_msg_id, source_msg_id, submission_prefix, question_text, new_status, answer, new_rec, int(new_manual), ts, question_key),
            )
            return new_status

    def enqueue_task(self, question_key: str, chat_id: int, message_id: int, question_text: str, *, allow_retry: bool = False) -> Optional[int]:
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            q = conn.execute("SELECT * FROM questions WHERE question_key = ?", (question_key,)).fetchone()
            if q is None or q["manual_protected"] or q["status"] in PROTECTED_QUESTION_STATES:
                return None
            if q["status"] == "RETRY_PENDING" and not (allow_retry and q["retry_allowed"]):
                return None

            block_statuses = (
                "('pending', 'processing', 'verified', 'submission_unknown')"
                if allow_retry
                else "('pending', 'processing', 'verified', 'submitted', 'submission_unknown')"
            )
            if conn.execute(f"SELECT 1 FROM tasks WHERE question_key = ? AND status IN {block_statuses}", (question_key,)).fetchone():
                return None

            ins_msg_id = message_id
            if allow_retry and conn.execute("SELECT 1 FROM tasks WHERE chat_id = ? AND message_id = ?", (chat_id, ins_msg_id)).fetchone():
                ins_msg_id = -(int(q["attempt_count"]) + 100000 + int(q["id"]) * 100)

            cur = conn.execute(
                """
                INSERT INTO tasks (chat_id, message_id, question, question_key, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (chat_id, ins_msg_id, question_text, question_key, ts, ts),
            )
            if cur.rowcount == 0:
                return None
            tid = cur.lastrowid
            conn.execute("UPDATE questions SET status = 'UNANSWERED', active_task_id = ?, updated_at = ? WHERE question_key = ?", (tid, ts, question_key))
            return tid

    def correlate_feedback(
        self,
        chat_id: int,
        category: str,
        raw_text: str,
        *,
        reply_to_msg_id: Optional[int] = None,
        question_key: Optional[str] = None,
        retry_allowed: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = None
            if question_key:
                target = conn.execute("SELECT * FROM questions WHERE question_key = ?", (question_key,)).fetchone()
            if target is None and reply_to_msg_id:
                sent = conn.execute("SELECT question_key FROM question_sent_msgs WHERE chat_id = ? AND message_id = ?", (chat_id, reply_to_msg_id)).fetchone()
                if sent:
                    target = conn.execute("SELECT * FROM questions WHERE question_key = ?", (sent["question_key"],)).fetchone()
                if target is None:
                    continuation = conn.execute(
                        "SELECT question_key FROM question_continuations WHERE chat_id = ? AND message_id = ?",
                        (chat_id, reply_to_msg_id),
                    ).fetchone()
                    if continuation:
                        target = conn.execute(
                            "SELECT * FROM questions WHERE question_key = ?",
                            (continuation["question_key"],),
                        ).fetchone()
                if target is None:
                    target = conn.execute("SELECT * FROM questions WHERE chat_id = ? AND source_msg_id = ?", (chat_id, reply_to_msg_id)).fetchone()
            if target is None:
                cands = conn.execute(
                    "SELECT * FROM questions WHERE chat_id = ? AND status IN ('SUBMISSION_PENDING', 'SUBMISSION_UNKNOWN')",
                    (chat_id,),
                ).fetchall()
                if len(cands) != 1:
                    return None
                target = cands[0]

            q = dict(target)
            if category == "ANSWER_ACCEPTED":
                conn.execute("UPDATE questions SET status = 'ACCEPTED', feedback = ?, retry_allowed = 0, updated_at = ? WHERE question_key = ?", (raw_text[:300], ts, q["question_key"]))
            elif category == "ANSWER_RECORDED":
                conn.execute("UPDATE questions SET status = CASE WHEN status='ACCEPTED' THEN 'ACCEPTED' ELSE 'ANSWER_RECORDED' END, feedback = ?, updated_at = ? WHERE question_key = ?", (raw_text[:300], ts, q["question_key"]))
            elif category == "ANSWER_REJECTED":
                if q["status"] == "ACCEPTED" or q["manual_protected"]:
                    return q
                attempts = int(q["attempt_count"]) + 1
                can_retry = bool(retry_allowed) and attempts < 3
                conn.execute(
                    """
                    UPDATE questions
                    SET status = ?, feedback = ?, retry_allowed = ?, attempt_count = ?, updated_at = ?
                    WHERE question_key = ?
                    """,
                    (
                        "RETRY_PENDING" if can_retry else "REJECTED",
                        raw_text[:300],
                        int(can_retry),
                        attempts,
                        ts,
                        q["question_key"],
                    ),
                )
            updated = conn.execute("SELECT * FROM questions WHERE question_key = ?", (q["question_key"],)).fetchone()
            return dict(updated) if updated else None

    def migrate_non_question_pending(self) -> list[int]:
        closed: list[int] = []
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute("SELECT id, question FROM tasks WHERE status = 'pending'").fetchall():
                parsed = classify_message(row["question"])
                if parsed.category != MessageCategory.NEW_QUESTION:
                    conn.execute(
                        "UPDATE tasks SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                        (f"Closed non-question row: {parsed.category.value}", ts, row["id"]),
                    )
                    closed.append(row["id"])
        return closed

    def is_paused(self) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM agent_state WHERE key = 'paused'").fetchone()
            return bool(row and row["value"] == "1")

    def set_paused(self, paused: bool) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_state (key, value, updated_at) VALUES ('paused', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                ("1" if paused else "0", _utc_now()),
            )

    def get_agent_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_agent_state(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_state (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, _utc_now()),
            )

    def recover_orphaned_questions(self) -> list[int]:
        """Re-enqueue unanswered questions persisted before a crash interrupted enqueue."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT question_key, chat_id, source_msg_id, question_text
                FROM questions
                WHERE status = 'UNANSWERED' AND manual_protected = 0
                    AND active_task_id IS NULL AND source_msg_id IS NOT NULL
                """
            ).fetchall()
        recovered = []
        for row in rows:
            task_id = self.enqueue_task(
                str(row["question_key"]),
                int(row["chat_id"]),
                int(row["source_msg_id"]),
                str(row["question_text"] or ""),
            )
            if task_id is not None:
                recovered.append(task_id)
        return recovered

    def claim_next_task(self) -> Optional[dict[str, Any]]:
        if self.is_paused():
            return None
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'pending' AND (retry_after IS NULL OR retry_after <= ?)
                ORDER BY id ASC LIMIT 1
                """,
                (ts,),
            ).fetchone()
            if row is None:
                return None
            changed = conn.execute(
                "UPDATE tasks SET status = 'processing', retry_after = NULL, updated_at = ? WHERE id = ? AND status = 'pending'",
                (ts, row["id"]),
            ).rowcount
            if changed != 1:
                return None
            out = dict(row)
            out["status"] = "processing"
            return out

    def record_outbound_message(self, question_key: str, chat_id: int, message_id: int, task_id: Optional[int] = None) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO question_sent_msgs (chat_id, message_id, question_key, task_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (chat_id, message_id, question_key, task_id, _utc_now()),
            )

    def recover_interrupted(self) -> tuple[int, int]:
        """Reset crashed `processing` / `PROCESSING` rows while preserving `submission_unknown` intact."""
        ts = _utc_now()
        with self.connect() as conn:
            t_cnt = conn.execute("UPDATE tasks SET status = 'pending', updated_at = ? WHERE status = 'processing'", (ts,)).rowcount
            q_cnt = conn.execute("UPDATE questions SET status = 'UNANSWERED', updated_at = ? WHERE status = 'PROCESSING' AND manual_protected = 0", (ts,)).rowcount
            return t_cnt, q_cnt

    def list_questions(self) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM questions").fetchall()
            return {row["question_key"]: dict(row) for row in rows}

    def update_task_status(self, task_id: int, status: str, *, answer: Optional[str] = None, error: Optional[str] = None, verified: bool = False) -> None:
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, answer = COALESCE(?, answer), error = COALESCE(?, error),
                    verified = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, answer, error, int(verified), ts, task_id),
            )

    def save_task_solution(
        self,
        task_id: int,
        *,
        answer: str,
        provider: str,
        model: str,
        verification_evidence: str,
        confidence: float,
        verified: bool,
    ) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                """
                UPDATE tasks
                SET answer = ?, provider = ?, model = ?, verification_evidence = ?,
                    confidence = ?, verified = ?, status = ?, updated_at = ?
                WHERE id = ? AND status = 'processing'
                """,
                (
                    answer,
                    provider,
                    model,
                    verification_evidence[:4000],
                    confidence,
                    int(verified),
                    "verified" if verified else "verification_failed",
                    _utc_now(),
                    task_id,
                ),
            ).rowcount
            if changed != 1:
                raise RuntimeError(f"Task {task_id} was not in processing state while saving solution")

    def record_attempt(
        self,
        task_id: int,
        *,
        provider: str,
        model: str,
        attempt: int,
        effort: str,
        duration: float,
        accepted: bool,
        reason: Optional[str] = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO attempts (task_id, provider, model, attempt, effort, duration, accepted, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, provider, model, attempt, effort, max(0.0, duration), int(accepted), (reason or "")[:500] or None, _utc_now()),
            )

    def defer_task(self, task_id: int, error: str, *, delay_seconds: int, max_retries: int = 3) -> bool:
        from datetime import timedelta

        ts = datetime.now(timezone.utc)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT retry_count FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return False
            retries = int(row["retry_count"]) + 1
            status = "pending" if retries <= max_retries else "failed"
            retry_at = (ts + timedelta(seconds=max(1, delay_seconds))).isoformat() if status == "pending" else None
            conn.execute(
                """
                UPDATE tasks
                SET retry_count = ?, status = ?, retry_after = ?, error = ?, updated_at = ?
                WHERE id = ?
                """,
                (retries, status, retry_at, error[:1000], ts.isoformat(), task_id),
            )
            return status == "pending"

    def list_tasks(self, *, limit: int = 20, status: Optional[str] = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status, max(1, min(limit, 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY id DESC LIMIT ?",
                    (max(1, min(limit, 200)),),
                ).fetchall()
            return [dict(row) for row in rows]

    def record_discovery_run(
        self,
        chat_id: int,
        command: str,
        *,
        message_id: Optional[int] = None,
        status: str = "sent",
        error: Optional[str] = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO discovery_runs (chat_id, command, message_id, status, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (chat_id, command, message_id, status, (error or "")[:500] or None, _utc_now()),
            )

    def update_question_status(self, question_key: str, status: str, *, answer: Optional[str] = None, feedback: Optional[str] = None) -> None:
        ts = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE questions
                SET status = ?, answer = COALESCE(?, answer), feedback = COALESCE(?, feedback), updated_at = ?
                WHERE question_key = ?
                """,
                (status, answer, feedback, ts, question_key),
            )
