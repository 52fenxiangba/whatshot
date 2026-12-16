#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -f .env ]]; then
  cp ../更新/.env .env
  chmod 600 .env
fi
bash install.sh
echo '已切回包内上一版，保留数据库。'
