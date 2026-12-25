"""Daily digest, aggregated RSS/JSON API suite and built-in read-only MCP endpoint."""
import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import time
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from feedgen.feed import FeedGenerator


def install(module):
    global w
    w = module
    w.db.executescript("""
    create table if not exists digests(day text primary key, ts integer, summary text, body text);
    """)
    for path, fn, methods in [
        ('/digest', digest_page, ['GET']),
        ('/digest/{day}.html', digest_page, ['GET']),
        ('/digest/{day}.md', digest_md, ['GET']),
        ('/api/v1/events', api_events, ['GET']),
        ('/api/v1/rising', api_rising, ['GET']),
        ('/api/v1/gold', api_gold, ['GET']),
        ('/api/v1/search', api_search, ['GET']),
        ('/api/v1/topics', api_topics, ['GET']),
        ('/api/v1/digest', api_digest, ['GET']),
        ('/api/v1/digest/{day}', api_digest, ['GET']),
        ('/mcp', mcp_endpoint, ['POST']),
    ]:
        w.app.add_api_route(path, fn, methods=methods)


def list_days(limit=30):
    return [r[0] for r in w.read_db().execute('select day from digests order by day desc limit ?', (limit,))]


def extra_paths():
    days = list_days()
    return (['/digest'] if days else []) + ['/digest/' + d + '.html' for d in days]


def _build_gold_snapshot(catalog, days=7, with_history=True):
    daily = {}
    brand_map = {}
    prices = []
    cutoff = int(time.time()) - 86400 * (30 if days == 30 else 7)
    gold_sources = [s for s in catalog if s['section'] == 'gold']
    for b in w.snapshots(gold_sources):
        target = next((x for x in b['entries'] if x.get('sellPrice') and ('足金' in x['title'] or '黄金饰' in x['title'])), None)
        if not target:
            continue
        prices.append(dict(target, brand=b['name'], key=b['id'], ts=b['ts']))
        if with_history:
            b_days = brand_map.setdefault(b['name'], {})
            for r in w.read_db().execute(
                "select max(ts),items from history where id=? and ts>? group by date(ts,'unixepoch','localtime')",
                (b['id'], cutoff),
            ):
                for x in w.allowed(w.unpack(r[1])):
                    if x['uid'] == target['uid'] and x.get('sellPrice'):
                        day_str = w.stamp(r[0], '%Y-%m-%d')
                        daily.setdefault(day_str, []).append(x['sellPrice'])
                        b_days[day_str] = max(b_days.get(day_str, 0), x['sellPrice'])
                        break
    prices.sort(key=lambda x: x['sellPrice'])
    trend = [(day, round(sum(vals) / len(vals), 2)) for day, vals in sorted(daily.items())]
    brand_trends = [
        {'name': name, 'points': sorted(pts.items())}
        for name, pts in brand_map.items()
        if pts
    ][:6]
    return prices, trend, brand_trends


def gold_snapshot(catalog, days=7, with_history=True):
    if w.snapshot is not w._snapshot:
        return _build_gold_snapshot(catalog, days, with_history)
    d_norm = 30 if days == 30 else 7
    return w.cached(('gold_snapshot', d_norm, bool(with_history)), lambda: _build_gold_snapshot(catalog, d_norm, with_history), extra=len(catalog))


