"""Persistent immutable public repository registry."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from kit.github_policy import GitHubRepoRecord


class GitHubRegistry:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)

    def initialize(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repositories (
                    repo_id INTEGER PRIMARY KEY,
                    owner TEXT NOT NULL,
                    name TEXT NOT NULL,
                    task_id INTEGER NOT NULL,
                    visibility TEXT NOT NULL,
                    url TEXT NOT NULL
                )
                """
            )

    def register(self, rec: GitHubRepoRecord) -> None:
        if rec.visibility != "public":
            raise PermissionError("Private repository registration blocked")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO repositories VALUES (?, ?, ?, ?, ?, ?)",
                (rec.repo_id, rec.owner, rec.name, rec.task_id, rec.visibility, rec.url),
            )

    def get(self, repo_id: int) -> GitHubRepoRecord | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM repositories WHERE repo_id=?", (repo_id,)).fetchone()
        if not row:
            return None
        return GitHubRepoRecord(row[0], row[1], row[2], row[3], row[4], row[5])
