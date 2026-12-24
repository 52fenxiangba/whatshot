#!/usr/bin/env bash
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
cd /www/whatshot
base=whatshot-web-web:backup-183-to-184
live=whatshot-web-web:latest
backup=/root/whatshot-183-original.tar
mapfile -t files < "$here/files"
start(){
  docker compose up -d --no-build --force-recreate --wait --wait-timeout 180 web
}
restore(){
  docker tag "$base" "$live"
  tar -xf "$backup"
  start
}
case ${1:-update} in
rollback)
  for f in "${files[@]}"; do
    cmp "$f" "$here/new/$f" || exit 1
  done
  restore
  exit 0;;
update) ;;
*) exit 1;;
esac
cid=$(docker compose ps -q web)
id=$(docker inspect -f '{{.Image}}' "$cid")
for f in "${files[@]}"; do
  diff -q --strip-trailing-cr "$here/old/$f" "$f" || { echo "非预期版本 $f"; exit 1; }
  docker exec "$cid" cat "/app/$f" | diff -q --strip-trailing-cr - "$f" || { echo "容器文件不符 $f"; exit 1; }
done
tar -cf "$backup" "${files[@]}"
docker tag "$id" "$base"
docker build --pull=false -t whatshot-web-web:v0.18.4 -f - "$here/new" <<'EOF'
FROM whatshot-web-web:backup-183-to-184
COPY web/ /app/web/
EOF
if ! (cp -R "$here/new/web/." web/ && docker tag whatshot-web-web:v0.18.4 "$live" && start); then
  echo '升级失败，恢复旧程序'
  restore
  exit 1
fi
docker compose exec -T web cat /app/web/main.py | cmp - web/main.py
echo 'v0.18.4 已启动'
for i in 1 2; do
  curl -fsS -o /dev/null -D - -w 'TTFB=%{time_starttransfer}s\n' http://127.0.0.1:8790/ | grep -Ei '^(HTTP/|x-home-cache:|TTFB=)'
done