async def generate(day=None, use_ai=False):
    day = day or datetime.now().date().isoformat()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        raise ValueError('日期格式无效')
    catalog = w.sources()
    ev = w.events(catalog, False, False)[:10]
    rs = w.rising(catalog)[:8]
    rel = w.recent_releases(limit=6)
    prices, _, _ = gold_snapshot(catalog, 7)
    prices = prices[:8]

    body = {
        'events': [
            {
                'title': x['title'],
                'id': next(iter(x['refs'])),
                'uid': x['uid'],
                'score': x['score'],
                'platforms': len(x['platforms']),
                'text': (x.get('text') or '')[:160],
            }
            for x in ev
        ],
        'rising': [
            {'id': x['id'], 'name': x['name'], 'uid': x['uid'], 'title': x['title'], 'gain': x['gain'], 'speed': round(x['speed'], 1)}
            for x in rs
        ],
        'releases': [
            {'key': x['key'], 'uid': x['uid'], 'title': x['title'], 'ts': x['ts']}
            for x in rel
        ],
        'gold': [
            {'key': x['key'], 'uid': x['uid'], 'brand': x['brand'], 'price': x['sellPrice']}
            for x in prices
        ],
    }

    summary = f'今日汇总 {len(ev)} 条跨平台热点、{len(rs)} 条快速上升话题、{len(rel)} 条 AI 动态'
    if prices:
        summary += f'，足金饰品报价 {prices[0]["sellPrice"]}–{prices[-1]["sellPrice"]} 元/克'
    summary += '。'

    cfg = w.settings()
    if use_ai and all(w.content.ai_config(cfg)) and w.ai_count() < int(cfg.get('quota', 0) or 0):
        try:
            topic = {
                'title': f'{day} 全网热点日报总览',
                'text': '\n'.join(f'{i}. {x["title"]}' for i, x in enumerate(ev[:8], 1)),
                'refs': {x['id']: (x['title'][:20], x['uid']) for x in body['events'][:5]},
            }
            with w.db:
                w.db.execute(
                    'insert into ai_usage values(?,1) on conflict(day) do update set total=total+1',
                    (w.stamp(time.time(), '%Y-%m-%d'),),
                )
            async with asyncio.timeout(30):
                ai_text = await w.content.analyze(topic, cfg)
            if ai_text and w.visible({'text': ai_text}):
                summary = ai_text[:300]
        except Exception:
            pass

    now_ts = int(time.time())
    with w.db:
        w.db.execute(
            'insert or replace into digests(day, ts, summary, body) values(?,?,?,?)',
            (day, now_ts, summary, json.dumps(body, ensure_ascii=False)),
        )
    if any(k.startswith('/digest') for k in (*w.public_cache,*w._building)):
        w.clear_caches()
    return dict(day=day, ts=now_ts, summary=summary, data=body)


def load(day=''):
    if day:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
            return None
        row = w.read_db().execute('select * from digests where day=?', (day,)).fetchone()
    else:
        row = w.read_db().execute('select * from digests order by day desc limit 1').fetchone()
    if not row:
        return None
    return dict(day=row['day'], ts=row['ts'], summary=row['summary'], data=json.loads(row['body']))


def to_markdown(rec):
    d = rec['data']
    lines = [f"# {rec['day']} 每日热点简报", '', rec['summary'], '']
    if d.get('events'):
        lines.append('## 跨平台热点')
        for i, x in enumerate(d['events'], 1):
            lines.append(f"{i}. [{x['title']}]({w.base}/item/{quote(x['id'], safe='')}/{x['uid']}.html)（{x['platforms']} 个来源 · {x['score']} 分）")
        lines.append('')
    if d.get('rising'):
        lines.append('## 上升最快')
        for x in d['rising']:
            lines.append(f"- [{x['title']}]({w.base}/item/{quote(x['id'], safe='')}/{x['uid']}.html)（{x['name']} · ↑{x['gain']} 名）")
        lines.append('')
    if d.get('releases'):
        lines.append('## AI 模型动态')
        for x in d['releases']:
            lines.append(f"- [{x['title']}]({w.base}/item/{quote(x['key'], safe='')}/{x['uid']}.html)")
        lines.append('')
    if d.get('gold'):
        lines.append('## 品牌足金报价')
        for x in d['gold']:
            lines.append(f"- {x['brand']}：**{x['price']} 元/克**")
        lines.append('')
    return '\n'.join(lines)


