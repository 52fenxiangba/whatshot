"""Single-process collection controls and maintenance tools."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
import smtplib
import sqlite3
import ssl
import time
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.exception_handlers import http_exception_handler
from whats_hot_api.utils import http_client as core_http
from web.backup import backup

hits = misses = 0
cleaning = asyncio.Lock()
cn_proxy = ''
cn_fallback = False
cn_routed = {}
_fallback_proxy: ContextVar[str | None] = ContextVar('cn_fallback_proxy', default=None)


@contextmanager
def use_cn_proxy():
    token = _fallback_proxy.set(cn_proxy) if cn_proxy else None
    try:
        yield
    finally:
        if token is not None:
            _fallback_proxy.reset(token)


def should_use_cn(key):
    return bool(cn_fallback and cn_proxy and cn_routed.get(key, 0) > time.monotonic())


def mark_cn_routed(key):
    now_mono = time.monotonic()
    if len(cn_routed) > 5000:
        for k, exp in list(cn_routed.items()):
            if exp <= now_mono:
                cn_routed.pop(k, None)
    cn_routed[key] = now_mono + 21600


def proxies(cfg):
    raw = cfg.get('proxy') or '{}'
    groups = {}
    for key in ('cn', 'intl'):
        url = cfg.get(key+'_proxy', '').strip()
        domains = cfg.get(key+'_domains', '').lower().replace(',', ' ').split()
        if not url and not domains:
            continue
        parsed = urlsplit(url)
        if ((not domains and key != 'cn') or parsed.scheme not in ('http','https','socks5')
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
    global concurrency, ttl, maintenance, missing, cn_proxy, cn_fallback
    concurrency = int(cfg.get('concurrency', 4))
    ttl = int(cfg.get('ttl', 60))
    maintenance = cfg.get('maintenance') == '1'
    missing = cfg.get('missing') or '这个页面不存在或已过期'
    new_cn = cfg.get('cn_proxy', '').strip()
    new_fb = bool(new_cn) and cfg.get('cn_fallback', '1') == '1'
    if new_cn != cn_proxy or not new_fb:
        cn_routed.clear()
    cn_proxy = new_cn
    cn_fallback = new_fb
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
    if not getattr(core_http, '_wh_fallback_wrapped', False):
        _orig_get_proxy = core_http._get_proxy_for_url
        def _resolve_proxy(url: str):
            return _orig_get_proxy(url) or _fallback_proxy.get()
        core_http._get_proxy_for_url = _resolve_proxy
        core_http._wh_fallback_wrapped = True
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
        if 'text/html' in request.headers.get('accept','') and not request.url.path.startswith(('/api/', '/rss/', '/mcp')):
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
    total = hits + misses
    return dict(hits=hits, misses=misses, hit_rate=round(100.0 * hits / total, 1) if total else 0.0,
        cache_pages=len(w.public_cache), cache_mem=len(w._mem_cache), cutoff=cutoff,
        old=scalar('select count(*) from history where '+old, cutoff),
        reusable=round(scalar('pragma freelist_count')*scalar('pragma page_size')/1048576,2),
        files=len(sizes), mb=round(sum(sizes)/1048576,2),
        paused=w.rows('select id,name,until_ts from pauses join sources using(id) where enabled=1 order by until_ts'),
        dedup_saved=int(w.settings().get('dedup_saved',0)),
        reasons=w.rows("select error,count(*) n from attempts where error!='' group by error order by n desc"),
        rates=w.rows("""select id,name,count(*) n,sum(a.error='') ok,
            round(100.0*sum(a.error='')/count(*),1) rate from attempts a join sources using(id)
            group by id order by rate,n desc,id"""))


async def handle(f):
    action = f['action']
    if action == 'runtime':
        values = {k:f[k].strip() for k in ('concurrency','ttl','missing')}
        if not (1<=int(values['concurrency'])<=12 and 0<=int(values['ttl'])<=1800 and len(values['missing'])<=100):
            raise HTTPException(400,'并发为 1–12，缓存为 0–1800 秒，404 文案最多 100 字')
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
    w.clear_caches()
    return RedirectResponse('/admin?tab='+('storage' if action in ('history','images') else 'runtime'),303)

def _smtp_ping():
    with smtplib.SMTP_SSL(os.environ['SMTP_HOST'],int(os.getenv('SMTP_PORT') or 465),
                          timeout=8,context=ssl.create_default_context()) as smtp:
        smtp.login(os.environ['SMTP_USER'],os.environ['SMTP_PASSWORD'])
        smtp.noop()

async def probe(target,back='runtime'):
    if target=='ai':
        api,key,model=w.content.ai_config(w.settings())
        if not (api.startswith('https://') and urlsplit(api).hostname and key and model):
            w.status('probe_status','AI 配置不完整')
        else:
            try:
                async with httpx.AsyncClient(timeout=8,trust_env=False) as client:
                    r=await client.get(api+'/models',headers={'Authorization':'Bearer '+key})
                    if r.status_code in (404,405):
                        w.status('probe_status','接口地址可达（未开放 /models），请点「立即分析一条热点」实测')
                    else:
                        r.raise_for_status()
                        w.status('probe_status',f'AI 连通正常 (HTTP {r.status_code})')
            except Exception as exc:
                w.status('probe_status','AI 检测失败 · '+w.short_error(exc))
    elif target=='smtp':
        if not w.members.email_ready():
            w.status('probe_status','SMTP 配置不完整')
        else:
            try:
                await asyncio.to_thread(_smtp_ping)
                w.status('probe_status','SMTP 连通并认证成功')
            except Exception as exc:
                w.status('probe_status','SMTP 检测失败 · '+type(exc).__name__)
    elif target=='webhook':
        url=os.getenv('ALERT_WEBHOOK_URL','').strip()
        if not url:
            w.status('probe_status','未配置 ALERT_WEBHOOK_URL')
        else:
            try:
                code=await w.public_post_json(url,{'msg_type':'text','content':{'text':'[WhatsHot] 运维告警通道连通性测试成功'},'text':'[WhatsHot] 运维告警通道连通性测试成功'})
                w.status('probe_status',f'Webhook 连通正常 (HTTP {code})')
            except Exception as exc:
                w.status('probe_status','Webhook 检测失败 · '+w.short_error(exc))
    elif target=='cn_proxy':
        if not cn_proxy:
            w.status('probe_status','未配置国内代理地址')
        else:
            try:
                async with httpx.AsyncClient(proxy=cn_proxy,timeout=8,trust_env=False) as client:
                    r=await client.head('https://www.baidu.com')
                w.status('probe_status',f'国内代理连通正常 (HTTP {r.status_code})')
            except Exception as exc:
                w.status('probe_status','国内代理检测失败 · '+w.short_error(exc))
    else:
        raise HTTPException(400,'未知检测目标')
    dest=back if back in ('content','collector','runtime') else 'runtime'
    return RedirectResponse('/admin?tab='+dest,303)
