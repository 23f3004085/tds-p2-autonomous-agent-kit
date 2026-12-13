"""Offline Docker code executor."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path


class SandboxUnavailable(RuntimeError):
    pass


class DockerExecutor:
    def __init__(self, image: str = "tds-sandbox:1.0") -> None:
        self.image = image

    async def run(self, command: list[str], *, workdir: Path, timeout_seconds: float = 60.0) -> tuple[int, str, str]:
        if shutil.which("docker") is None:
            raise SandboxUnavailable("Docker unavailable; untrusted code execution is blocked")
        workdir.mkdir(parents=True, exist_ok=True)
        cmd = [
            "docker", "run", "--rm",
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true",
            "--pids-limit", "128",
            "--memory", "512m",
            "--cpus", "1",
            "--user", "10001:10001",
            "-v", f"{workdir}:/work:ro",
            "-w", "/work",
            self.image,
            *command,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise TimeoutError("Sandbox execution deadline exceeded")
        return proc.returncode, out.decode("utf-8", "replace")[:10000], err.decode("utf-8", "replace")[:10000]