async def push_digest():
    rec = load() or await generate(use_ai=False)
    ch = w.center.alert_channels()
    if not (ch['webhook'] or ch['email']):
        w.status('digest_status', '未配置 Webhook 或告警邮箱')
        return
    text = f"[每日热点简报 {rec['day']}]\n{rec['summary']}\n详情: {w.base}/digest/{rec['day']}.html"
    sent = False
    err = ''
    if ch['webhook']:
        try:
            await w.public_post_json(os.getenv('ALERT_WEBHOOK_URL', '').strip(), {'msg_type': 'text', 'content': {'text': text}, 'text': text})
            sent = True
        except Exception as exc:
            err = w.short_error(exc)
    if ch['email']:
        try:
            await asyncio.to_thread(w.members.send, os.getenv('ALERT_EMAIL', '').strip(), f"每日热点简报 {rec['day']}", to_markdown(rec))
            sent = True
        except Exception as exc:
            err = err or type(exc).__name__
    w.status('digest_status', f'已推送 {rec["day"]} 简报' if sent else f'简报推送失败 · {err}')


async def digest_page(request: Request, day: str = ''):
    if not day and '/digest' not in w.public_cache and not list_days(1):
        await generate(use_ai=False)
    def _build():
        rec = load(day)
        if day and not rec:
            raise HTTPException(404)
        md = to_markdown(rec) if rec else ''
        return w.render(
            request,
            f"{rec['day']} 每日热点简报" if rec else '每日热点简报',
            'digest',
            digest=rec,
            digest_md=md,
            digest_days=list_days(),
            cfg=w.settings(),
        )
    ckey = f'/digest/{day}.html' if day else '/digest'
    return await w.cached_html(request, ckey, _build, renew=(digest_page,dict(day=day)))


async def digest_md(day: str):
    rec = load(day)
    if not rec:
        raise HTTPException(404)
    return PlainTextResponse(
        to_markdown(rec),
        media_type='text/markdown; charset=utf-8',
        headers={'Content-Disposition': f'inline; filename="digest-{day}.md"'},
    )


def feed(request: Request, kind: str):
    catalog = w.sources()
    title_map = {'events': '全站跨平台热点', 'rising': '全站上升最快', 'ai': 'AI 模型发布动态', 'gold': '品牌足金报价汇总'}
    items = []
    if kind == 'events':
        for x in w.events(catalog, False, False)[:30]:
            k = next(iter(x['refs']))
            items.append((x['title'], f"{w.base}/item/{quote(k, safe='')}/{x['uid']}.html", x['uid'], x.get('text', ''), x['ts']))
    elif kind == 'rising':
        for x in w.rising(catalog)[:30]:
            items.append((f"{x['title']}（{x['name']} ↑{x['gain']}）", f"{w.base}/item/{quote(x['id'], safe='')}/{x['uid']}.html", x['uid'], '', int(time.time())))
    elif kind == 'ai':
        for x in w.recent_releases(limit=30):
            items.append((x['title'], f"{w.base}/item/{quote(x['key'], safe='')}/{x['uid']}.html", x['uid'], x.get('text', ''), x['ts']))
    elif kind == 'gold':
        prices, _, _ = gold_snapshot(catalog, 7)
        for x in prices:
            items.append((f"{x['brand']} 足金 {x['sellPrice']} 元/克", f"{w.base}/item/{quote(x['key'], safe='')}/{x['uid']}.html", x['uid'], '', x['ts']))

    sig = hashlib.sha256(json.dumps([(t, g) for t, _, g, _, _ in items], ensure_ascii=False).encode()).hexdigest()[:16]
    etag = f'"{kind}-{sig}"'
    headers = {'ETag': etag, 'Cache-Control': 'public, max-age=60', 'X-Content-Type-Options': 'nosniff'}
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers=headers)

    f = FeedGenerator()
    f.title(f"{title_map[kind]} · {w.settings().get('brand') or '什么火了'}")
    f.description(title_map[kind])
    f.language('zh-CN')
    f.link(href=f'{w.base}/rss/{kind}')
    f.lastBuildDate(datetime.now(timezone.utc))
    for title, link, guid, desc, ts in reversed(items):
        e = f.add_entry()
        e.title(title)
        e.link(href=link)
        e.guid(guid, permalink=False)
        if desc:
            e.description(desc)
        if ts:
            e.pubDate(datetime.fromtimestamp(ts, timezone.utc))
    return Response(f.rss_str(), media_type='application/rss+xml', headers=headers)


