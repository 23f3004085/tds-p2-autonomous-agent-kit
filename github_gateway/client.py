"""Public-only GitHub client."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from kit.github_policy import PublicGitHubPolicy, GitHubRepoRecord
from github_gateway.registry import GitHubRegistry
from github_gateway.scanner import scan_upload_tree


class GitHubGateway:
    def __init__(self, policy: PublicGitHubPolicy, registry: GitHubRegistry) -> None:
        self.policy = policy
        self.registry = registry

    def create_public_repo(self, *, name: str, task_id: int) -> GitHubRepoRecord:
        self.policy.validate_creation(name=name, private=False, task_id=task_id)
        env = dict(os.environ)
        token = env.pop("GITHUB_WRITE_TOKEN", None)
        proc = subprocess.run(
            ["python", "github_gateway/creator_worker.py"],
            input='{"action":"create_public_repo","name":"%s","private":false}' % name.replace('"', ""),
            text=True,
            capture_output=True,
            timeout=30,
            env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError("Public repository creation worker failed")
        import json
        data = json.loads(proc.stdout)
        if not data.get("ok") or data["visibility"] != "public":
            raise PermissionError("Public repository creation not confirmed")
        rec = GitHubRepoRecord(
            repo_id=int(data["repo_id"]),
            owner=data["owner"],
            name=data["name"],
            task_id=task_id,
            visibility="public",
            url=data["url"],
        )
        self.policy.register(rec)
        self.registry.register(rec)
        return rec

    def push_public_repo(self, *, repo_id: int, owner: str, name: str, task_id: int, worktree: Path) -> None:
        rec = self.registry.get(repo_id)
        if rec is None:
            raise PermissionError("Unregistered repository blocked")
        rec = self.policy.validate_write(
            repo_id=repo_id,
            owner=owner,
            name=name,
            visibility="public",
            current_task_id=task_id,
            files=[p.relative_to(worktree).as_posix() for p in worktree.rglob("*") if p.is_file()],
        )
        findings = scan_upload_tree(worktree)
        if findings:
            raise PermissionError("Upload blocked: " + "; ".join(findings[:10]))
        token = os.environ.get("GITHUB_WRITE_TOKEN")
        if not token:
            raise RuntimeError("GITHUB_WRITE_TOKEN unavailable")
        askpass = worktree.parent / f".git-askpass-{task_id}"
        askpass.write_text("#!/bin/sh\ncase \"$1\" in *Username*) echo \"x-access-token\";; *) printf '%s\n' \"$GITHUB_WRITE_TOKEN\";; esac\n", encoding="utf-8")
        askpass.chmod(0o700)
        env = dict(os.environ)
        env["GITHUB_WRITE_TOKEN"] = token
        env["GIT_ASKPASS"] = str(askpass)
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            subprocess.run(["git", "-C", str(worktree), "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", "push", "origin", "HEAD"], capture_output=True, text=True, timeout=60, env=env)
        finally:
            askpass.unlink(missing_ok=True)
