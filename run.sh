#!/usr/bin/env bash
set -euo pipefail
set -a
source /opt/zwave-name-sync/.env
set +a
/opt/zwave-name-sync/venv/bin/python /opt/zwave-name-sync/sync_zwave_names.py >> /opt/zwave-name-sync/zwave-name-sync.log 2>&1