def check_api_access(request: Request):
    raw_keys = [k.strip() for k in os.getenv('API_KEY', '').split(',') if k.strip()]
    if raw_keys:
        auth = request.headers.get('authorization', '')
        bearer = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
        supplied = request.headers.get('x-api-key', '') or bearer or request.query_params.get('api_key', '')
        if not supplied or not any(hmac.compare_digest(supplied.encode(), k.encode()) for k in raw_keys):
            raise HTTPException(401, '需要有效的 API_KEY')
    w.members.throttle('api:' + w.members.client_ip(request), 120, 60)


def json_etag(request: Request, payload):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
    headers = {'ETag': etag, 'Cache-Control': 'public, max-age=60', 'X-Content-Type-Options': 'nosniff'}
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers=headers)
    return Response(raw, media_type='application/json; charset=utf-8', headers=headers)


def _events_payload(view='', ai=0, limit=30):
    limit = max(1, min(limit, 30))
    rows = w.events(w.sources(), ai, view == 'cross')[:limit]
    return [
        {
            'title': x['title'],
            'score': x['score'],
            'platforms': len(x['platforms']),
            'ts': x['ts'],
            'text': x.get('text', ''),
            'refs': [{'id': k, 'name': v[0], 'uid': v[1], 'url': f'{w.base}/item/{quote(k, safe="")}/{v[1]}.html'} for k, v in x['refs'].items()],
        }
        for x in rows
    ]


def _search_payload(q='', scope='', limit=20):
    q_words = w.split_terms(q)
    if not q_words:
        return []
    limit = max(1, min(limit, 50))
    if scope not in ('boards', 'flash', 'social', 'gold'):
        scope = ''
    cond = ' and '.join('instr(h.folded,?)>0' for _ in q_words)
    return [
        {
            'id': r['id'],
            'name': r['name'],
            'uid': r['uid'],
            'title': r['title'],
            'rank': r['rank'],
            'ts': r['ts'],
            'url': f"{w.base}/item/{quote(r['id'], safe='')}/{r['uid']}.html",
        }
        for r in w.rows(
            f'''select h.id,h.uid,h.title,h.rank,h.ts,s.name from headlines h join sources s using(id)
                where s.enabled=1 and (?='' or s.section=?) and {cond}
                order by h.ts desc,h.rank,h.id limit ?''',
            scope, scope, *q_words, limit,
        )
    ]


async def api_events(request: Request, view: str = '', ai: int = 0, limit: int = 30):
    check_api_access(request)
    return json_etag(request, {'data': _events_payload(view, ai, limit)})


async def api_rising(request: Request, limit: int = 30):
    check_api_access(request)
    limit = max(1, min(limit, 30))
    return json_etag(request, {'data': w.rising(w.sources())[:limit]})


async def api_gold(request: Request, days: int = 7):
    check_api_access(request)
    prices, trend, brand_trends = gold_snapshot(w.sources(), days)
    return json_etag(request, {'prices': prices, 'trend': trend, 'brands': brand_trends})


async def api_search(request: Request, q: str = '', scope: str = '', limit: int = 20):
    check_api_access(request)
    return json_etag(request, {'q': q.strip()[:80], 'data': _search_payload(q, scope, limit)})


async def api_topics(request: Request):
    check_api_access(request)
    return json_etag(request, {'topics': w.seo.terms()})


async def api_digest(request: Request, day: str = ''):
    check_api_access(request)
    rec = load(day)
    if day and not rec:
        raise HTTPException(404)
    if not rec and not day:
        rec = await generate(use_ai=False)
    return json_etag(request, rec)


