# Deployment Runbook

## GitHub Actions: scheduled, bounded polling

The workflow in [`.github/workflows/agent.yml`](.github/workflows/agent.yml) runs on a five-minute cron and supports `workflow_dispatch` from the default branch. GitHub may delay, skip, or coalesce scheduled work; the agent therefore checkpoints message IDs and reads Telegram history after each run instead of assuming exact schedule timing. Runs share one concurrency group, have a ten-minute job timeout, and the agent's default `--once` limit is eight minutes.

The workflow is dry-run by default. For standard GitHub-hosted runner minutes to remain free at this cadence, the repository must be public; GitHub documents public-repository standard runner usage as free, while private repositories use included quotas that a five-minute schedule can exceed ([GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)). Public workflow logs are visible to repository readers, so the workflow deliberately avoids echoing message text and answers. The encrypted state artifact is not plaintext, but repository visibility and artifact retention/size limits still apply.

The workflow does not install or authenticate AI provider CLIs, and it cannot make a Telegram account or provider subscription available by itself. Do not treat a green workflow as evidence that solving or live submissions work.

### Setup and required GitHub Secrets

1. Enable GitHub Actions for the repository. Do not put Telegram messages, answers, databases, or session data in the repository or workflow logs.
2. In **Settings → Secrets and variables → Actions → New repository secret**, add:

   | Secret | Purpose |
   |---|---|
   | `TELEGRAM_API_ID` | Telegram application API ID |
   | `TELEGRAM_API_HASH` | Telegram application API hash |
   | `TG_SESSION` | Authorized Telethon StringSession (see below) |
   | `TDS_OWNER_ID` | Telegram account/user ID that owns the session |
   | `TDS_BOT_ID` | Verified official TDS bot ID |
   | `TDS_P2_GROUP_ID` | Authorized Project 2 chat ID |
   | `TDS_LOGS_GROUP_ID` | Verified private one-member logs group ID (required by the workflow) |
   | `TDS_STATE_ENCRYPTION_KEY` | Fernet key used to encrypt lifecycle artifacts |

   Use actual IDs from a trusted source; the example IDs in this repository are placeholders. Keep provider credentials out of these secrets unless their supported CLI and subscription authentication model has been verified; API-key fallback is not implemented.

3. Generate an encryption key locally, without committing it:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Copy the output directly into the `TDS_STATE_ENCRYPTION_KEY` secret. Keep this key stable and retain a secure backup. Losing or rotating it makes the previous state artifact unreadable; the workflow deliberately fails rather than starting with empty state.

### Telegram StringSession

Authenticate locally only after you choose to authorize this Telegram account. First configure `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` in the ignored local `secrets/telegram.env`, then run:

```bash
python telegram_auth.py
python telegram_auth.py --export-string-session
gh secret set TG_SESSION < secrets/telegram.string
```

The export writes the bearer-like session to `secrets/telegram.string` with mode `0600`; it never prints the session. The `gh secret set` command streams it directly to GitHub without displaying it. Alternatively, add the value through **Settings → Secrets and variables → Actions** using a private local editor/clipboard flow. Delete the exported file after confirming the secret is saved. The Actions workflow uses Telethon `StringSession`, checks authorization non-interactively, and does not create a session file. Local continuous mode still supports the existing `secrets/telegram.session` file.

Application allowlists do not change the account-wide capabilities of a Telegram user session on Telegram's servers. The workflow only processes configured task chats and the optional verified owner/logs chat, but the session itself remains an account credential.

### Provider availability and limitations

The repository supports subscription CLI adapters only:

| Provider | Required runtime | Current limitation |
|---|---|---|
| GPT primary | `codex` CLI, authenticated subscription, Docker, and `tds-codex:1.0` image | The GitHub workflow does not install or authenticate Codex; `scripts/build_images.sh` does not build the Codex image. |
| Gemini fallback | `agy` CLI, authenticated subscription, Linux `bwrap`, and readable 5-hour/weekly quota metrics | The workflow does not install or authenticate Antigravity. `check_gemini()` fails closed unless `TDS_GEMINI_QUOTA_METRICS` supplies both quota values. |

The workflow prints whether `codex`, `agy`, `docker`, and `bwrap` are present on that runner. A missing CLI, image, authentication, or quota reading prevents solving; no paid API or automatic API-key fallback is attempted. This repository has not established that either subscription CLI can be securely provisioned on a fresh hosted runner, nor verified provider quotas there. These are blockers requiring a separately verified, supported setup; do not copy private provider auth stores into Git.

### Persistent state across workflow runs

The workflow snapshots SQLite using SQLite's backup API, encrypts the snapshot with authenticated Fernet encryption, uploads only `lifecycle-state.enc` as a GitHub Actions artifact, restores it before startup, and deletes superseded state artifacts after a successful upload. It does **not** use Actions cache as a database or commit plaintext state to Git; the optional pip cache stores dependencies only. The encryption key is only read from `TDS_STATE_ENCRYPTION_KEY`.

