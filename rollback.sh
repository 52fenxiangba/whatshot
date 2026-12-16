#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../更新"
docker compose down
echo '首版已停止，保留数据卷与 .env。重启请在更新目录执行 bash install.sh。'
