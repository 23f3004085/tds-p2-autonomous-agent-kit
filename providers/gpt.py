"""OpenAI/Codex subscription adapter.

This adapter is intentionally unavailable unless a real Codex CLI and Docker
runtime are present. It never falls back to paid API authentication.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from typing import Optional


class GPTProviderError(RuntimeError):
    pass


class GPTProvider:
    def __init__(self, model: str = "gpt-6.2-sol") -> None:
        self.model = model

    async def solve(self, prompt: str, *, effort: str, deadline_seconds: float) -> str:
        exe = os.environ.get("CODEX_CLI", "codex")
        if shutil.which(exe) is None:
            raise GPTProviderError("Codex CLI unavailable; install/authenticate CODEX_CLI only through subscription login")
        if shutil.which("docker") is None:
            raise GPTProviderError("Docker unavailable; GPT solving is blocked until isolated container runtime exists")
        proc = await asyncio.create_subprocess_exec(
            "docker", "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "-e", f"PRIMARY_MODEL={self.model}", "-e", f"EFFORT={effort}",
            "tds-codex:1.0", "app-server", "--stdio",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            payload = (prompt + "\n").encode("utf-8")
            out, err = await asyncio.wait_for(proc.communicate(payload), timeout=max(1.0, deadline_seconds))
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise GPTProviderError("GPT provider deadline exceeded")
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0:
            raise GPTProviderError("Codex container failed: " + err.decode("utf-8", "replace")[:500])
        text = out.decode("utf-8", "replace").strip()
        if not text:
            raise GPTProviderError("Codex returned an empty response")
        return text
