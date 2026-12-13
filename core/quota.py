"""Fail-closed subscription quota probes."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Optional


def _parse_quota(output: str) -> dict[str, object]:
    five = re.search(r"(?:5h|five[-_ ]hour)[^0-9]{0,20}([0-9]{1,3}(?:\.[0-9]+)?)%", output, re.I)
    weekly = re.search(r"(?:weekly|week)[^0-9]{0,20}([0-9]{1,3}(?:\.[0-9]+)?)%", output, re.I)
    if not five or not weekly:
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    return {
        "available": True,
        "five_hour_used_pct": float(five.group(1)),
        "weekly_used_pct": float(weekly.group(1)),
    }


def check_gpt(timeout_seconds: float = 15.0) -> dict[str, object]:
    exe = os.environ.get("CODEX_CLI", "codex")
    try:
        proc = subprocess.run([exe, "quota"], capture_output=True, text=True, timeout=timeout_seconds)
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    if proc.returncode != 0:
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    return _parse_quota(proc.stdout + "\n" + proc.stderr)


def check_gemini(timeout_seconds: float = 15.0) -> dict[str, object]:
    exe = os.environ.get("ANTIGRAVITY_CLI", "agy")
    try:
        proc = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=timeout_seconds)
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    if proc.returncode != 0:
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    text = proc.stdout + "\n" + proc.stderr
    if "gemini-4-hydrogen-high" not in text:
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    # CLI only exposes model availability locally; explicit subscription quota metrics are
    # intentionally absent until the CLI reports them, so fail closed.
    metrics = os.environ.get("TDS_GEMINI_QUOTA_METRICS")
    if not metrics:
        return {"available": False, "five_hour_used_pct": None, "weekly_used_pct": None}
    return _parse_quota(metrics)
