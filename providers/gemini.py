"""Antigravity/Gemini subscription CLI adapter."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

from kit.sandbox_policy import build_bwrap_args


class GeminiProviderError(RuntimeError):
    pass


class GeminiProvider:
    def __init__(self, model: str = "gemini-4-hydrogen-high") -> None:
        self.model = model

    async def solve(self, prompt: str, *, effort: str, deadline_seconds: float, task_dir: Path) -> str:
        exe = os.environ.get("ANTIGRAVITY_CLI", "agy")
        resolved = shutil.which(exe)
        if resolved is None:
            raise GeminiProviderError("Antigravity/Gemini CLI unavailable")

        cmd = [
            resolved, "--print", "--disable-slash-commands",
            "--model", self.model, "--effort", effort,
            "--sandbox", "--add-dir", str(task_dir),
            "--output-format", "text",
        ]

        clean_env = {k: v for k, v in os.environ.items() if k not in {
            "TELEGRAM_API_ID", "TELEGRAM_API_HASH", "GITHUB_CREATE_TOKEN",
            "GITHUB_WRITE_TOKEN", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
        }}
        clean_env.pop("OPENAI_API_KEY", None)
        clean_env.pop("GOOGLE_API_KEY", None)
        if sys.platform.startswith("linux"):
            if shutil.which("bwrap") is None:
                raise GeminiProviderError("bwrap unavailable; OS-isolated Gemini execution is blocked")
            cmd = build_bwrap_args(
                task_dir=str(task_dir),
                home_dir=str(Path.home()),
                runtime_dirs=[str(Path(resolved).parent)],
                cmd=cmd,
            )
        elif sys.platform == "darwin":
            raise GeminiProviderError("sandbox-exec adapter not configured; refuse to run Gemini unsandboxed")
        else:
            raise GeminiProviderError("No supported OS sandbox for Gemini on this platform")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(task_dir),
            env=clean_env,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(prompt.encode("utf-8")),
                timeout=max(1.0, deadline_seconds),
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise GeminiProviderError("Gemini provider deadline exceeded")
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode != 0:
            raise GeminiProviderError("Gemini CLI failed: " + err.decode("utf-8", "replace")[:500])
        text = out.decode("utf-8", "replace").strip()
        if not text:
            raise GeminiProviderError("Gemini returned an empty response")
        return text