The artifact is retained for 30 days. If no successful run refreshes it within that period, or if the key is lost, the workflow fails closed rather than silently resetting tasks, answer history, submission status, or cursors. This is free GitHub-hosted storage only while available within the repository's Actions artifact limits; it is not an unlimited, independent database or an indefinite backup. Keep an encrypted backup outside the workflow if longer outage recovery is required.

The first run initializes cursors at the current chat-history tail to avoid replaying old graded questions, then sends `/games` in the authorized chats. Existing attempted/completed items remain protected. In dry-run, discovery buttons and answer submissions are withheld.

### Dry-run validation

Before any live configuration:

1. Leave both workflow variables unset; defaults are `TDS_DRY_RUN=1` and `TDS_ALLOW_GRADED_SUBMISSIONS=0`.
2. Run **Actions → TDS Project 2 agent → Run workflow**.
3. Confirm authorization, chat IDs, private logs, history polling, state artifact upload/restore, and failure handling. A dry-run does not submit answer messages, but it does send the permitted `/games` discovery commands.
4. Run the repository's offline tests and secret audit locally:

   ```bash
   PYTHONPATH=. python3 -m unittest discover -s tests -p "test_*.py" -v
   python3 scripts/audit_repo_secrets.py
   ```

   These mocked tests do not authenticate Telegram, validate provider subscriptions, or submit to a live bot.

### Enabling live graded submissions

Live graded submissions are **not ready or enabled by this repository alone**. Do not switch them on until the owner has completed a real, authorized, ungraded integration test, confirmed both chat IDs and the private logs group, verified provider isolation/quota behavior on the actual runner, and explicitly approved live operation.

After that approval, set repository **Actions variables** (not source-code defaults):

| Variable | Required value |
|---|---|
| `TDS_DRY_RUN` | `0` |
| `TDS_ALLOW_GRADED_SUBMISSIONS` | `1` |

Both gates must be open. The stored question status, recorded-answer protection, independent verifier, allowlisted destination, and `SUBMISSION_UNKNOWN` no-retry guard remain enforced. The verifier currently refuses submissions when it cannot establish deterministic correctness; passing formatting checks alone is insufficient. A submission whose Telegram outcome is uncertain is never retried automatically.

Explicit bot updates/menu state that marks a question closed or expired are persisted and block submission. However, free-form `deadline_hint` text is not currently converted into a trusted absolute deadline, so an expiry that occurs without an explicit bot update is not independently detected at send time. This is an additional live-readiness blocker.

There is no code-side owner confirmation of these repository variables. Setting both is a consequential manual action and must only be done after the checks above and explicit owner approval.

### Logs and recovery

- Inspect **Actions → workflow run → Run bounded agent poll** and the provider/sandbox prerequisite step. Logs intentionally report counts and error classes, not message text, candidate answers, or session values.
- A failed state restore or missing prior artifact is a hard stop. Restore the matching encrypted artifact and original key; do not delete it or generate a new key to bypass the failure.
- If an answer is `SUBMISSION_UNKNOWN`, inspect the official `/games` status and reconcile it manually before taking any action. Never manually reset it to pending.
- A failed or unavailable provider leaves a task for a later bounded run or owner review. Fix only the missing supported prerequisites; never weaken quotas, verification, or sandbox flags.
- Use `!stop` and `!resume` in the verified one-member logs group to persistently pause or resume work. The workflow polls that group for owner commands when configured.
- To diagnose scheduling delays, use the workflow run timestamps. Five-minute cron means “eligible to run every five minutes,” not guaranteed five-minute message delivery. Concurrent runs serialize, GitHub may delay scheduled starts, and pending concurrency runs may be replaced; durable Telegram history cursors let later runs catch up within the history API limits.

## Local continuous mode

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python agent.py --dry-run
```

The local session file remains at `secrets/telegram.session`; local secrets and `data/` are gitignored. Continuous listener mode remains the default. Use `python agent.py --once` for a bounded local history poll.

## Ubuntu 24.04 AWS

The existing AWS example remains available for an operator-managed host:

```bash
sudo scripts/bootstrap_aws_ubuntu.sh
sudo -u tds-agent -H bash -c 'cd /opt/tds-p2-agent && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt'
sudo -u tds-agent -H bash scripts/build_images.sh
sudo install -m 0644 scripts/tds-agent.service.example /etc/systemd/system/tds-agent.service
sudo systemctl daemon-reload
sudo systemctl enable --now tds-agent
```

The supplied service starts in dry-run. No live submission mode should be enabled until provider, Telegram, sandbox, and ungraded integration checks have been completed.
