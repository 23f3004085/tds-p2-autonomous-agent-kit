#!/usr/bin/env bash
set -euo pipefail

docker build -t tds-sandbox:1.0 sandbox
docker build -t tds-downloader:1.0 sandbox/downloads
docker build -t tds-proxy:1.0 sandbox/proxy
printf 'Built tds-sandbox:1.0, tds-downloader:1.0, and tds-proxy:1.0\n'
