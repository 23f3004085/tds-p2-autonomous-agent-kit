"""Creation-only subprocess with GITHUB_CREATE_TOKEN."""

from __future__ import annotations

import json
import os
import sys

import requests


def main() -> int:
    req = json.loads(sys.stdin.read())
    if req.get("action") != "create_public_repo":
        print(json.dumps({"ok": False, "error": "unsupported action"}))
        return 2
    if req.get("private") is not False:
        print(json.dumps({"ok": False, "error": "private repository blocked"}))
        return 2
    token = os.environ.get("GITHUB_CREATE_TOKEN")
    if not token:
        print(json.dumps({"ok": False, "error": "GITHUB_CREATE_TOKEN unavailable"}))
        return 3
    name = str(req.get("name") or "")
    if not name or len(name) > 61:
        print(json.dumps({"ok": False, "error": "invalid repository name"}))
        return 2
    r = requests.post(
        "https://api.github.com/user/repos",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        json={"name": name, "private": False},
        timeout=20,
    )
    if r.status_code not in (200, 201):
        print(json.dumps({"ok": False, "error": "GitHub creation failed", "status": r.status_code}))
        return 1
    data = r.json()
    print(json.dumps({
        "ok": True,
        "repo_id": data["id"],
        "owner": data["owner"]["login"],
        "name": data["name"],
        "visibility": "public" if not data["private"] else "private",
        "url": data["html_url"],
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
