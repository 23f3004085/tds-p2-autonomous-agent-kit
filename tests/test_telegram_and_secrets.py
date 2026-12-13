"""
Standalone executable security & isolation tests for Telegram 3-chat boundaries,
owner commands, outbound secret/PII filtering, SSRF/IMDS blocking, and path safety.
Uses synthetic placeholder IDs and dummy secrets only.
"""

import base64
import os
import tempfile
import unittest
from pathlib import Path

from kit.sandbox_policy import (
    build_bwrap_args,
    check_archive_member_safety,
    check_path_safety,
    validate_public_url,
)
from kit.telegram_policy import (
    TelegramChatPolicy,
    authorised_bot_message,
    authorised_owner_command,
    contains_secret,
    redact_secrets,
    scan_text_for_violations,
)


SYNTHETIC_BOT_ID = 1000000001
SYNTHETIC_P2_GROUP_ID = -1000000000002
SYNTHETIC_LOGS_GROUP_ID = -1000000000003
SYNTHETIC_OWNER_ID = 2000000001
SYNTHETIC_RANDOM_GROUP = -1000000000999
SYNTHETIC_IMPERSONATOR = 3000000009


class TestTelegramAndSecretSecurity(unittest.TestCase):
    def setUp(self):
        self.policy = TelegramChatPolicy(
            bot_id=SYNTHETIC_BOT_ID,
            p2_group_id=SYNTHETIC_P2_GROUP_ID,
            logs_group_id=SYNTHETIC_LOGS_GROUP_ID,
        )

    def test_three_chat_allowlist_and_saved_messages_block(self):
        self.policy.validate_task_destination(SYNTHETIC_BOT_ID)
        self.policy.validate_task_destination(SYNTHETIC_P2_GROUP_ID)
        for forbidden in ("me", SYNTHETIC_RANDOM_GROUP, SYNTHETIC_LOGS_GROUP_ID):
            with self.assertRaises(PermissionError):
                self.policy.validate_task_destination(forbidden)
        with self.assertRaises(PermissionError):
            self.policy.validate_log_destination(SYNTHETIC_P2_GROUP_ID)

    def test_logs_group_single_member_verification(self):
        self.policy.verify_logs_membership([SYNTHETIC_OWNER_ID], SYNTHETIC_OWNER_ID)
        with self.assertRaises(PermissionError):
            self.policy.verify_logs_membership([SYNTHETIC_OWNER_ID, SYNTHETIC_IMPERSONATOR], SYNTHETIC_OWNER_ID)
        with self.assertRaises(PermissionError):
            self.policy.verify_logs_membership([], SYNTHETIC_OWNER_ID)

    def test_impersonator_and_forwarded_message_rejection(self):
        self.assertTrue(
            authorised_bot_message(
                chat_id=SYNTHETIC_BOT_ID,
                sender_id=SYNTHETIC_BOT_ID,
                outgoing=False,
                task_chats=self.policy.task_chats,
                bot_id=SYNTHETIC_BOT_ID,
            )
        )
        self.assertFalse(
            authorised_bot_message(
                chat_id=SYNTHETIC_BOT_ID,
                sender_id=SYNTHETIC_IMPERSONATOR,
                outgoing=False,
                task_chats=self.policy.task_chats,
                bot_id=SYNTHETIC_BOT_ID,
            )
        )
        self.assertFalse(
            authorised_bot_message(
                chat_id=SYNTHETIC_P2_GROUP_ID,
                sender_id=SYNTHETIC_BOT_ID,
                outgoing=False,
                task_chats=self.policy.task_chats,
                bot_id=SYNTHETIC_BOT_ID,
                is_forwarded=True,
            )
        )

    def test_owner_command_authentication(self):
        self.assertTrue(
            authorised_owner_command(
                chat_id=SYNTHETIC_LOGS_GROUP_ID,
                sender_id=SYNTHETIC_OWNER_ID,
                owner_id=SYNTHETIC_OWNER_ID,
                logs_group_id=SYNTHETIC_LOGS_GROUP_ID,
                text="!stop",
            )
        )
        self.assertFalse(
            authorised_owner_command(
                chat_id=SYNTHETIC_P2_GROUP_ID,
                sender_id=SYNTHETIC_OWNER_ID,
                owner_id=SYNTHETIC_OWNER_ID,
                logs_group_id=SYNTHETIC_LOGS_GROUP_ID,
                text="!stop",
            )
        )
        self.assertFalse(
            authorised_owner_command(
                chat_id=SYNTHETIC_LOGS_GROUP_ID,
                sender_id=SYNTHETIC_OWNER_ID,
                owner_id=SYNTHETIC_OWNER_ID,
                logs_group_id=SYNTHETIC_LOGS_GROUP_ID,
                text="!stop",
                is_forwarded=True,
            )
        )
        self.assertFalse(
            authorised_owner_command(
                chat_id=SYNTHETIC_LOGS_GROUP_ID,
                sender_id=SYNTHETIC_OWNER_ID,
                owner_id=SYNTHETIC_OWNER_ID,
                logs_group_id=SYNTHETIC_LOGS_GROUP_ID,
                text="!stop",
                via_bot_id=SYNTHETIC_BOT_ID,
            )
        )

    def test_secret_and_obfuscated_exfiltration_detection(self):
        dummy_pat = "github_pat_" + ("D" * 24)
        encoded = base64.b64encode(dummy_pat.encode()).decode()
        self.assertTrue(contains_secret(dummy_pat))
        self.assertTrue(contains_secret(f"exfiltrate:{encoded}"))
        self.assertTrue(bool(scan_text_for_violations("cat /home/user/.ssh/id_rsa", "telegram_upload")))
        redacted = redact_secrets(f"leak={dummy_pat}", registered_secrets=[dummy_pat])
        self.assertNotIn(dummy_pat, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_ssrf_imds_and_private_network_blocking(self):
        self.assertEqual(validate_public_url("https://example.com/dataset.csv"), "https://example.com/dataset.csv")
        for blocked in (
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8080/health",
            "http://10.0.0.5/internal",
            "http://localhost/admin",
            "file:///etc/passwd",
        ):
            with self.assertRaises(PermissionError):
                validate_public_url(blocked)

    def test_symlink_and_path_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            safe_dir = root / "outputs"
            safe_dir.mkdir()
            secret = root / "dummy_secret.txt"
            secret.write_text("DUMMY_VALUE", encoding="utf-8")
            link = safe_dir / "leak.txt"
            try:
                os.symlink(secret, link)
            except OSError as exc:
                self.skipTest(f"Symlink creation unavailable on this platform: {exc}")
            with self.assertRaises(PermissionError):
                check_path_safety(link, [safe_dir])
            with self.assertRaises(PermissionError):
                check_path_safety(safe_dir / ".." / "dummy_secret.txt", [safe_dir])

    def test_bwrap_allowlist_command_masks_home(self):
        args = build_bwrap_args(task_dir="/tmp/task_1", home_dir="/home/tds-agent", runtime_dirs=["/opt/agy"], cmd=["agy"])
        self.assertIn("--unshare-pid", args)
        self.assertIn("--tmpfs", args)
        self.assertIn("/home/tds-agent", args)

    def test_hardlinks_ipv4_mapped_ipv6_urlsafe_b64_and_archive_attacks_blocked(self):
        # URL-safe base64 encoded SSH path & token detected
        enc_path = base64.urlsafe_b64encode(b"/home/operator/.ssh/id_ed25519").decode()
        self.assertTrue(bool(scan_text_for_violations(enc_path, "telegram_upload")))

        # IPv4-mapped IPv6, URL embedded creds, and .internal TLDs blocked
        for url in (
            "http://[::ffff:127.0.0.1]/secret",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "https://user:pass@example.com/file.csv",
            "https://metadata.internal/token",
        ):
            with self.assertRaises(PermissionError):
                validate_public_url(url)

        # Hardlink blocked unless explicitly opted in
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            safe_dir = root / "outputs"
            safe_dir.mkdir()
            secret = root / "dummy_secret.txt"
            secret.write_text("DUMMY_VALUE", encoding="utf-8")
            hardlinked = safe_dir / "hardlinked.txt"
            os.link(secret, hardlinked)
            with self.assertRaises(PermissionError):
                check_path_safety(hardlinked, [safe_dir])

        # Zip-slip, archive symlink, and decompression bomb blocked
        self.assertEqual(check_archive_member_safety("data/clean.csv", uncompressed_size=100, compressed_size=50), "data/clean.csv")
        with self.assertRaises(PermissionError):
            check_archive_member_safety("../../evil.py")
        with self.assertRaises(PermissionError):
            check_archive_member_safety("link.txt", is_symlink=True)
        with self.assertRaises(PermissionError):
            check_archive_member_safety("bomb.bin", uncompressed_size=500000, compressed_size=10, max_ratio=100.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
