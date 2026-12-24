#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
cd /www/whatshot
base=whatshot-web-web:before-v0183
live=whatshot-web-web:latest
backup=/root/whatshot-before-v0183.py
same(){ diff -q --strip-trailing-cr "$1" "$2" >/dev/null; }
start(){
  docker compose up -d --no-build --force-recreate --wait --wait-timeout 180 web
}
rollback(){
  test -s "$backup"
  docker tag "$base" "$live"
  cp -p "$backup" web/main.py
  start
}
case ${1:-update} in
update)
  if same web/main.py "$here/web/main.py"; then
    echo '磁盘已是 v0.18.3，检查运行中的首页'
  else
    same web/main.py "$here/previous.py" || { echo '非原版 v0.18.2，停止覆盖'; exit 1; }
    cid=$(docker compose ps -q web)
    id=$(docker inspect -f '{{.Image}}' "$cid")
    docker exec "$cid" cat /app/web/main.py | diff -q --strip-trailing-cr - web/main.py || { echo '运行代码与磁盘不一致'; exit 1; }
    docker tag "$id" "$base"
    cp -p web/main.py "$backup"
    docker build --pull=false -t whatshot-web-web:v0.18.3 -f - "$here/web" <<'EOF'
FROM whatshot-web-web:before-v0183
COPY main.py /app/web/main.py
EOF
    docker tag whatshot-web-web:v0.18.3 "$live"
    cp "$here/web/main.py" web/main.py
    if ! start; then
      echo '启动失败，正在恢复旧版本'
      rollback
      exit 1
    fi
  fi
  ;;
rollback)
  same web/main.py "$here/web/main.py" || { echo '版本不符，停止回退'; exit 1; }
  rollback
  ;;
*) exit 1;;
esac
docker compose exec -T web cat /app/web/main.py | diff -q --strip-trailing-cr - web/main.py
for i in 1 2; do
  curl -fsS -o /dev/null -D - -w 'TTFB=%{time_starttransfer}s\n' http://127.0.0.1:8790/ | grep -Ei '^(HTTP/|x-home-cache:|TTFB=)'
done
