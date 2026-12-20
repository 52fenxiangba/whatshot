"""Single-process collection controls and maintenance tools."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import ipaddress
import json
import os
import re
import smtplib
import sqlite3
import ssl
import time
from html import escape
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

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
_req_trace: ContextVar[list | None] = ContextVar('req_trace', default=None)


@contextmanager
def trace_requests():
    items = []
    token = _req_trace.set(items)
    try:
        yield items
    finally:
        _req_trace.reset(token)


def sanitize_url(url):
    if not url:
        return ''
    try:
        u = urlsplit(str(url))
        if not u.scheme or not u.hostname:
            return ''
        port = f':{u.port}' if u.port else ''
        return f'{u.scheme}://{u.hostname}{port}{u.path}'[:200]
    except ValueError:
        return ''


def sanitize_text(text):
    if not text:
        return ''
    cleaned = re.sub(r'(https?|socks5h?)://[^@\s/]+@', r'\1://***@', str(text))
    return cleaned.replace('\r', ' ').replace('\n', ' ').strip()[:240]


def unwrap_error(exc):
    cur = exc
    seen = set()
    best = exc
    for _ in range(6):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        if isinstance(cur, (httpx.HTTPError, TimeoutError, asyncio.TimeoutError, ssl.SSLError, json.JSONDecodeError, OSError)):
            best = cur
            if not isinstance(cur, httpx.HTTPError):
                nxt = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
                if nxt is None:
                    break
            else:
                break
        elif isinstance(cur, (ValueError, KeyError, TypeError, AttributeError)):
            best = cur
        nxt = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
        if nxt is None:
            break
        cur = nxt
    return best


_HTTP_REASONS = {
    400: ('请求参数被目标站拒绝（400）', '目标接口参数可能已变更，建议稍后重试或检查源配置。'),
    401: ('目标站要求登录或鉴权（401）', '接口需要有效 Cookie/Token 或访问密钥，普通免登录抓取已受限。'),
    403: ('目标站拒绝访问或触发风控（403）', '常见于海外 IP 受限、WAF 拦截或 UA 限制，可尝试点击「用国内代理重试」。'),
    404: ('目标地址不存在或已改版（404）', '上游页面或 API 路径可能已下线或迁移。'),
    408: ('目标站等待请求超时（408）', '网络链路不稳定或目标站响应慢，可稍后重试或切换国内代理。'),
    429: ('触发目标站频率限制（429）', '请求过于频繁，建议调大采集间隔或降低并发数。'),
}


def explain_code(code, error=''):
    c = (code or '').upper()
    if c.startswith('HTTP_'):
        try:
            st = int(c.split('_', 1)[1])
        except ValueError:
            st = 0
        if st in _HTTP_REASONS:
            return _HTTP_REASONS[st]
        if 500 <= st < 600:
            return (f'目标站服务器内部错误（HTTP {st}）', '属于上游站点临时故障，通常稍后重试即可恢复。')
        return (f'目标站返回异常状态码（HTTP {st or error}）', '可查看上游是否改版或尝试通过国内代理访问。')
    if c == 'PROXY_ERROR':
        return ('国内代理连接或认证失败', '请检查后台「采集与代理」中的代理 IP（Docker 网关如 172.18.0.1）、端口与账号密码，并先测试代理连通性。')
    if c == 'TIMEOUT':
        return ('请求超时未响应', '常见于海外服务器直连国内站点受阻或目标站响应过慢，可尝试「用国内代理重试」。')
    if c == 'SSL_ERROR':
        return ('HTTPS 证书或 TLS 握手失败', '可能是目标站证书异常、网络劫持或代理不支持 TLS 握手。')
    if c == 'CONNECT_ERROR':
        return ('无法建立网络连接或连接被重置', '目标站拒绝连接、DNS 解析失败或被防火墙拦截，可尝试切换国内代理。')
    if c == 'EMPTY_DATA':
        return ('请求成功但未获取到任何条目', '可能命中地区限制空页、接口返回结构变化或临时无数据。')
    if c == 'PARSE_ERROR':
        return ('响应内容解析失败', '上游接口字段可能已改版，或返回了人机验证 / HTML 错误页。')
    if error == 'TimeoutError':
        return ('请求超时未响应', '常见于海外服务器直连国内站点受阻或目标站响应过慢，可尝试「用国内代理重试」。')
    if error == 'ProxyError':
        return ('国内代理连接或认证失败', '请检查代理 IP、端口与账号密码，并先测试代理连通性。')
    if error.startswith('HTTP '):
        return explain_code('HTTP_' + error.split(' ', 1)[1], error)
    return (f'采集异常（{error or code or "未知错误"}）', '可点击「立即重试」或「用国内代理重试」复测观察。')


def classify_error(exc):
    raw = unwrap_error(exc)
    target = ''
    http_status = 0
    cls_name = type(raw).__name__
    msg = sanitize_text(str(raw))
    if isinstance(raw, httpx.HTTPStatusError):
        http_status = raw.response.status_code
        short = f'HTTP {http_status}'
        code = f'HTTP_{http_status}'
        if getattr(raw, 'request', None) is not None:
            target = sanitize_url(str(raw.request.url))
    elif isinstance(raw, httpx.ProxyError) or 'proxy' in cls_name.lower() or 'socks' in cls_name.lower():
        short = 'ProxyError'
        code = 'PROXY_ERROR'
    elif isinstance(raw, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        short = cls_name
        code = 'TIMEOUT'
    elif isinstance(raw, ssl.SSLError):
        short = 'SSLError'
        code = 'SSL_ERROR'
    elif isinstance(raw, (httpx.ConnectError, httpx.RemoteProtocolError, OSError)):
        short = cls_name
        code = 'CONNECT_ERROR'
    elif isinstance(raw, ValueError) and str(raw) == 'empty':
        short = 'ValueError'
        code = 'EMPTY_DATA'
    elif isinstance(raw, (json.JSONDecodeError, KeyError, TypeError, AttributeError)):
        short = cls_name
        code = 'PARSE_ERROR'
    else:
        short = cls_name
        code = re.sub(r'[^A-Z0-9_]', '_', cls_name.upper())[:24] or 'ERROR'
    reason, advice = explain_code(code, short)
    if code == 'ERROR' and msg:
        reason = f'{reason} · {msg[:80]}'
    retry_after=0
    if http_status==429:
        from email.utils import parsedate_to_datetime
        value=raw.response.headers.get('retry-after','').strip()
        try:
            seconds=int(value) if value.isdigit() else int(parsedate_to_datetime(value).timestamp()-time.time())
            retry_after=min(86400,max(0,seconds))
        except (ValueError,TypeError,OverflowError):
            pass
    return dict(short=short, code=code, http_status=http_status, reason=reason, advice=advice, target=target,retry_after=retry_after)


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


def cn_proxy_view(cfg):
    raw_url = (cfg.get('cn_proxy') or '').strip()
    if any(k in cfg for k in ('cn_host', 'cn_port', 'cn_scheme')):
        scheme = (cfg.get('cn_scheme') or 'socks5').strip().lower()
        if scheme not in ('socks5', 'http', 'https'):
            scheme = 'socks5'
        host = (cfg.get('cn_host') or '').strip()
        port = (cfg.get('cn_port') or '').strip()
        user = (cfg.get('cn_user') or '').strip()
        has_pass = bool(cfg.get('cn_pass'))
    elif raw_url:
        parsed = urlsplit(raw_url)
        scheme = parsed.scheme.lower() if parsed.scheme.lower() in ('socks5', 'http', 'https') else 'socks5'
        host = parsed.hostname or ''
        port = str(parsed.port or '')
        user = unquote(parsed.username or '')
        has_pass = bool(parsed.password)
    else:
        scheme, host, port, user, has_pass = 'socks5', '', '', '', False
    enabled = bool(raw_url) and cfg.get('cn_fallback', '1') == '1'
    return dict(enabled=enabled, scheme=scheme, host=host, port=port, user=user, has_pass=has_pass)


def build_cn_proxy(f, old_cfg):
    enabled = 'cn_fallback' in f
    scheme = (f.get('cn_scheme') or 'socks5').strip().lower()
    if scheme not in ('socks5', 'http', 'https'):
        raise HTTPException(400, '代理协议仅支持 SOCKS5、HTTP 或 HTTPS')
    host = (f.get('cn_host') or '').strip()
    port_raw = (f.get('cn_port') or '').strip()
    user = (f.get('cn_user') or '').strip()
    pwd_input = f.get('cn_pass') or ''
    if not enabled and not host and not port_raw:
        return dict(cn_fallback='0', cn_scheme=scheme, cn_host='', cn_port='', cn_user='', cn_pass='', cn_proxy='')
    valid_host = False
    if host and len(host) <= 253 and not any(c.isspace() or c in '@/:?#' for c in host):
        try:
            ipaddress.IPv4Address(host)
            valid_host = True
        except ValueError:
            valid_host = bool(re.fullmatch(r'[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*', host))
    if not valid_host or not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
        raise HTTPException(400, '请填写有效的代理 IP/主机名和端口（1–65535）')
    if len(user) > 128 or any(c.isspace() for c in user):
        raise HTTPException(400, '代理账号格式无效')
    if len(pwd_input) > 256 or any(c in pwd_input for c in ('\r', '\n')):
        raise HTTPException(400, '代理密码格式无效')
    old = cn_proxy_view(old_cfg)
    old_pass = old_cfg.get('cn_pass') or ''
    if not old_pass and old_cfg.get('cn_proxy'):
        old_pass = unquote(urlsplit(old_cfg['cn_proxy']).password or '')
    port_str = str(int(port_raw))
    same_endpoint = (scheme == old['scheme'] and host == old['host'] and port_str == str(old['port']) and user == old['user'])
    if not user:
        if pwd_input:
            raise HTTPException(400, '填写密码时请先填写账号')
        final_pass = ''
        url = f'{scheme}://{host}:{port_str}'
    else:
        if pwd_input:
            final_pass = pwd_input
        elif same_endpoint:
            final_pass = old_pass
        else:
            final_pass = ''
        user_enc = quote(user, safe='')
        if final_pass:
            pass_enc = quote(final_pass, safe='')
            url = f'{scheme}://{user_enc}:{pass_enc}@{host}:{port_str}'
        else:
            url = f'{scheme}://{user_enc}@{host}:{port_str}'
    return dict(
        cn_fallback='1' if enabled else '0',
        cn_scheme=scheme,
        cn_host=host,
        cn_port=port_str,
        cn_user=user,
        cn_pass=final_pass,
        cn_proxy=url,
    )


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
            resolved = _orig_get_proxy(url) or _fallback_proxy.get()
            tr = _req_trace.get()
            if tr is not None and len(tr) < 10:
                tr.append((sanitize_url(url), bool(resolved)))
            return resolved
        core_http._get_proxy_for_url = _resolve_proxy
        core_http._wh_fallback_wrapped = True
    w.db.execute('create table if not exists pauses(id text primary key,until_ts int)')
    configure(w.settings())

    @w.app.middleware('http')
    async def gate(request, call_next):
        path = request.url.path
        # Resolve the public entry before routing, authentication and visit tracking.
        entry=w.templates.globals['admin_path']
        if path==entry or path==entry+'/':
            request.scope.update(path='/admin',raw_path=b'/admin')
            response=await call_next(request)
            location=response.headers.get('location','')
            if location.startswith('/admin?'):
                response.headers['location']=w.templates.globals['admin_path']+location[6:]
            response.headers['Referrer-Policy']='no-referrer'
            response.headers['Cache-Control']='no-store'
            response.headers['X-Robots-Tag']='noindex, nofollow'
            return response
        if path.rstrip('/')=='/admin':
            return notice(404,missing)
        if maintenance and path!='/robots.txt' and not path.startswith('/static/'):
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
        where enabled=1 and not exists(select 1 from jobs j where j.id=s.id and j.state in ('waiting','running','paused'))
        and case when a.until_ts is not null then a.until_ts<=?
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


def _route_label(route, used_cn):
    if route == 'fallback_cn':
        return '直连失败 → 国内代理'
    if route == 'cn_proxy' or used_cn:
        return '国内代理直访'
    if route == 'direct':
        return '仅直连'
    return '升级前记录'


def failures_dashboard(code_filter='', route_filter='', q=''):
    code_filter = (code_filter or '').strip().upper()
    route_filter = (route_filter or '').strip().lower()
    q_norm = (q or '').strip().lower()
    attempted_total = w.db.execute('select count(*) from sources where enabled=1 and attempt>0').fetchone()[0]
    raw_rows = w.rows("""select s.id,s.name,s.section,s.cat,s.url,s.attempt,s.error,
        d.ts diag_ts,d.duration,d.route,d.used_cn,d.code,d.http_status,d.detail,d.target,
        r.next_ts,r.tries,p.until_ts
        from sources s
        left join source_diag d on d.id=s.id
        left join retries r on r.id=s.id
        left join pauses p on p.id=s.id
        where s.enabled=1 and s.error!=''
        order by coalesce(d.ts,s.attempt) desc, s.pos, s.id""")
    by_code = {}
    items = []
    paused_count = 0
    for r in raw_rows:
        code = (r['code'] or '').upper()
        if not code:
            err = r['error'] or ''
            if err.startswith('HTTP '):
                code = 'HTTP_' + err.split(' ', 1)[1]
            elif err == 'TimeoutError':
                code = 'TIMEOUT'
            elif err == 'ProxyError':
                code = 'PROXY_ERROR'
            elif err == 'SSLError':
                code = 'SSL_ERROR'
            elif err in ('ConnectError', 'RemoteProtocolError'):
                code = 'CONNECT_ERROR'
            elif err == 'ValueError':
                code = 'EMPTY_DATA'
            else:
                code = re.sub(r'[^A-Z0-9_]', '_', err.upper())[:24] or 'ERROR'
        by_code[code] = by_code.get(code, 0) + 1
        if r['until_ts']:
            paused_count += 1
        reason, advice = explain_code(code, r['error'])
        route = r['route'] or ''
        used_cn = bool(r['used_cn'])
        kind = 'JSON' if (r['url'] or '').startswith('json|') else ('RSS' if r['url'] else '内置源')
        item = dict(
            id=r['id'], name=r['name'], section=r['section'], cat=r['cat'], kind=kind,
            attempt=r['diag_ts'] or r['attempt'], duration=r['duration'] or 0,
            route=route, used_cn=used_cn, route_label=_route_label(route, used_cn),
            code=code, http_status=r['http_status'] or 0, error=r['error'],
            reason=reason, advice=advice,
            detail=r['detail'] or f"最近错误：{r['error']}（升级前采集记录，点击重试可生成完整请求与代理轨迹）",
            target=r['target'] or '',
            next_ts=r['next_ts'] or 0, tries=r['tries'] or 0, until_ts=r['until_ts'] or 0,
            cn_routed_active=should_use_cn(r['id']),
        )
        if code_filter and item['code'] != code_filter:
            continue
        if route_filter == 'direct' and item['used_cn']:
            continue
        if route_filter == 'cn' and not item['used_cn']:
            continue
        if q_norm:
            hay = ' '.join((item['name'], item['id'], item['code'], item['error'], item['reason'], item['target'], item['cat'])).lower()
            if q_norm not in hay:
                continue
        items.append(item)
    total_failed = len(raw_rows)
    fail_ratio = round(100.0 * total_failed / attempted_total, 1) if attempted_total else 0.0
    severe_alert = (total_failed >= 50 and fail_ratio >= 15.0) or (attempted_total >= 10 and fail_ratio >= 50.0)
    cfg = w.settings()
    cv = cn_proxy_view(cfg)
    cn_label = f"{cv['scheme'].upper()} {cv['host']}:{cv['port']}" if (cv['host'] and cv['port']) else ('已配置' if cn_proxy else '未配置')
    cn_routed_count = sum(1 for exp in cn_routed.values() if exp > time.monotonic())
    return dict(
        total_failed=total_failed,
        attempted_total=attempted_total,
        paused_count=paused_count,
        fail_ratio=fail_ratio,
        severe_alert=severe_alert,
        by_code=sorted(by_code.items(), key=lambda x: (-x[1], x[0])),
        matched_total=len(items),
        items=items[:200],
        code_filter=code_filter,
        route_filter=route_filter,
        q=q or '',
        cn_enabled=bool(cn_fallback and cn_proxy),
        cn_configured=bool(cn_proxy),
        cn_label=cn_label,
        cn_routed_count=cn_routed_count,
    )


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
                started=time.monotonic()
                async with httpx.AsyncClient(proxy=cn_proxy,timeout=8,trust_env=False) as client:
                    r=await client.head('https://www.baidu.com')
                state='连通正常' if 200<=r.status_code<400 else '可达，目标响应异常'
                w.status('probe_status',f'国内代理{state} · HTTP {r.status_code} · {round((time.monotonic()-started)*1000)} ms')
            except Exception as exc:
                w.status('probe_status','国内代理检测失败 · '+w.short_error(exc))
    else:
        raise HTTPException(400,'未知检测目标')
    dest=back if back in ('content','collector','runtime','queue') else 'runtime'
    return RedirectResponse('/admin?tab='+dest,303)
