"""Single-process collection controls and maintenance tools."""
import asyncio
import json
import re
import sqlite3
import time
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.exception_handlers import http_exception_handler
from web.backup import backup

hits = misses = 0
cleaning = asyncio.Lock()


def proxies(cfg):
    raw = cfg.get('proxy') or '{}'
    groups = {}
    for key in ('cn', 'intl'):
        url = cfg.get(key+'_proxy', '').strip()
        domains = cfg.get(key+'_domains', '').lower().replace(',', ' ').split()
        if not url and not domains:
            continue
        parsed = urlsplit(url)
        if (not domains or parsed.scheme not in ('http','https','socks5')
                or not parsed.hostname or parsed.port == 0 or any(c.isspace() for c in url)):
            raise ValueError
        for domain in domains:
            if not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', domain) or domain in groups:
                raise ValueError
            groups[domain] = url
    if not groups:
        return raw
    overrides = json.loads(raw)
    if not isinstance(overrides, dict):
        raise ValueError
    return json.dumps({**overrides, **{k:v for k,v in groups.items() if k not in overrides}})


def configure(cfg):
    global concurrency, ttl, maintenance, missing
    concurrency = int(cfg.get('concurrency', 4))
    ttl = int(cfg.get('ttl', 12))
    maintenance = cfg.get('maintenance') == '1'
    missing = cfg.get('missing') or '这个页面不存在或已过期'
    w.config.ROUTE_PROXY = proxies({'proxy': original, **cfg})


def notice(code, message):
    return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{code} · {escape(message)}</title><link rel="stylesheet" href="/static/site.css">
    <main><article><strong>{code}</strong><h1>{escape(message)}</h1>
    <a href="/">{'返回首页' if code==404 else '重新访问'}</a></article></main></html>""",
    status_code=code, headers={'Cache-Control':'no-store','X-Robots-Tag':'noindex','X-Content-Type-Options':'nosniff','Referrer-Policy':'strict-origin-when-cross-origin'})


def install(module):
    global w, original
    w = module
    original = w.config.ROUTE_PROXY or '{}'
    w.db.execute('create table if not exists pauses(id text primary key,until_ts int)')
    configure(w.settings())

    @w.app.middleware('http')
    async def gate(request, call_next):
        path = request.url.path
        if maintenance and path not in ('/admin','/robots.txt') and not path.startswith('/static/'):
            response = notice(503, '网站维护中，请稍后再试')
            response.headers['Retry-After'] = '300'
            return response
        return await call_next(request)

    @w.app.exception_handler(404)
    async def missing_page(request, exc):
        if 'text/html' in request.headers.get('accept','') and not request.url.path.startswith(('/api/', '/rss/')):
            return notice(404, missing)
        return await http_exception_handler(request, exc)


def due(now, interval):
    return w.rows("""select s.* from sources s left join retries r using(id)
        left join preferences p using(id) left join pauses a using(id)
        where enabled=1 and case when a.until_ts is not null then a.until_ts<=?
            when r.next_ts>0 then r.next_ts<=?
            else attempt<?-coalesce(nullif(p.seconds,0),?) end
        order by case when r.next_ts>0 or a.until_ts is not null then 0 else 1 end,
        coalesce(p.pinned,0) desc,attempt,pos,id limit ?""",
        now, now, now, interval, concurrency + len(w.locks))


# Keep the newest snapshot for every source during manual cleanup.
old = 'ts<? and exists(select 1 from history h where h.id=history.id and h.ts>history.ts)'


def images():
    folder = Path(w.database).parent/'images'
    if w.database == ':memory:' or folder.is_symlink():
        return
    for file in folder.glob('*'):
        if re.fullmatch('[a-f0-9]{64}', file.name) and not file.is_symlink() and file.is_file():
            yield file


def dashboard():
    cutoff = int(time.time()) - 7*86400
    sizes = [file.stat().st_size for file in images()]
    def scalar(sql, *args):
        return w.db.execute(sql,args).fetchone()[0]
    return dict(hits=hits, misses=misses, cutoff=cutoff,
        old=scalar('select count(*) from history where '+old, cutoff),
        reusable=round(scalar('pragma freelist_count')*scalar('pragma page_size')/1048576,2),
        files=len(sizes), mb=round(sum(sizes)/1048576,2),
        paused=w.rows('select id,name,until_ts from pauses join sources using(id) where enabled=1 order by until_ts'),
        reasons=w.rows("select error,count(*) n from attempts where error!='' group by error order by n desc"),
        rates=w.rows("""select id,name,count(*) n,sum(a.error='') ok,
            round(100.0*sum(a.error='')/count(*),1) rate from attempts a join sources using(id)
            group by id order by rate,n desc,id"""))


async def handle(f):
    action = f['action']
    if action == 'runtime':
        values = {k:f[k].strip() for k in ('concurrency','ttl','missing')}
        if not (1<=int(values['concurrency'])<=12 and 0<=int(values['ttl'])<=300 and len(values['missing'])<=100):
            raise HTTPException(400,'并发为 1–12，缓存为 0–300 秒，404 文案最多 100 字')
        values['maintenance'] = '1' if 'maintenance' in f else '0'
        with w.db:
            w.db.executemany('insert or replace into settings values(?,?)',values.items())
        configure(w.settings())
    elif action in ('history','images'):
        cutoff = int(f['cutoff'])
        if f.get('confirm')!='yes' or not 0<=time.time()-604800-cutoff<=900 or cleaning.locked():
            raise HTTPException(409,'请刷新后台，核对清理范围并确认')
        async with cleaning:
            try:
                if action=='history':
                    await asyncio.to_thread(backup,w.database,True)
                    with w.db:
                        w.db.execute('delete from history where '+old,(cutoff,))
                else:
                    with w.db:
                        for file in images():
                            if file.stat().st_mtime < cutoff+604800:
                                file.unlink()
                                w.db.execute("delete from media_cache where hash=? and coalesce(remote,'')=''",(file.name,))
            except (OSError,sqlite3.Error,ValueError):
                raise HTTPException(500,'备份或清理失败，请检查磁盘空间和权限')
    w.public_cache.clear()
    return RedirectResponse('/admin#'+('storage' if action in ('history','images') else 'runtime'),303)
