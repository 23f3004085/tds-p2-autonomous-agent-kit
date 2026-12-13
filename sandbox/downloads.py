"""Restricted download command through isolated proxy."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from kit.sandbox_policy import resolve_and_validate_url


def download_public_file(url: str, destination: Path, *, timeout_seconds: float = 30.0) -> Path:
    resolved, _ = resolve_and_validate_url(url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    proxy = os.environ.get("TDS_HTTP_PROXY")
    env = dict(os.environ)
    if proxy:
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
    proc = subprocess.run(
        ["curl", "--fail", "--location", "--proto", "=http,https", "--max-time", str(timeout_seconds), "--output", str(destination), resolved],
        capture_output=True,
        text=True,
        timeout=timeout_seconds + 5,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError("Restricted download failed: " + proc.stderr[:300])
    return destination
