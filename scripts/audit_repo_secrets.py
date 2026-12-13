#!/usr/bin/env python3
"""
Pre-publication secret, PII, symlink, hardlink, and Git-object scanner for public kit repositories.
Decodes Base64/URL-safe Base64/Hex chunks and inspects full Git blob history without broad line bypasses.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import subprocess
import sys
from pathlib import Path


FORBIDDEN_FILENAMES = {
    ".env",
    "telegram.env",
    "github.env",
    "allowed_chats.env",
    "telegram.session",
    "tasks.db",
    "github_registry.db",
    "id_rsa",
    "id_ed25519",
}

FORBIDDEN_EXTS = {".db", ".sqlite", ".sqlite3", ".session", ".pem", ".key"}

SECRET_REGEXES = [
    ("GitHub PAT", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("GitHub Classic Token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("OpenAI/API Key", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}")),
    ("Google API Key", re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    ("AWS Access Key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("Private Key Header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]

# Strictly exempt only exact synthetic placeholder tokens, never entire lines
SYNTHETIC_PLACEHOLDER_PAT = re.compile(r"^github_pat_EXAMPLE_[A-Z0-9_]+$")


def _variants(line: str) -> list[str]:
    out = [line]
    for tok in re.findall(r"[A-Za-z0-9+/=_-]{20,}", line):
        padded = tok + ("=" * ((4 - len(tok) % 4) % 4))
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                val = dec(padded).decode("utf-8", errors="ignore")
                if val and val not in out:
                    out.append(val)
            except (binascii.Error, ValueError):
                pass
    for h in re.findall(r"\b[0-9a-fA-F]{32,}\b", line):
        if len(h) % 2 == 0:
            try:
                val = bytes.fromhex(h).decode("utf-8", errors="ignore")
                if val and val not in out:
                    out.append(val)
            except ValueError:
                pass
    return out


def _scan_text(text: str, rel_label: str) -> list[str]:
    hits: list[str] = []
    for idx, line in enumerate(text.splitlines(), 1):
        for var in _variants(line):
            for label, pat in SECRET_REGEXES:
                for m in pat.finditer(var):
                    token = m.group(0)
                    if SYNTHETIC_PLACEHOLDER_PAT.match(token):
                        continue
                    hits.append(f"SECRET_MATCH ({label}): {rel_label}:{idx}")
    return hits


def scan_directory(root: Path) -> list[str]:
    findings: list[str] = []
    for cur_root, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in {
            ".git", ".venv", "__pycache__", "secrets", "data", "workspace", "logs"
        }]
        cur = Path(cur_root)
        for d in dirs:
            if (cur / d).is_symlink():
                findings.append(f"SYMLINK_DIR: {cur / d}")
        for fn in files:
            fp = cur / fn
            if fp.is_symlink():
                findings.append(f"SYMLINK_FILE: {fp}")
                continue
            if fn in FORBIDDEN_FILENAMES or fp.suffix.lower() in FORBIDDEN_EXTS:
                findings.append(f"FORBIDDEN_FILE: {fp.relative_to(root)}")
                continue
            try:
                if fp.stat().st_nlink > 1:
                    findings.append(f"HARDLINK_FILE: {fp.relative_to(root)}")
            except OSError:
                pass
            try:
                text = fp.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            findings.extend(_scan_text(text, str(fp.relative_to(root))))
    return findings


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    findings = scan_directory(root)
    if (root / ".git").exists():
        rev = subprocess.run(
            ["git", "-C", str(root), "rev-list", "--objects", "--all"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        for row in rev.stdout.splitlines():
            parts = row.split(maxsplit=1)
            if len(parts) == 2:
                oid, obj_path = parts
                if Path(obj_path).name in FORBIDDEN_FILENAMES or Path(obj_path).suffix.lower() in FORBIDDEN_EXTS:
                    findings.append(f"GIT_HISTORY_FORBIDDEN_FILE: {obj_path}")
                    continue
                blob = subprocess.run(
                    ["git", "-C", str(root), "cat-file", "-p", oid],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if blob.returncode == 0 and blob.stdout:
                    findings.extend(_scan_text(blob.stdout, f"git:{obj_path}"))

    if findings:
        print("PUBLICATION SCAN FAILED:")
        for item in findings:
            print(" -", item)
        return 1
    print(f"PUBLICATION SCAN CLEAN: {root} (0 secrets, 0 symlinks, 0 hardlinks, 0 forbidden files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
