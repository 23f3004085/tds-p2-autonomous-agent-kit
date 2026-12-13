# Local and AWS Deployment Runbook

## Local dry-run

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
mkdir secrets
copy .env.example secrets\telegram.env
# Split credentials/configuration into the restricted files described below.
python agent.py --dry-run
```

PowerShell secrets files:

- `secrets\telegram.env`: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`
- `secrets\allowed_chats.env`: `TDS_BOT_ID`, `TDS_P2_GROUP_ID`, `TDS_LOGS_GROUP_ID`, `TDS_OWNER_ID`
- `secrets\github.env`: `GITHUB_CREATE_TOKEN`, `GITHUB_WRITE_TOKEN`, `GITHUB_USERNAME`

Do not commit `secrets/`, `data/`, `workspace/`, or `*.session`.

## Ubuntu 24.04 AWS

```bash
sudo scripts/bootstrap_aws_ubuntu.sh
sudo -u tds-agent -H bash -c 'cd /opt/tds-p2-agent && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt'
sudo -u tds-agent -H bash scripts/build_images.sh
sudo install -m 0644 scripts/tds-agent.service.example /etc/systemd/system/tds-agent.service
sudo systemctl daemon-reload
sudo systemctl enable --now tds-agent
```

The supplied unit starts `--dry-run`. No live submission mode is enabled until an operator
explicitly removes `--dry-run` and restarts after provider, Telegram, and sandbox verification.

## Operations

```bash
sudo systemctl start tds-agent
sudo systemctl stop tds-agent
sudo systemctl restart tds-agent
sudo systemctl status tds-agent
sudo journalctl -u tds-agent -f
python scripts/healthcheck.py
```

Persistent pause and resume are performed only through `!stop` and `!resume` in the verified
one-member logs group.
