"""17-step-style public upload gate backed by repository scanners."""

from __future__ import annotations

from pathlib import Path

from kit.telegram_policy import contains_secret, scan_text_for_violations
from kit.sandbox_policy import check_path_safety


FORBIDDEN_SUFFIXES = {".pem", ".key", ".env", ".session"}
FORBIDDEN_NAMES = {"id_rsa", "id_ed25519", ".env", "telegram.env", "github.env"}


def scan_upload_tree(root: Path) -> list[str]:
    root = root.resolve(strict=False)
    findings: list[str] = []
    for path in root.rglob("*"):
        if path.is_symlink():
            findings.append(f"symlink:{path}")
            continue
        check_path_safety(path, [root])
        rel = path.relative_to(root).as_posix()
        if path.is_file():
            if path.name in FORBIDDEN_NAMES or path.suffix.lower() in FORBIDDEN_SUFFIXES:
                findings.append(f"forbidden-file:{rel}")
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if contains_secret(text) or scan_text_for_violations(text):
                findings.append(f"secret-or-pii:{rel}")
    return findings
