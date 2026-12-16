#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
umask 077
docker compose version
if [[ ! -e .env ]]; then
  url=${1:-}
  if [[ ! "$url" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?$ ]]; then
    echo '请使用 bash install.sh https://你的域名'
    exit 1
  fi
  pass=$(openssl rand -hex 20)
  printf 'SITE_URL=%s\nADMIN_PASSWORD=%s\n' "$url" "$pass" > .env
fi
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 150
echo '已启动。宝塔反向代理至 http://127.0.0.1:8790 ，后台 /admin ，账号 admin，密码保存在 .env 中。'