_MCP_TOOLS = [
    {
        'name': 'get_events',
        'description': '获取全网跨平台聚合热点或 AI 热点列表',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'cross': {'type': 'boolean', 'description': '仅返回至少两个平台共同报道的热点'},
                'ai': {'type': 'boolean', 'description': '仅返回 AI 相关热点'},
                'limit': {'type': 'integer', 'default': 15},
            },
        },
    },
    {
        'name': 'search_hot',
        'description': '按空格分隔的多关键词检索当前全站在榜条目',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'q': {'type': 'string', 'description': '搜索关键词，支持空格多词'},
                'scope': {'type': 'string', 'description': '可选栏目: boards/flash/social/gold'},
                'limit': {'type': 'integer', 'default': 20},
            },
            'required': ['q'],
        },
    },
    {
        'name': 'get_board',
        'description': '获取指定榜单最新采集快照条目',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'id': {'type': 'string', 'description': '榜单 ID，如 weibo、zhihu、github'},
                'limit': {'type': 'integer', 'default': 20},
            },
            'required': ['id'],
        },
    },
    {
        'name': 'get_gold',
        'description': '获取各品牌足金饰品克价及近期均价走势',
        'inputSchema': {
            'type': 'object',
            'properties': {'days': {'type': 'integer', 'default': 7}},
        },
    },
    {
        'name': 'get_digest',
        'description': '获取每日全网热点简报（默认最新一日）',
        'inputSchema': {
            'type': 'object',
            'properties': {'day': {'type': 'string', 'description': '可选日期 YYYY-MM-DD'}},
        },
    },
]


def _rpc_err(req_id, code, message):
    return JSONResponse({'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}})


async def mcp_endpoint(request: Request):
    check_api_access(request)
    try:
        payload = await request.json()
    except Exception:
        return _rpc_err(None, -32700, 'Parse error')
    if not isinstance(payload, dict) or payload.get('jsonrpc') != '2.0' or not isinstance(payload.get('method'), str):
        return _rpc_err(payload.get('id') if isinstance(payload, dict) else None, -32600, 'Invalid Request')

    req_id = payload.get('id')
    method = payload['method']
    params = payload.get('params') or {}

    if method == 'notifications/initialized':
        return Response(status_code=202)
    if method == 'initialize':
        return JSONResponse({
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': '2025-03-26',
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'whatshot-web', 'version': '0.12.0'},
            },
        })
    if method == 'tools/list':
        return JSONResponse({'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': _MCP_TOOLS}})
    if method == 'tools/call':
        name = params.get('name', '')
        args = params.get('arguments') or {}
        try:
            if name == 'get_events':
                data = _events_payload('cross' if args.get('cross') else '', int(bool(args.get('ai'))), int(args.get('limit', 15)))
            elif name == 'search_hot':
                q = str(args.get('q', '')).strip()
                if not q:
                    return _rpc_err(req_id, -32602, '缺少参数 q')
                data = _search_payload(q, str(args.get('scope', '')), int(args.get('limit', 20)))
            elif name == 'get_board':
                b = w.snapshot(w.find(str(args.get('id', ''))))
                limit = max(1, min(int(args.get('limit', 20)), 50))
                data = {'id': b['id'], 'name': b['name'], 'ts': b['ts'], 'entries': b['entries'][:limit]}
            elif name == 'get_gold':
                prices, trend, _ = gold_snapshot(w.sources(), int(args.get('days', 7)))
                data = {'prices': prices, 'trend': trend}
            elif name == 'get_digest':
                day = str(args.get('day', '')).strip()
                data = load(day) if day else (load() or await generate(use_ai=False))
                if not data:
                    return _rpc_err(req_id, -32602, '该日期暂无简报')
            else:
                return _rpc_err(req_id, -32601, f'Unknown tool: {name}')
        except HTTPException as exc:
            return _rpc_err(req_id, -32602, exc.detail)
        except Exception as exc:
            return _rpc_err(req_id, -32603, str(exc))
        return JSONResponse({
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}], 'isError': False},
        })
    return _rpc_err(req_id, -32601, f'Method not found: {method}')
