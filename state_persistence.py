"""Authenticated encryption helpers for lifecycle database artifacts."""

from __future__ import annotations

import argparse
import os
import sqlite3
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class StatePersistenceError(RuntimeError):
    pass


def _cipher(key: str) -> Fernet:
    if not key:
        raise StatePersistenceError("TDS_STATE_ENCRYPTION_KEY is required")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise StatePersistenceError("TDS_STATE_ENCRYPTION_KEY is invalid") from exc


def encrypt_database(database: Path, destination: Path, key: str) -> None:
    """Create an authenticated, encrypted SQLite snapshot without a plaintext copy on disk."""
    if not database.is_file():
        raise StatePersistenceError("Lifecycle database does not exist")
    cipher = _cipher(key)
    source = sqlite3.connect(database)
    snapshot = sqlite3.connect(":memory:")
    canonical_fd, canonical_name = tempfile.mkstemp(prefix=".snapshot-", dir=database.parent)
    os.close(canonical_fd)
    canonical = Path(canonical_name)
    try:
        source.backup(snapshot)
        os.chmod(canonical, 0o600)
        disk_snapshot = sqlite3.connect(canonical)
        try:
            snapshot.backup(disk_snapshot)
            disk_snapshot.execute("PRAGMA journal_mode = DELETE")
            plaintext = disk_snapshot.serialize()
        finally:
            disk_snapshot.close()
        encrypted = cipher.encrypt(plaintext)
    except sqlite3.DatabaseError as exc:
        raise StatePersistenceError("Could not snapshot the lifecycle database") from exc
    finally:
        snapshot.close()
        source.close()
        canonical.unlink(missing_ok=True)
        Path(f"{canonical}-wal").unlink(missing_ok=True)
        Path(f"{canonical}-shm").unlink(missing_ok=True)

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".state-", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


def decrypt_database(source: Path, database: Path, key: str) -> None:
    """Restore only an authenticated, structurally valid SQLite snapshot."""
    if not source.is_file():
        raise StatePersistenceError("Encrypted lifecycle artifact does not exist")
    cipher = _cipher(key)
    try:
        plaintext = cipher.decrypt(source.read_bytes())
    except InvalidToken as exc:
        raise StatePersistenceError("Lifecycle artifact authentication failed") from exc

    memory = sqlite3.connect(":memory:")
    try:
        memory.deserialize(plaintext)
        result = memory.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise StatePersistenceError("Lifecycle artifact failed SQLite integrity validation")

        database.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=".lifecycle-", dir=database.parent)
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            os.chmod(temporary, 0o600)
            restored = sqlite3.connect(temporary)
            try:
                memory.backup(restored)
            finally:
                restored.close()
            os.replace(temporary, database)
            os.chmod(database, 0o600)
        finally:
            temporary.unlink(missing_ok=True)
    except sqlite3.DatabaseError as exc:
        raise StatePersistenceError("Lifecycle artifact is not a valid SQLite database") from exc
    finally:
        memory.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Encrypt or restore the lifecycle state artifact")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("encrypt", "decrypt"):
        command = commands.add_parser(name)
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    key = os.environ.get("TDS_STATE_ENCRYPTION_KEY", "")
    if args.command == "encrypt":
        encrypt_database(args.source, args.destination, key)
        print("Lifecycle state encrypted.")
    else:
        decrypt_database(args.source, args.destination, key)
        print("Lifecycle state restored and integrity-checked.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except StatePersistenceError as exc:
        raise SystemExit(f"STATE BLOCKER: {exc}") from exc
