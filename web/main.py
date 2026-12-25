import sys
import threading
import logging
from web import content, members, seo, ops, center, search_tools, digest, queueing
import zlib, shutil, unicodedata
import asyncio, hashlib, hmac, ipaddress, json, os, re, secrets, socket, sqlite3, time
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, quote, unquote, urlencode
from xml.sax.saxutils import escape

import httpx
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import HTMLResponse, Response, RedirectResponse, JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBasic
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape as html_escape
from feedgen.feed import FeedGenerator
from whats_hot_api.registry import discover_and_register_routes, fetch_service
from whats_hot_api.fetch import FetchRequest, CachePolicy
from whats_hot_api.utils.feed import parse_feed
from whats_hot_api.utils.http_client import close_client
from whats_hot_api.utils.cache import cache
from whats_hot_api.config import config
from whats_hot_api.utils.logger import logger

logger.remove()  # Core logs may contain authenticated proxy URLs
discover_and_register_routes()
root = Path(__file__).parent
templates = Environment(loader=FileSystemLoader(root/'templates'), autoescape=select_autoescape())
base = os.getenv('SITE_URL','http://127.0.0.1:8790').rstrip('/')
Path('data').mkdir(exist_ok=True)
database=os.getenv('WEB_DB','data/web.sqlite')
db = sqlite3.connect(database, timeout=10)
db.row_factory = sqlite3.Row
db.executescript("""
pragma journal_mode=WAL;
pragma busy_timeout=5000;
pragma synchronous=NORMAL;
create table if not exists sources(id text primary key,name text,section text,cat text,pos int,enabled int,url text,attempt int default 0,error text default '');
create table if not exists history(id text,ts int,items text,primary key(id,ts));
create index if not exists recent on history(ts);
create table if not exists headlines(
    id text, rank integer, ts integer, uid text, title text, folded text,
    primary key(id,rank)
) without rowid;
create index if not exists headlines_uid on headlines(uid);
create index if not exists headlines_ts on headlines(ts desc, rank);
create table if not exists attempts(seq integer primary key,id text,ts integer,duration integer,total integer,error text,route text default '',used_cn integer default 0,code text default '');
create table if not exists source_diag(id text primary key,ts integer,duration integer,route text,used_cn integer,code text,http_status integer,error text,detail text,target text);
create table if not exists retries(id text primary key,next_ts integer,tries integer);
create table if not exists preferences(id text primary key,seconds int,pinned int);
create table if not exists insights(uid text primary key,ts int,body text);
create table if not exists ai_usage(day text primary key,total int);
create table if not exists settings(k text primary key,v text);
""")
for _col_def in ("route text default ''", "used_cn integer default 0", "code text default ''"):
    try:
        db.execute('alter table attempts add column ' + _col_def)
    except sqlite3.OperationalError:
        pass
nav = {'':'首页','events':'热点','boards':'热榜','flash':'快讯','social':'社媒','gold':'金价'}
social = ['wechat','telegram','substack-newsletters','personal-blogs','jike']
priority = 'weibo zhihu baidu douyin bilibili toutiao kuaishou github openai-news cls eastmoney china-gold'.split()+social
groups = {'科技':'github|v2ex|hacker|tech|openai|anthropic|it-home|ithome|juejin|36kr|hugging|arxiv','游戏':'steam|game|nga|mihoyo','娱乐':'bili|music|douban|movie|iqiyi|maoyan','财经':'stock|finance|xueqiu|eastmoney|jin10','生活':'smzdm|weather|food|travel','社区':'reddit|tieba|hupu|coolapk'}
started=time.monotonic()
modules={'events':'今日热点','first':'平台第一','top':'平台前三','flash':'快讯','ai':'AI 发布','gold':'金价','links':'常用工具','api':'开发者','more':'更多栏目'}
def layout(cfg):
    return sorted(modules,key=lambda k:int(cfg.get('sort_'+k,10*list(modules).index(k))))
icons={}
routes = {}
_initial_sources = []
for s in fetch_service.list_sources():
    host=urlsplit(s.link or '').hostname
    if host and '.' in host and re.fullmatch(r'[a-z0-9.-]+',host):
        icons[s.name]='https://'+host+'/favicon.ico'
    section = 'social' if s.name in social else {'hotlist':'boards','newsflash':'flash','gold':'gold'}[s.category]
    cat = next((k for k,v in groups.items() if re.search(v,s.name)), '综合') if section=='boards' else s.title
    choices = ((s.params or {}).get('type') or {}).get('type',{})
    for i,t in enumerate(s.types):
        key = s.name if not i else s.name+'~'+str(t)
        label = choices.get(t,t) if isinstance(choices,dict) else t
        name = s.title+(' · '+str(label) if len(s.types)>1 else '')
        routes[key]=(s.name,t)
        pos = (priority.index(s.name) if s.name in priority else 100)+i*200
        _initial_sources.append((key,name,section,cat,pos))
with db:
    db.executemany('insert or ignore into sources(id,name,section,cat,pos,enabled,url) values(?,?,?,?,?,1,"")',_initial_sources)
icons.update({'baidu':'https://www.baidu.com/favicon.ico','weibo':'https://weibo.com/favicon.ico',
              'eastmoney':'https://www.eastmoney.com/favicon.ico','wechat':'https://mp.weixin.qq.com/favicon.ico'})

def unpack(value):
    return json.loads(zlib.decompress(value) if isinstance(value,bytes) else value)

_reader=threading.local()

def read_db():
    return getattr(_reader,'connection',db)

def rows(sql,*params):
    return [dict(r) for r in read_db().execute(sql,params)]

def sources(all_rows=False):
    sql='select sources.*,coalesce(seconds,0) seconds,coalesce(pinned,0) pinned from sources left join preferences using(id) '+('' if all_rows else 'where enabled=1 ')+'order by pos,id'
    return rows(sql) if all_rows else cached('sources_enabled',lambda:rows(sql))

def settings():
    return dict(read_db().execute('select k,v from settings'))

def normalize(text):
    return unicodedata.normalize('NFKC',text).casefold()

def terms(raw):
    return tuple(normalize(w.strip()) for w in raw.splitlines() if w.strip())

blocked=terms(settings().get('blocked',''))

def visible(x):
    if not blocked:
        return True
    text=normalize(' '.join(str(x.get(k) or '') for k in ('title','text','desc','content')))
    return not any(w in text for w in blocked)

def allowed(items):
    return [x for x in items if visible(x)] if blocked else items



def safe(url):
    try:
        u=urlsplit(url or '')
        return bool(u.scheme in ('http','https') and u.hostname and '\\' not in url and not u.username)
    except ValueError:
        return False

async def resolve_public(url):
    u=urlsplit(url)
    if not safe(url) or u.scheme!='https' or u.port not in (None,443):
        raise ValueError('只允许 HTTPS')
    host=u.hostname.encode('idna').decode()
    infos=await asyncio.get_running_loop().getaddrinfo(host,443,type=socket.SOCK_STREAM)
    addrs=[]
    for info in infos:
        ip_str=info[4][0].split('%')[0]
        ip_obj=ipaddress.ip_address(ip_str)
        if not ip_obj.is_global or ip_obj.is_multicast:
            raise ValueError('非公网地址')
        addrs.append((ip_obj.version,ip_str))
    if not addrs:
        raise ValueError('无法解析地址')
    addr=next((ip for ver,ip in addrs if ver==4),addrs[0][1])
    return host,addr

async def public_bytes(url,proxy=''):
    host,addr=await resolve_public(url)
    if proxy:
        async with httpx.AsyncClient(proxy=proxy,trust_env=False,timeout=12,follow_redirects=False) as client:
            async with client.stream('GET',url,headers={'Accept-Encoding':'identity'}) as r:
                r.raise_for_status()
                data=bytearray()
                async for part in r.aiter_raw():
                    data.extend(part)
                    if len(data)>2000000:
                        raise ValueError('响应过大')
        return bytes(data)
    async with httpx.AsyncClient(trust_env=False,timeout=8) as client:
        async with client.stream('GET',httpx.URL(url).copy_with(host=addr),headers={'Host':host,'Accept-Encoding':'identity'},extensions={'sni_hostname':host}) as r:
            r.raise_for_status()
            data=bytearray()
            async for part in r.aiter_raw():
                data.extend(part)
                if len(data)>2000000:
                    raise ValueError('响应过大')
    return bytes(data)

async def public_post_json(url,payload):
    host,addr=await resolve_public(url)
    async with httpx.AsyncClient(trust_env=False,timeout=8) as client:
        r=await client.post(httpx.URL(url).copy_with(host=addr),headers={'Host':host},json=payload,extensions={'sni_hostname':host})
        r.raise_for_status()
        return r.status_code

async def rss_input(url,proxy=''):
    data=await (public_bytes(url,proxy=proxy) if proxy else public_bytes(url))
    try:
        text=data.decode('utf-8-sig')
    except UnicodeDecodeError:
        text=data.decode('gb18030',errors='replace')
    return [x.model_dump(mode='json') for x in parse_feed(text,limit=50)]

_JSON_FIELD_RE=re.compile(r'^[A-Za-z0-9_.-]{1,64}$')

def parse_json_spec(raw):
    parts=raw.split('|')
    if len(parts)!=5 or parts[0]!='json':
        raise ValueError
    _,url,list_path,title_field,url_field=parts
    if not safe(url) or not url.startswith('https://') or urlsplit(url).port not in (None,443):
        raise ValueError
    if list_path and not _JSON_FIELD_RE.fullmatch(list_path):
        raise ValueError
    if not _JSON_FIELD_RE.fullmatch(title_field) or (url_field and not _JSON_FIELD_RE.fullmatch(url_field)):
        raise ValueError
    return url,list_path,title_field,url_field

def _pick_path(obj,path):
    cur=obj
    for seg in path.split('.'):
        if not seg:
            continue
        if isinstance(cur,dict):
            cur=cur.get(seg)
        else:
            return None
    return cur

async def json_input(spec,proxy=''):
    url,list_path,title_field,url_field=parse_json_spec(spec)
    raw=await (public_bytes(url,proxy=proxy) if proxy else public_bytes(url))
    data=json.loads(raw.decode('utf-8-sig'))
    rows=_pick_path(data,list_path) if list_path else data
    if not isinstance(rows,list):
        raise ValueError('JSON 列表路径无效')
    out=[]
    for row in rows[:50]:
        if not isinstance(row,dict):
            continue
        title=str(_pick_path(row,title_field) or '').strip()
        if not title:
            continue
        link=str(_pick_path(row,url_field) or '') if url_field else ''
        out.append(dict(title=title[:300],url=link if safe(link) else '',desc=str(row.get('desc') or row.get('summary') or '')[:1200],hot=row.get('hot')))
    return out

def index_titles(key,ts,items):
    db.execute('delete from headlines where id=?',(key,))
    db.executemany('insert into headlines values(?,?,?,?,?,?)',(
        (key,i,ts,x['uid'],x['title'],normalize(x['title']))
        for i,x in enumerate(allowed(items),1)
    ))

def sync_titles():
    # Also repair the index after running an older release on the same volume.
    with db:
        for r in rows('''select id,
            (select max(ts) from history where id=s.id) latest,
            (select ts from headlines where id=s.id and rank=1) indexed_ts
            from sources s'''):
            if r['latest']!=r['indexed_ts']:
                index_titles(r['id'],r['latest'],snapshot(r)['entries'])

def record(key,now,start,total,error='',*,route='direct',used_cn=0,code='',http_status=0,detail='',target='',changed=True,retry_after=0):
    queueing.observe(key,now,error,changed)
    center.record(now,error)
    dur=round((time.monotonic()-start)*1000)
    code_val=code or ('OK' if not error else '')
    db.execute('insert into attempts(id,ts,duration,total,error,route,used_cn,code) values(?,?,?,?,?,?,?,?)',
               (key,now,dur,total,error,route,int(bool(used_cn)),code_val))
    db.execute('insert or replace into source_diag(id,ts,duration,route,used_cn,code,http_status,error,detail,target) values(?,?,?,?,?,?,?,?,?,?)',
               (key,now,dur,route,int(bool(used_cn)),code_val,int(http_status or 0),error,detail,target))
    if error:
        prior=db.execute('select tries from retries where id=?',(key,)).fetchone()
        tries=prior[0]+1 if prior else 1
        paused=tries>=3 or db.execute('select 1 from pauses where id=?',(key,)).fetchone()
        delays={'HTTP_403':(1800,3600,21600),'HTTP_404':(3600,21600,86400),
                'HTTP_429':(900,1800,3600),'PROXY_ERROR':(120,600,3600),
                'PARSE_ERROR':(900,3600,21600),'EMPTY_DATA':(300,900,3600)}
        delay=max(retry_after,delays.get(code,(60,180,3600))[2 if paused else tries-1])
        retry=0 if paused else now+delay
        db.execute('insert or replace into retries values(?,?,?)',(key,retry,tries if retry else 0))
        if paused:
            db.execute('insert or replace into pauses values(?,?)',(key,now+delay))
    else:
        db.execute('delete from pauses where id=?',(key,))
        db.execute('delete from retries where id=?',(key,))

def short_error(exc):
    return ops.classify_error(exc)['short']

locks=set()
_bg_tasks=set()
def _spawn_bg(coro):
    task=asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task
async def collect(s,force_cn=False):
    key=s['id']
    if key in locks or len(locks)>=ops.concurrency:
        return dict(ok=False,total=0,duration=0,route='',used_cn=0,code='BUSY',error='采集任务繁忙',detail='并发槽位已满，请稍后重试')
    locks.add(key)
    start=time.monotonic()
    route='direct'
    used_cn=0
    detail=''
    target=''
    try:
        if s['url'].startswith('json|'):
            raw_target=s['url'].split('|',2)[1]
            target=ops.sanitize_url(raw_target)
            async def _fetch_once(p=''):
                return await (json_input(s['url'],proxy=p) if p else json_input(s['url']))
        elif s['url']:
            target=ops.sanitize_url(s['url'])
            async def _fetch_once(p=''):
                return await (rss_input(s['url'],proxy=p) if p else rss_input(s['url']))
        else:
            async def _fetch_once(p=''):
                if p:
                    with ops.use_cn_proxy():
                        result=await fetch_service.fetch(FetchRequest(*routes[key],limit=50,cache_policy=CachePolicy.REFRESH))
                else:
                    result=await fetch_service.fetch(FetchRequest(*routes[key],limit=50,cache_policy=CachePolicy.REFRESH))
                data=result.data.model_dump(mode='json')['data']
                if not data:
                    raise ValueError('empty')
                return data
        with ops.trace_requests() as trace:
            if (force_cn and ops.cn_proxy) or ops.should_use_cn(key):
                route='cn_proxy'
                used_cn=1
                async with asyncio.timeout(22):
                    items=await _fetch_once(ops.cn_proxy)
                ops.mark_cn_routed(key)
                detail='已通过国内代理直接采集成功'
            elif ops.cn_fallback and ops.cn_proxy:
                try:
                    async with asyncio.timeout(12):
                        items=await _fetch_once()
                    detail='直连采集成功（未使用国内代理）'
                except Exception as exc1:
                    d1=ops.classify_error(exc1)
                    if not target and d1['target']:
                        target=d1['target']
                    route='fallback_cn'
                    used_cn=1
                    try:
                        async with asyncio.timeout(18):
                            items=await _fetch_once(ops.cn_proxy)
                    except Exception as exc2:
                        d2=ops.classify_error(exc2)
                        if not target and d2['target']:
                            target=d2['target']
                        detail=f"直连失败({d1['code']}: {d1['short']}) → 国内代理重试失败({d2['code']}: {d2['short']})"
                        if not target and trace:
                            target=trace[-1][0]
                        raise exc2
                    ops.mark_cn_routed(key)
                    detail=f"直连失败({d1['code']}: {d1['short']}) → 已切国内代理成功"
            else:
                async with asyncio.timeout(22):
                    items=await _fetch_once()
                detail='直连采集成功（未启用国内代理）'
            if not target and trace:
                target=trace[-1][0]
        if not items:
            raise ValueError('empty')
        for x in items:
            if not safe(x.get('url')):
                x['url']=''
            x['uid']=hashlib.sha256((key+'|'+str(x.get('url') or '')+'|'+x['title']).encode()).hexdigest()[:20]
            x['text']=(x.get('desc') or x.get('content') or '')[:1200]
        now=int(time.time())
        sig=hashlib.sha256(json.dumps([(x['uid'],x.get('hot'),x.get('sellPrice')) for x in items],ensure_ascii=False).encode()).hexdigest()
        prev=db.execute('select ts,items from history where id=? order by ts desc limit 1',(key,)).fetchone()
        same=False
        if prev:
            prev_items=unpack(prev[1])
            prev_sig=hashlib.sha256(json.dumps([(x.get('uid'),x.get('hot'),x.get('sellPrice')) for x in prev_items],ensure_ascii=False).encode()).hexdigest()
            same=(sig==prev_sig)
        with db:
            members.scan(s,items)
            record(key,now,start,len(items),route=route,used_cn=used_cn,code='OK',detail=detail,target=target,changed=not same)
            same=same and now-prev[0]<21600
            if s['section']=='boards' and '/' in public_cache and not public_cache['/'][4]:
                public_cache.pop('/',None)
            if not prev:
                # Do not keep a "waiting for first collection" card for the full TTL.
                for path,entry in list(public_cache.items()):
                    if key in entry[6].get('waiting',()):
                        public_cache.pop(path,None)
            if not same or not db.execute('select 1 from headlines where id=? limit 1',(key,)).fetchone():
                index_titles(key,now,items)
            if same:
                db.execute("insert into settings values('dedup_saved','1') on conflict(k) do update set v=cast(cast(v as int)+1 as text)")
            else:
                db.execute('insert or replace into history values(?,?,?)',(key,now,zlib.compress(json.dumps(items,ensure_ascii=False).encode(),3)))
            db.execute('update sources set attempt=?,error="" where id=?',(now,key))
        return dict(ok=True,total=len(items),duration=round((time.monotonic()-start)*1000),route=route,used_cn=used_cn,code='OK',error='',detail=detail)
    except Exception as e:
        info=ops.classify_error(e)
        err=info['short']
        if not target and info['target']:
            target=info['target']
        if not detail:
            if route=='cn_proxy':
                detail=f"国内代理直访失败({info['code']}: {err})"
            else:
                detail=f"直连失败({info['code']}: {err})" + ('' if ops.cn_proxy else '，当前未配置国内代理')
        with db:
            now=int(time.time())
            record(key,now,start,0,err,route=route,used_cn=used_cn,code=info['code'],http_status=info['http_status'],detail=detail,target=target,retry_after=info.get('retry_after',0))
            db.execute('update sources set attempt=?,error=? where id=?',(now,err,key))
        return dict(ok=False,total=0,duration=round((time.monotonic()-start)*1000),route=route,used_cn=used_cn,code=info['code'],error=err,detail=detail)
    finally:
        locks.discard(key)

async def scheduler():
    cleanup=0
    # Refill free slots without waiting for a slow source to finish.
    async with asyncio.TaskGroup() as workers:
        while True:
            due=[]
            try:
                now=int(time.time())
                if now>=cleanup:
                    with db:
                        db.execute('delete from insights where ts<?',(now-2592000,))
                        db.execute('delete from attempts where seq<=(select max(seq)-5000 from attempts)')
                        db.execute('delete from headlines where ts<?',(now-2592000,))
                        db.execute('delete from history where ts<?',(now-2592000,))
                    cleanup=now+3600
                cfg=settings()
                interval=int(cfg.get('interval',1800))
                free=max(0,ops.concurrency-len(locks)-queueing.waiting())
                due=ops.due(now,interval) if free and cfg.get('schedule','1')=='1' else []
                pending=[s for s in due if s['id'] not in locks]
                for source in pending[:free]:
                    workers.create_task(collect(source))
            except Exception as exc:
                status('scheduler_error',type(exc).__name__)
            await asyncio.sleep(3 if due or locks else 30)

@asynccontextmanager
async def lifespan(app):
    sync_titles()
    manual=asyncio.create_task(queueing.worker())
    seo_task=asyncio.create_task(seo.jobs())
    maintenance=asyncio.create_task(members.maintenance())
    ai_task=asyncio.create_task(ai_loop())
    task=asyncio.create_task(scheduler()) if os.getenv('COLLECT','1')=='1' else None
    warmer=asyncio.create_task(home_loop())
    pages=asyncio.create_task(page_loop())
    yield
    warmers=[warmer,pages,*_building.values()]
    for pending in warmers:
        pending.cancel()
    await asyncio.gather(*warmers,return_exceptions=True)
    manual.cancel()
    with suppress(asyncio.CancelledError):
        await manual
    seo_task.cancel()
    with suppress(asyncio.CancelledError):
        await seo_task
    maintenance.cancel()
    with suppress(asyncio.CancelledError):
        await maintenance
    ai_task.cancel()
    with suppress(asyncio.CancelledError):
        await ai_task
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    await close_client()
    await cache.close()

public_cache={}
_building={}
_warm_keys=set()
_cache_reset=asyncio.Event()
_mem_cache={}
_cache_rev=0
def clear_caches():
    global _cache_rev
    _cache_rev+=1
    _cache_reset.set()
    public_cache.clear()
    _warm_keys.clear()
    _mem_cache.clear()
def data_fingerprint():
    s=db.execute("select coalesce(sum(enabled),0),coalesce(sum(enabled=1 and attempt>0 and error=''),0)>0 from sources").fetchone()
    has_h=1 if db.execute('select 1 from headlines limit 1').fetchone() else 0
    return (s[0],s[1],has_h,blocked,_cache_rev)
def cached(key,builder,extra=None,ttl=None):
    if hasattr(_reader,'connection'):
        return builder()
    ttl_s=max(ops.ttl,60) if ttl is None else ttl
    if ttl_s<=0:
        return builder()
    full_key=(key,data_fingerprint(),extra)
    hit=_mem_cache.get(full_key)
    now_mono=time.monotonic()
    if hit and hit[0]>now_mono:
        _mem_cache[full_key]=_mem_cache.pop(full_key)
        return hit[1]
    val=builder()
    if len(_mem_cache)>=128:
        for k in [k for k,v in _mem_cache.items() if v[0]<=now_mono]:
            _mem_cache.pop(k,None)
        while len(_mem_cache)>=128:
            _mem_cache.pop(next(iter(_mem_cache)))
    _mem_cache[full_key]=(now_mono+ttl_s,val)
    return val
def split_terms(q):
    return [normalize(w) for w in q.strip()[:80].split()[:5] if w.strip()]
def highlight(text,query):
    raw=str(text or '')
    words=sorted({w for w in query.strip()[:80].split()[:5] if w},key=len,reverse=True)
    if not words:
        return html_escape(raw)
    pat=re.compile('('+'|'.join(re.escape(w) for w in words)+')',re.I)
    out=[]
    for i,part in enumerate(pat.split(raw)):
        if part:
            out.append(f'<mark>{html_escape(part)}</mark>' if i%2 else str(html_escape(part)))
    return Markup(''.join(out))
app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
app.add_middleware(GZipMiddleware,minimum_size=1200,compresslevel=4)
_preload_slot=asyncio.Lock()
@app.middleware('http')
async def static_cache(request:Request,call_next):
    if request.method=='GET' and request.headers.get('x-whatshot-preload')=='1':
        if not ops.ttl:
            return Response(status_code=204,headers={'Cache-Control':'no-store'})
        try:
            await asyncio.wait_for(_preload_slot.acquire(),timeout=1)
        except TimeoutError:
            return Response(status_code=204,headers={'Cache-Control':'no-store'})
        try:
            return await call_next(request)
        finally:
            _preload_slot.release()
    response=await call_next(request)
    if request.url.path.startswith('/static/') and response.status_code==200:
        response.headers['Cache-Control']='public, max-age=31536000, immutable' if 'v' in request.query_params else 'public, max-age=3600'
    return response
app.mount('/static',StaticFiles(directory=root/'static'))
def stamp(t,fmt='%m-%d %H:%M'):
    return datetime.fromtimestamp(t).strftime(fmt) if t else '等待采集'
def hotfmt(v):
    if v is None:
        return ''
    if isinstance(v,(int,float)) and not isinstance(v,bool):
        if v>=1e8:
            return f'{v/1e8:.1f}亿'
        if v>=1e4:
            return f'{v/1e4:.1f}万'
        return str(int(v) if isinstance(v,float) and v.is_integer() else v)
    return str(v)
assets={name:hashlib.sha256((root/'static'/name).read_bytes()).hexdigest()[:8] for name in ('site.css','site.js','discover.js')}
templates.globals.update(modules=modules,icons=icons,layout=layout,stamp=stamp,hotfmt=hotfmt,highlight=highlight,assets=assets,nav=nav,base=base,admin_path=settings().get('admin_path','/admin'))

def render(req,title,section='',**ctx):
    ctx['friends']={}
    categories=json.loads(ctx['cfg'].get('link_categories','{}'))
    for name,url in json.loads(ctx['cfg'].get('links','[]')):
        ctx['friends'].setdefault(categories.get(url,'友情链接'),[]).append((name,url))
    parts={}
    body=templates.get_template('page.html').render(title=title,section=section,
        parts=parts if not section and ops.ttl else None,**seo.metadata(req,title,section,ctx),**ctx)
    response=HTMLResponse(body,headers={
        'X-Frame-Options':'DENY',
        'X-Content-Type-Options':'nosniff',
        'Referrer-Policy':'strict-origin-when-cross-origin',
        'Cache-Control':'no-store',
        'Content-Security-Policy':"default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    })
    # Only the empty shells are reusable. Favorites are fetched by site.js.
    if ops.ttl and section in ('search','saved') and not ctx.get('q'):
        response.headers['Cache-Control']=f'private, max-age={min(ops.ttl,30)}'
    response.home_parts=parts
    response.waiting=tuple(b['id'] for b in ctx.get('cards',()) if not b['ts'])
    return response

def snapshot(s,ts=0):
    r=read_db().execute('select ts,items from history where id=? and ts<=? order by ts desc limit 1',(s['id'],ts or 9999999999)).fetchone()
    return dict(s,ts=r[0] if r else 0,entries=allowed(unpack(r[1])) if r else [])

_snapshot=snapshot

def snapshots(items):
    items=list(items)
    if not items:
        return []
    if snapshot is not _snapshot:
        return [snapshot(s) for s in items]
    ids=[s['id'] for s in items]
    latest={
        r['id']:(r['ts'],allowed(unpack(r['items'])))
        for r in read_db().execute(
            f"""with wanted(id) as (values {','.join(['(?)']*len(ids))})
                select h.id,h.ts,h.items from wanted w join history h
                on h.rowid=(select rowid from history where id=w.id order by ts desc limit 1)""",
            ids,
        )
    }
    return [dict(s,ts=latest.get(s['id'],(0,[]))[0],entries=latest.get(s['id'],(0,[]))[1]) for s in items]

def find(key):
    result=rows('select * from sources where id=? and enabled=1',key)
    if not result:
        raise HTTPException(404)
    return result[0]

# Bound concurrent history scans and leave the request loop free for other pages.
trend_slots=asyncio.Semaphore(2)

def disk_trend(key,uid,include_hidden=False):
    connection=sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    try:
        return read_trend(connection,key,uid,include_hidden)
    finally:
        connection.close()

def read_trend(connection,key,uid,include_hidden=False):
    item=None
    points=[]
    metric=None
    # Check the stable ASCII identifier before decoding a full 50-item list.
    for r in connection.execute('select ts,items from history where id=? order by ts desc',(key,)):
        raw=zlib.decompress(r[1]) if isinstance(r[1],bytes) else r[1].encode()
        if uid.encode() not in raw:
            continue
        entries=json.loads(raw)
        for rank,x in enumerate(entries if include_hidden else allowed(entries),1):
            if x['uid']==uid:
                if item is None:
                    item=x
                    metric=next((k for k in ('sellPrice','hot') if x.get(k) is not None),None)
                points.append((r[0],x.get(metric) if metric else rank,rank))
                break
    return item,points,metric

def board_version(key,uid=''):
    # Two index seeks, even when the board has years of history.
    bounds=db.execute('select (select min(ts) from history where id=?),(select max(ts) from history where id=?)',(key,key)).fetchone()
    ins=db.execute('select ts from insights where uid=?',(uid,)).fetchone() if uid else None
    return (*bounds,ins[0] if ins else 0,blocked)

def build_home(builder):
    connection=sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)
    try:
        connection.row_factory=sqlite3.Row
        _reader.connection=connection
        connection.execute('begin')
        return builder()
    finally:
        del _reader.connection
        connection.close()

async def home_loop():
    while True:
        entry=public_cache.get('/')
        if ops.ttl and (not entry or entry[0]<=time.monotonic()):
            req=Request(dict(type='http',method='GET',path='/',headers=[],query_string=b''))
            req.state.warming=True
            try:
                await page(req)
            except Exception:
                logging.exception('首页预生成失败')
                await asyncio.sleep(10)
        await asyncio.sleep(1)

def page_key(section,*,cat='',page=1,ai=0,days=7,scope='',view=''):
    params=dict(cat=cat,page=page if page>1 else 0,ai=int(bool(ai)),
                days=30 if days==30 else 0,scope=scope,view=view)
    query=urlencode([(k,v) for k,v in params.items() if v])
    return '/'+section+('?'+query if query else '')

def warm_targets():
    # Use enabled sources, including custom categories, instead of the navigation shortcuts.
    catalog=sources()
    targets={}
    def listing(section,**params):
        targets[page_key(section,**params)]=(page,dict(section=section,**params))
    for section in (*nav,'ai-timeline','developers','search','saved'):
        if section and section!='events':
            listing(section)
    targets['/topics']=(seo.topic,{})
    targets['/archive']=(seo.archive,{})
    for day in digest.list_days():
        targets['/digest']=(digest.digest_page,{})
        targets[f'/digest/{day}.html']=(digest.digest_page,dict(day=day))
    counts={}
    for src in catalog:
        for cat in {'',src['cat']}:
            key=(src['section'],cat)
            counts[key]=counts.get(key,0)+1
    # Make all category landing pages available before their deeper pagination.
    for section,cat in counts:
        listing(section,cat=cat)
    for view in ('','cross','rising'):
        for ai in (0,1):
            listing('events',ai=ai,view=view)
    for (section,cat),n in counts.items():
        for days in ((7,30) if section=='gold' else (7,)):
            for num in range(1,(n+7)//8+1):
                listing(section,cat=cat,page=num,days=days)
    for scope in ('','boards','flash','social','gold'):
        n=counts.get((scope,''),0) if scope else len(catalog)
        for num in range(1,max(1,(n+7)//8)+1):
            listing('search',scope=scope,page=num)
    for word in seo.terms():
        targets[f'/topic/{word}.html']=(seo.topic,dict(word=word))
    for path in search_tools.collections():
        targets[path]=(search_tools.show,dict(path=path))
    for day in seo.days():
        targets[f'/archive/{day}.html']=(seo.archive,dict(day=day))
    for row in read_db().execute('''select id from sources s where enabled=1 and
            exists(select 1 from history where id=s.id) order by pos,id'''):
        targets['/board/'+row[0]]=(board,dict(key=row[0]))
    return catalog,targets

async def read_page(builder):
    if database==':memory:':
        return builder()
    return await asyncio.to_thread(build_home,builder)

async def warm_pages():
    if not ops.ttl or ops.maintenance:
        return
    revision=_cache_rev
    catalog,targets=await read_page(warm_targets)
    if revision!=_cache_rev or not ops.ttl:
        return
    _warm_keys.clear()
    _warm_keys.update(targets)
    # Rebuild active history, detail and trend URLs without retaining requests or cookies.
    for key,entry in list(public_cache.items()):
        if key not in targets and 'renew' in entry[6]:
            targets[key]=entry[6]['renew']
    for key,(handler,params) in targets.items():
        if revision!=_cache_rev or not ops.ttl or ops.maintenance:
            break
        entry=public_cache.get(key)
        if entry and entry[0]>time.monotonic():
            continue
        path,_,query=key.partition('?')
        req=Request(dict(type='http',method='GET',path=path,headers=[(b'x-whatshot-preload',b'1')],
                         query_string=query.encode()))
        req.state.warming=True
        req.state.catalog=catalog
        try:
            await handler(req,**params)
        except HTTPException as exc:
            if exc.status_code==404:
                public_cache.pop(key,None)
            else:
                logging.exception('公开页预生成失败')
        except Exception:
            logging.exception('公开页预生成失败')
        await asyncio.sleep(.001)

async def page_loop():
    while True:
        _cache_reset.clear()
        try:
            await warm_pages()
        except Exception:
            logging.exception('读取公开页清单失败')
        with suppress(TimeoutError):
            await asyncio.wait_for(_cache_reset.wait(),timeout=max(1,min(10,ops.ttl//6)))

def cache_entry(key,builder,has_cards_fn,version):
    res=builder()
    meta={'snapshot_time':getattr(res,'snapshot_time',None),'item':getattr(res,'visit_item',None)}
    if res.waiting:
        meta['waiting']=res.waiting
    if key=='/':
        meta['parts']=res.home_parts
    etag='"'+hashlib.sha256(res.body).hexdigest()[:16]+'"'
    headers={k:v for k,v in res.headers.items() if k!='content-length'}
    if not headers['cache-control'].startswith('private'):
        headers['cache-control']=f'public, max-age={min(ops.ttl,30)}, stale-while-revalidate=30'
    headers['etag']=etag
    # Thousands of pages share large, repetitive lists of source links.
    return (time.monotonic()+ops.ttl,zlib.compress(res.body,1),headers,etag,
            bool(has_cards_fn()) if has_cards_fn else True,version,meta)

async def cached_html(request,cache_key,builder,*,version=None,has_cards_fn=None,renew=None):
    warming=getattr(request.state,'warming',False)
    async def render_page(build):
        if cache_key.startswith(('/item/','/trend/')):
            async with trend_slots:
                return await read_page(build)
        return await read_page(build)

    async def generate(revision,ver,refresh=False):
        try:
            entry=await render_page(lambda:cache_entry(cache_key,builder,has_cards_fn,ver))
            if revision!=_cache_rev or not ops.ttl:
                return None
            public_cache[cache_key]=entry
            # Keep all catalog pages, plus 512 recently visited deep links.
            if len(public_cache)>len(_warm_keys)+513:
                for k in list(public_cache):
                    if k!='/' and k not in _warm_keys:
                        public_cache.pop(k)
                        if len(public_cache)<=len(_warm_keys)+513:
                            break
            if not refresh and (not warming or cache_key=='/'):
                ops.misses+=1
            return entry
        except Exception as exc:
            if not refresh:
                raise
            if isinstance(exc,HTTPException) and exc.status_code==404:
                public_cache.pop(cache_key,None)
            else:
                logging.exception('公开页刷新失败')
        finally:
            _building.pop(cache_key,None)

    while True:
        if not ops.ttl:
            res=await render_page(builder)
            if hasattr(res,'snapshot_time'):
                request.state.snapshot_time=res.snapshot_time
                request.state.visit_item=res.visit_item
            return res
        ver=blocked if version is None else version
        entry=public_cache.get(cache_key)
        now=time.monotonic()
        if entry and entry[5]==ver and (entry[0]>now or (not warming and entry[0]+300>now)):
            status='HIT' if entry[0]>now else 'STALE'
            if status=='STALE' and cache_key not in _building:
                _building[cache_key]=asyncio.create_task(generate(_cache_rev,ver,refresh=True))
            if not warming:
                ops.hits+=1
                public_cache[cache_key]=public_cache.pop(cache_key)
            break
        task=_building.get(cache_key)
        status='HIT' if task else 'MISS'
        if task is None:
            task=_building[cache_key]=asyncio.create_task(generate(_cache_rev,ver))
        entry=await asyncio.shield(task)
        if entry is not None and entry[5]==ver and public_cache.get(cache_key) is entry:
            if status=='HIT' and not warming:
                ops.hits+=1
            break
        if warming:
            return Response(status_code=204)
    meta=entry[6]
    if not warming and renew:
        meta['renew']=renew
    if meta['snapshot_time'] is not None:
        request.state.snapshot_time=meta['snapshot_time']
        request.state.visit_item=meta['item']
    if warming:
        return Response(status_code=204)
    headers=dict(entry[2])
    headers['x-page-cache']=status
    if cache_key=='/':
        headers['x-home-cache']=status
    if request.headers.get('if-none-match')==entry[3]:
        return Response(status_code=304,headers={k:v for k,v in headers.items() if k!='content-type'})
    return HTMLResponse(zlib.decompress(entry[1]),headers=headers)

@app.get('/board/{key}')
@app.get('/item/{key}/{uid}.html')
async def board(request:Request,key:str,uid:str='',ts:int=0):
    s=find(key)
    preload=request.headers.get('x-whatshot-preload')=='1'
    if not s['attempt'] and not ts and not uid and preload and not getattr(request.state,'warming',False):
        return Response(status_code=204,headers={'Cache-Control':'no-store'})
    if not preload and not uid and not ts and not s['attempt'] and center.collecting() and len(locks)<ops.concurrency and key not in locks and not queueing.occupied(key) and not queueing.waiting():
        _spawn_bg(collect(s))
    if not 0<=ts<=9999999999:
        raise HTTPException(400,'时间无效')
    if uid and not re.fullmatch('[a-f0-9]{20}',uid):
        raise HTTPException(404)
    request.state.visit_source=s
    def _build():
        b=snapshot(s,ts)
        if ts and ts!=b['ts']:
            raise HTTPException(404,'该快照不存在或已过期')
        times=[r[0] for r in read_db().execute('select ts from history where id=? order by ts desc',(key,))]
        days={}
        for t in times:
            days.setdefault(stamp(t,'%Y-%m-%d'),[]).append(t)
        index=times.index(b['ts']) if times else 0
        older=times[index+1] if index+1<len(times) else None
        newer=times[index-1] if index else None
        if older and s['section']=='boards':
            previous=snapshot(s,older)
            ranks={x['uid']:i for i,x in enumerate(previous['entries'],1)}
            for rank,x in enumerate(b['entries'],1):
                old=ranks.get(x['uid'])
                x['delta']=old-rank if old else None
        return render(request,s['name'],s['section'],board=b,days=days,older=older,
                      newer=newer,selected=stamp(b['ts'],'%Y-%m-%d'),cfg=settings())
    if not uid:
        ckey=f'/board/{key}?ts={ts}' if ts else f'/board/{key}'
        return await cached_html(request,ckey,_build,version=board_version(key),renew=(board,dict(key=key,ts=ts)))
    def _build_item():
        b=snapshot(s)
        item,points,metric=read_trend(read_db(),key,uid)
        if not item or not visible(item):
            raise HTTPException(404)
        note=read_db().execute('select body from insights where uid=?',(uid,)).fetchone()
        insight=note[0] if note and visible({'text':note[0]}) else ''
        res=render(request,item['title'],s['section'],board=b,item=item,related=seo.related(item),picture=seo.cover(item) and any(x['uid']==uid for x in b['entries']),points=points[::-1],
                   best=min(p[2] for p in points),metric=metric,insight=insight,cfg=settings())
        res.snapshot_time=points[0][0]
        res.visit_item={'uid':item['uid'],'title':item['title']}
        return res
    return await cached_html(request,f'/item/{key}/{uid}.html',_build_item,version=board_version(key,uid),
                             renew=(board,dict(key=key,uid=uid)))

@app.get('/item/{key}/{uid}')
async def legacy_item(key:str,uid:str):
    find(key)
    if not re.fullmatch('[a-f0-9]{20}',uid):
        raise HTTPException(404)
    return RedirectResponse('/item/'+quote(key)+'/'+uid+'.html',301)

@app.get('/api/{key}')
@app.get('/rss/{key}')
async def export(request:Request,key:str):
    if request.url.path.startswith('/rss/') and key in ('events','rising','ai','gold'):
        return digest.feed(request,key)
    b=snapshot(find(key))
    etag=f'"{b["ts"]}-{len(b["entries"])}"'
    headers={'ETag':etag,'Cache-Control':'public, max-age=60','X-Content-Type-Options':'nosniff'}
    if request.headers.get('if-none-match')==etag:
        return Response(status_code=304,headers=headers)
    if request.url.path.startswith('/api/'):
        return JSONResponse({'name':b['name'],'time':b['ts'],'data':b['entries']},headers=headers)
    quoted_key=quote(key,safe='')
    f=FeedGenerator()
    f.title(b['name'])
    f.description(b['name'])
    f.language('zh-CN')
    f.link(href=base+'/board/'+quoted_key)
    if b['ts']:
        f.lastBuildDate(datetime.fromtimestamp(b['ts'],timezone.utc))
    for x in reversed(b['entries']):
        e=f.add_entry()
        e.title(x['title'])
        e.link(href=x['url'] or base+'/item/'+quoted_key+'/'+x['uid']+'.html')
        e.guid(x['uid'],permalink=False)
        if x.get('text'):
            e.description(x['text'])
        raw_ts=x.get('timestamp')
        item_ts=raw_ts/1000 if isinstance(raw_ts,(int,float)) and raw_ts>1e12 else raw_ts if isinstance(raw_ts,(int,float)) and 1e9<=raw_ts<=1e11 else b['ts']
        if item_ts:
            e.pubDate(datetime.fromtimestamp(item_ts,timezone.utc))
    return Response(f.rss_str(),media_type='application/rss+xml',headers=headers)

def xml_links(paths,index=False):
    root_tag,tag=('sitemapindex','sitemap') if index else ('urlset','url')
    body=''.join(f'<{tag}><loc>{escape(base+quote(p))}</loc></{tag}>' for p in paths)
    return Response(f'<{root_tag} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</{root_tag}>',media_type='application/xml')

def sitemap_paths():
    return ['/'+n for n in (*nav,'ai-timeline','developers')]+['/board/'+s['id'] for s in sources()]

@app.get('/sitemap.xml')
async def sitemap():
    n=db.execute('select count(*) from headlines join sources using(id) where enabled=1').fetchone()[0]
    size=int(settings().get('shard',10000))
    return xml_links(['/sitemap/boards.xml','/sitemap/topics.xml']+[f'/sitemap/{i}.xml' for i in range(1,(n+size-1)//size+1)],True)

@app.get('/sitemap/boards.xml')
async def boards_map():
    return xml_links(sitemap_paths()+seo.extra_paths()+digest.extra_paths())

@app.get('/sitemap/{number:int}.xml')
async def items_map(number:int):
    if not 1<=number<=100000:
        raise HTTPException(404)
    size=int(settings().get('shard',10000))
    result=rows('''select h.id,h.uid from headlines h join sources using(id)
        where enabled=1 order by h.id,h.rank limit ? offset ?''',size,(number-1)*size)
    if not result:
        raise HTTPException(404)
    return xml_links(['/item/'+r['id']+'/'+r['uid']+'.html' for r in result])

@app.get('/robots.txt')
async def robots():
    return Response('User-agent: *\nDisallow: /admin\nSitemap: '+base+'/sitemap.xml',media_type='text/plain')

csrf=secrets.token_urlsafe(32)
async def auth(request:Request,user=Depends(HTTPBasic())):
    pw=os.getenv('ADMIN_PASSWORD','')
    ip=members.client_ip(request)
    if not pw or user.username!='admin' or not hmac.compare_digest(user.password.encode(),pw.encode()):
        members.throttle('admin_fail:'+ip,20,600)
        raise HTTPException(401,headers={'WWW-Authenticate':'Basic'})

ADMIN_TABS=(
    'overview','queue','failures','analytics','tasks','transfer','audit',
    'sources','runtime','quality','storage','collector',
    'content','friends','design','searchTools','seo','members','logs',
)

@app.api_route('/admin',methods=['GET','POST'],dependencies=[Depends(auth)])
async def admin(request:Request):
    if request.method=='GET':
        tab=request.query_params.get('tab','')
        if not tab:
            if request.query_params.get('edit'):
                tab='sources'
            elif request.query_params.get('user'):
                tab='members'
            elif request.query_params.get('imported'):
                tab='transfer'
            else:
                tab='overview'
        if tab=='queue' and request.query_params.get('progress')=='1':
            html=templates.get_template('progress.html').render(queue=queueing.dashboard(True),csrf=csrf,cfg=settings())
            return HTMLResponse(html,headers={'Cache-Control':'no-store','X-Frame-Options':'DENY'})
        if tab not in ADMIN_TABS:
            tab='overview'
        cfg_all=settings()
        counts=rows('''select count(*) total,coalesce(sum(enabled=0),0) disabled,
            coalesce(sum(enabled=1 and attempt=0),0) pending,
            coalesce(sum(enabled=1 and error!=''),0) failed,
            coalesce(sum(enabled=1 and attempt>0 and error=''),0) success from sources''')[0]
        logs=rows('select a.*,s.name from attempts a join sources s using(id) order by seq desc limit ?',(50 if tab=='logs' else 10)) if tab in ('overview','logs') else []
        health=dict(minutes=int((time.monotonic()-started)/60),busy=len(locks),
            free=round(shutil.disk_usage('data').free/2**30,1),size=round(db.execute('pragma page_count').fetchone()[0]*
            db.execute('pragma page_size').fetchone()[0]/2**20,1),
            retry=db.execute('select count(*) from retries join sources using(id) where enabled=1 and next_ts>0').fetchone()[0],
            auto=center.collecting())
        insights=rows('''select i.uid,i.ts,coalesce(max(h.title),'历史条目') title,coalesce(max(h.id),'') board_id
            from insights i left join headlines h on h.uid=i.uid group by i.uid order by i.ts desc limit 20''') if tab=='content' else []
        digests=rows('select day,ts,summary from digests order by day desc limit 10') if tab=='content' else []
        cn_routed_count=sum(1 for exp in ops.cn_routed.values() if exp>time.monotonic()) if tab=='collector' else 0
        cn_cfg=ops.cn_proxy_view(cfg_all) if tab=='collector' else {}
        global_alerts=center.alerts_summary()
        failures=ops.failures_dashboard(request.query_params.get('code',''),request.query_params.get('route',''),request.query_params.get('q','')) if tab=='failures' else {}
        return render(request,'站点管理','admin',tab=tab,queue=queueing.dashboard() if tab=='queue' else {},health=health,logs=logs,keys=content.credentials(cfg_all) if tab=='content' else {},usage=ai_count() if tab=='content' else 0,insights=insights,digests=digests,cn_routed_count=cn_routed_count,cn_cfg=cn_cfg,cn_configured=bool(ops.cn_proxy),global_alerts=global_alerts,failures=failures,api_key_set=bool(os.getenv('API_KEY','').strip()),counts=counts,seo_stats=seo.dashboard() if tab in ('searchTools','seo') else {'checks':[],'score':0,'sections':search_tools.sections,'fields':search_tools.fields,'spiders':[],'pushes':[],'bots':[],'submitted':[],'titles':0,'days':0,'topics':0,'media':0,'r2':False,'site_ok':False},ops=members.dashboard(request.query_params.get('user','')[:24]) if tab=='members' else {'users':[],'query':'','total':0,'days':[],'pages':[]},imported=request.query_params.get("imported")=="1",center=center.dashboard() if tab in ('overview','analytics','tasks','transfer','audit') else {'series':[],'peak':1,'alerts':[],'terms':[],'boards':[],'channels':center.alert_channels(),'audit':[]},runtime=ops.dashboard() if tab in ('runtime','quality','storage') else {'hits':ops.hits,'misses':ops.misses,'hit_rate':0.0,'cache_pages':len(public_cache),'cache_mem':len(_mem_cache),'cutoff':int(time.time())-7*86400,'old':0,'reusable':0,'files':0,'mb':0,'paused':[],'reasons':[],'rates':[],'dedup_saved':int(cfg_all.get('dedup_saved',0))},cfg={'proxy':ops.original,**{k:v for k,v in cfg_all.items() if k not in ('ai_api_key','cn_pass','cn_proxy')}},catalog=sources(True) if tab=='sources' else [],csrf=csrf)
    async with request.form() as f:
        if not hmac.compare_digest(str(f.get('csrf','')),csrf):
            raise HTTPException(403)
        try:
            response=await admin_action(f)
        except HTTPException as exc:
            center.log(f.get('action'),exc.status_code)
            raise
        except Exception:
            center.log(f.get('action'),500)
            raise
        center.log(f.get('action'),response.status_code)
        return response

def friend_settings(raw):
    friends=[]
    categories={}
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts=[x.strip() for x in line.split('|',2)]
        if len(parts)==3 and not parts[1].startswith('https://'):
            group,name,link=parts
            if not 1<=len(group)<=24:
                raise ValueError
            categories[link]=group
        else:
            name,link=map(str.strip,line.split('|',1))
        if not name or not safe(link) or not link.startswith('https://') or len(line)>500:
            raise ValueError
        friends.append((name,link))
    if len(friends)>50:
        raise ValueError
    return dict(friends=raw,link_categories=json.dumps(categories,ensure_ascii=False),
                links=json.dumps(friends,ensure_ascii=False))


async def admin_action(f):
    global blocked
    try:
        if f.get('action')=='admin_path':
            path='/'+f.get('path','').strip().removeprefix('/')
            reserved=set(nav)|{'news','newsflash','ai-timeline','search','saved','developers'}
            reserved.update(route.path.split('/')[1] for route in app.routes)
            if (not re.fullmatch(r'/[A-Za-z0-9][A-Za-z0-9_-]{3,47}',path)
                    or (path!='/admin' and path[1:].lower() in reserved)):
                raise HTTPException(400,'路径无效或与现有栏目冲突，请使用 4–48 位字母、数字、短横线或下划线，以字母或数字开头')
            with db:
                db.execute("insert or replace into settings values('admin_path',?)",(path,))
            templates.globals['admin_path']=path
            return RedirectResponse(path+'?tab=runtime',303)
        if f.get('action')=='queue':
            return queueing.control(f)
        if f.get('action')=='metadata':
            return search_tools.save(f)
        if f.get('action')=='dead':
            return await search_tools.dead()
        if f.get('action') in ('tasks','export','import'):
            return await center.handle(f)
        if f.get('action') in ('runtime','purge','history','images'):
            return await ops.handle(f)
        if f.get('action')=='probe':
            return await ops.probe(f.get('target',''),f.get('back','runtime'))
        if f.get('action') in ('gen_digest','gen_digest_ai'):
            await digest.generate(use_ai=(f.get('action')=='gen_digest_ai' or bool(f.get('use_ai'))))
            return RedirectResponse('/admin?tab=content',303)
        if f.get('action')=='push_digest':
            await digest.push_digest()
            return RedirectResponse('/admin?tab=content',303)
        if f.get('action')=='preset':
            if f.get('confirm')!='yes' or f.get('mode') not in ('featured','all'):
                raise ValueError
            with db:
                if f.get('mode')=='featured':
                    db.execute('update sources set enabled=case when pos<100 then 1 else 0 end')
                else:
                    db.execute('update sources set enabled=1')
            clear_caches()
            return RedirectResponse('/admin?tab=sources',303)
        if f.get('action')=='ai_now':
            await ai_once(manual=True)
            clear_caches()
            return RedirectResponse('/admin?tab=content',303)
        if f.get('action')=='del_insight':
            uid=f.get('uid','')
            if not re.fullmatch('[a-f0-9]{20}',uid):
                raise ValueError
            with db:
                db.execute('delete from insights where uid=?',(uid,))
            clear_caches()
            return RedirectResponse('/admin?tab=content',303)
        if f.get('action')=='seo':
            seo.save(f)
            clear_caches()
            return RedirectResponse('/admin?tab=seo',303)
        if f.get('action')=='member':
            members.toggle(int(f['mid']),f['enabled'])
            return RedirectResponse('/admin?tab=members',303)
        if f.get('action')=='friends':
            try:
                values=friend_settings(f['friends'])
            except ValueError:
                raise HTTPException(400,'请检查友链名称、分类和 HTTPS 地址，每行不超过 500 字，最多 50 条')
            with db:
                db.executemany('insert or replace into settings values(?,?)',values.items())
            clear_caches()
            return RedirectResponse('/admin?tab=friends',303)
        if f.get('action')=='content':
            limit=int(f['quota'])
            if not 0<=limit<=100 or len(f['blocked'])>4000 or len(terms(f['blocked']))>100:
                raise ValueError
            old=blocked
            values=dict(quota=str(limit),blocked=f['blocked'])
            if 'friends' in f:
                values.update(friend_settings(f['friends']))
            if 'ai_base_url' in f:
                ai_url=content.normalize_ai_url(f.get('ai_base_url',''))
                if ai_url and (not safe(ai_url) or not ai_url.startswith('https://') or len(ai_url)>500):
                    raise ValueError
                values['ai_base_url']=ai_url
            if 'ai_model' in f:
                ai_model=f.get('ai_model','').strip()
                if len(ai_model)>120:
                    raise ValueError
                values['ai_model']=ai_model
            if f.get('clear_ai_key')=='1':
                values['ai_api_key']=''
            elif 'ai_api_key' in f and f.get('ai_api_key','').strip():
                ai_key=f.get('ai_api_key','').strip()
                if len(ai_key)>300:
                    raise ValueError
                values['ai_api_key']=ai_key
            try:
                with db:
                    db.executemany('insert or replace into settings values(?,?)',values.items())
                    blocked=terms(values['blocked'])
                    if old!=blocked:
                        for src in sources(True):
                            b=snapshot(src)
                            index_titles(src['id'],b['ts'],b['entries'])
            except Exception:
                blocked=old
                raise
        elif f.get('action')=='push':
            links=rows('''select h.id,h.uid from headlines h join sources s using(id)
                    where enabled=1 order by h.ts desc,h.rank,h.id limit 19''')
            paths=['/']+['/item/'+x['id']+'/'+x['uid']+'.html' for x in links]
            try:
                msg=await content.push(f['engine'],base,paths)
            except (httpx.HTTPError,ValueError,KeyError,TypeError):
                msg='提交失败，请检查站点域名、凭据和网络'
            search_tools.log_push(f['engine'] if f['engine'] in ('baidu','bing') else '未知','手动',paths,msg)
            status('push_status',msg)
        elif f.get('action')=='batch':
            ids=json.loads(f['ids'])
            if not isinstance(ids,list) or not 1<=len(ids)<=5000 or f['enabled'] not in ('0','1'):
                raise ValueError
            with db:
                for key in ids:
                    if not isinstance(key,str) or db.execute('update sources set enabled=? where id=?',(int(f['enabled']),key)).rowcount!=1:
                        raise ValueError
        elif f.get('action')=='appearance':
            fields={'brand':32,'logo':500,'icp':80,'seo':100,'keywords':250,'description':300,
                    'top_ad':100,'top_link':500,'middle_ad':100,'middle_link':500}
            values={k:f.get(k,'').strip() for k in fields}
            if any(len(v)>fields[k] for k,v in values.items()):
                raise ValueError
            for k in ('logo','top_link','middle_link'):
                if values[k] and (not safe(values[k]) or not values[k].startswith('https://')):
                    raise ValueError
            for i,k in enumerate(modules):
                pos=int(f.get('sort_'+k,i*10))
                if not 0<=pos<=999:
                    raise ValueError
                values['sort_'+k]=str(pos)
            values['icons']='on' if 'icons' in f else 'off'
            with db:
                db.executemany('insert or replace into settings values(?,?)',values.items())
        elif f.get('action')=='settings':
            if 'cn_host' in f or 'cn_scheme' in f or 'cn_port' in f:
                if not 300<=int(f['interval'])<=86400 or (f.get('link') and not safe(f['link'])):
                    raise ValueError
                cn_vals=ops.build_cn_proxy(f,settings())
                values={
                    'interval':f['interval'],
                    'ad':f.get('ad',''),
                    'link':f.get('link',''),
                    'proxy':'{}',
                    'cn_domains':'',
                    'intl_proxy':'',
                    'intl_domains':'',
                    **cn_vals,
                }
                with db:
                    db.executemany('insert or replace into settings values(?,?)',values.items())
                ops.configure(settings())
            else:
                proxy=json.loads(f['proxy'])
                if not isinstance(proxy,dict) or any(not k or not isinstance(v,str) or any(c.isspace() for c in v) or urlsplit(v).scheme not in ('http','https','socks5') or not urlsplit(v).hostname or urlsplit(v).port==0 for k,v in proxy.items()):
                    raise ValueError
                if not 300<=int(f['interval'])<=86400 or (f['link'] and not safe(f['link'])):
                    raise ValueError
                values={k:f[k] for k in ['proxy','interval','ad','link']}
                values['cn_fallback']='1' if 'cn_fallback' in f else '0'
                for k in ('cn_proxy','intl_proxy','cn_domains','intl_domains'):
                    if k in f:
                        values[k]=f[k].strip()
                try:
                    merged=ops.proxies({**settings(),**values})
                except ValueError:
                    raise HTTPException(400,'请核对代理地址和分组域名，域名不能重复')
                with db:
                    db.executemany('insert or replace into settings values(?,?)',values.items())
                ops.configure(settings())
                config.ROUTE_PROXY=merged
        elif f.get('action')=='retry_batch':
            queueing.submit(json.loads(f.get('ids','[]')),f.get('force_cn')=='1')
            return RedirectResponse('/admin?tab=failures',303)
        elif f.get('action')=='unpause_all':
            with db:
                n_p=db.execute('delete from pauses').rowcount
                n_r=db.execute('delete from retries').rowcount
            status('retry_status',f'已解除 {n_p} 个自动暂停与 {n_r} 个待重试记录，下次调度将重新采集')
            return RedirectResponse('/admin?tab=failures',303)
        elif f.get('action')=='disable_one':
            key=f.get('id','')
            with db:
                if db.execute('update sources set enabled=0 where id=?',(key,)).rowcount!=1:
                    raise ValueError
                db.execute('delete from pauses where id=?',(key,))
                db.execute('delete from retries where id=?',(key,))
            clear_caches()
            status('retry_status',f'已停用渠道 {key}')
            return RedirectResponse('/admin?tab=failures',303)
        else:
            key=f.get('id','')
            if f.get('action')=='refresh':
                force_cn=(f.get('force_cn')=='1')
                if force_cn and not ops.cn_proxy:
                    raise HTTPException(400,'未配置国内代理，请先在「采集与代理」中填写')
                if queueing.occupied(key):
                    raise HTTPException(409,'请在采集队列管理已有任务')
                if key in locks or len(locks)>=ops.concurrency:
                    queueing.submit([key],force_cn)
                    return RedirectResponse('/admin?tab=queue',303)
                src=find(key)
                res=await (collect(src,force_cn=True) if force_cn else collect(src))
                if f.get('back')=='failures':
                    if isinstance(res,dict):
                        if res.get('ok'):
                            status('retry_status',f"{src['name']} 重试成功（{res.get('total',0)} 条 · {res.get('duration',0)} ms · {res.get('detail','') or '已恢复'}）")
                        else:
                            status('retry_status',f"{src['name']} 重试失败 · {res.get('detail') or res.get('error')}")
                    else:
                        status('retry_status',f"已完成 {src['name']} 重试")
                    clear_caches()
                    return RedirectResponse('/admin?tab=failures',303)
            else:
                src_name=f['name'].strip()
                src_cat=f['cat'].strip()
                if not src_name or len(src_name)>100 or f['section'] not in ['boards','flash','social','gold'] or not src_cat or len(src_cat)>100:
                    raise ValueError
                vals=(src_name,f['section'],src_cat,int(f['pos']),int('enabled' in f))
                seconds=int(f.get('seconds') or 0)
                if seconds and not 300<=seconds<=86400:
                    raise ValueError
                with db:
                    if not key:
                        if f.get('source_type')=='json':
                            spec=f"json|{f['url'].strip()}|{f.get('json_path','').strip()}|{f.get('json_title','').strip()}|{f.get('json_url','').strip()}"
                            parse_json_spec(spec)
                            key='json-'+secrets.token_hex(6)
                            db.execute('insert into sources(id,name,section,cat,pos,enabled,url) values(?,?,?,?,?,?,?)',(key,*vals,spec))
                        else:
                            if not safe(f['url']) or not f['url'].startswith('https://') or urlsplit(f['url']).port not in (None,443):
                                raise ValueError
                            key='rss-'+secrets.token_hex(6)
                            db.execute('insert into sources(id,name,section,cat,pos,enabled,url) values(?,?,?,?,?,?,?)',(key,*vals,f['url']))
                    elif db.execute('update sources set name=?,section=?,cat=?,pos=?,enabled=? where id=?',(*vals,key)).rowcount!=1:
                        raise ValueError
                    if 'seconds' in f:
                        db.execute('insert or replace into preferences values(?,?,?)',(key,seconds,int('pinned' in f)))
    except (ValueError,KeyError,TypeError,OverflowError):
        raise HTTPException(400,'请检查表单、R2 和推送凭据，链接须符合地址要求，独立间隔为 0 或 300 至 86400 秒，敏感词最多 100 个')
    clear_caches()
    act=f.get('action','')
    if act in ('content','push'):
        return RedirectResponse('/admin?tab=content',303)
    if act=='appearance':
        return RedirectResponse('/admin?tab=design',303)
    if act=='settings':
        return RedirectResponse('/admin?tab=collector',303)
    return RedirectResponse('/admin?tab=sources&edit='+quote(f.get('id','')),303)

_EVENT_NOISE_RE=re.compile(r'最新消息|官方回应|最新回应|刚刚|突发|热搜|曝光|视频|来了|重磅|热议')

def _build_events(targets,ai,cross):
    buckets={}
    for s,b in zip(targets,snapshots(targets)):
        for rank,x in enumerate(b['entries'][:10],1):
            normalized=unicodedata.normalize('NFKC',x['title'][:200]).casefold()
            cleaned=_EVENT_NOISE_RE.sub('',normalized)
            title=re.sub(r'\W','',cleaned) or re.sub(r'\W','',normalized)
            if not title or (ai and not re.search('人工智能|模型|openai|gpt|claude|gemini|deepseek|大语言|ai智能|anthropic|千问',title)):
                continue
            grams={title[i:i+2] for i in range(len(title)-1)} or {title}
            numbers=re.findall(r'\d+(?:[.]\d+)?',normalized)
            match=None
            best=.55
            for candidate in index_candidates(grams,buckets):
                if numbers and candidate['numbers'] and candidate['numbers']!=numbers:
                    continue
                inter=len(grams&candidate['grams'])
                score=inter/len(grams|candidate['grams'])
                min_len=min(len(grams),len(candidate['grams']))
                subset=inter/min_len if min_len>=3 else 0
                if subset>=0.75:
                    score=max(score,0.56+subset*0.2)
                if score>best:
                    best,match=score,candidate
            if match is None:
                match=dict(x,timeline=[],grams=grams,numbers=numbers,platforms={},score=0,refs={},ts=b['ts'])
                for g in grams:
                    buckets.setdefault(g,[]).append(match)
            if s['id'] not in match['refs']:
                match['timeline'].append((b['ts'],s['name'],rank,s['id'],x['uid']))
                match['refs'][s['id']]=(s['name'],x['uid'])
                platform=s['id'].split('~')[0]
                if not match['numbers'] and numbers:
                    match['numbers']=numbers
                prior=match['platforms'].get(platform,0)
                match['platforms'][platform]=max(prior,11-rank)
                match['score']+=match['platforms'][platform]-prior
    unique={id(v):v for group in buckets.values() for v in group}
    if cross:
        unique={k:x for k,x in unique.items() if len(x['platforms'])>=2}
    return sorted(unique.values(),key=lambda a:(a['score'],a['ts']),reverse=True)[:30]

def events(catalog,ai,cross=False):
    targets=[s for s in catalog if s['section'] in ('boards','flash','social') and (s['pos']<200 or s.get('pinned'))]
    if snapshot is not _snapshot:
        return _build_events(targets,ai,cross)
    extra=(len(catalog),tuple(s['id'] for s in targets[:10]))
    return cached(('events',bool(ai),bool(cross)),lambda:_build_events(targets,ai,cross),extra=extra)

def index_candidates(grams,buckets):
    seen=set()
    for g in sorted(grams):
        for a in buckets.get(g,()):
            if id(a) not in seen:
                seen.add(id(a))
                yield a

def status(key,message):
    with db:
        db.execute('insert or replace into settings values(?,?)',(key,stamp(time.time())+' · '+message))

def ai_count():
    row=db.execute('select total from ai_usage where day=?',(stamp(time.time(),'%Y-%m-%d'),)).fetchone()
    return row[0] if row else 0

async def ai_once(manual=False):
    cfg=settings()
    if not all(content.ai_config(cfg)):
        status('ai_status','等待配置 AI 服务')
        return
    if ai_count()>=int(cfg.get('quota',0)):
        if manual:
            status('ai_status','请先将 AI 每日请求上限设为大于 0，或今日已达上限')
        return
    try:
        for topic in events(sources(),False):
            uid=topic['uid']
            if db.execute('select 1 from insights where uid=?',(uid,)).fetchone():
                continue
            with db:
                db.execute('insert into ai_usage values(?,1) on conflict(day) do update set total=total+1',
                           (stamp(time.time(),'%Y-%m-%d'),))
            async with asyncio.timeout(50):
                body=await content.analyze(topic,cfg)
            if visible(topic) and visible({'text':body}):
                with db:
                    db.execute('insert or replace into insights values(?,?,?)',(uid,int(time.time()),body))
                clear_caches()
                status('ai_status','已生成热点分析')
            else:
                status('ai_status','内容已过滤')
            return
        if manual:
            status('ai_status','当前热点均已分析或暂无可分析热点')
    except Exception as exc:
        if manual:
            status('ai_status','调用失败 · '+short_error(exc))
        else:
            raise

async def ai_loop():
    while True:
        try:
            await ai_once()
        except Exception as exc:
            status('ai_status','调用失败 · '+type(exc).__name__)
        await asyncio.sleep(300)

seo.install(sys.modules[__name__])
members.install(sys.modules[__name__])
ops.install(sys.modules[__name__])
queueing.install(sys.modules[__name__])
center.install(sys.modules[__name__])
search_tools.install(sys.modules[__name__])
digest.install(sys.modules[__name__])

@app.get('/discover/suggest')
async def suggest(q:str='',scope:str='',boards:bool=False):
    q_words=split_terms(q)
    if not q_words:
        return []
    if scope not in ('boards','flash','social','gold'):
        scope=''
    src_cond=' and '.join("instr(lower(name||' '||id),?)>0" for _ in q_words)
    matches=rows(f"""select id,name from sources where enabled=1 and (?='' or section=?)
        and {src_cond} order by pos,id limit ?""",
        scope,scope,*q_words,20 if boards else 4)
    if boards:
        return matches
    title_cond=' and '.join('instr(folded,?)>0' for _ in q_words)
    titles=rows(f"""select title from headlines join sources using(id)
        where enabled=1 and (?='' or section=?) and {title_cond} and length(title)<=80
        group by title order by min(rank),max(ts) desc limit 6""",scope,scope,*q_words)
    return list(dict.fromkeys([s['name'] for s in matches]+[x['title'] for x in titles]))


@app.get('/discover/cards')
async def chosen(request:Request):
    keys=list(dict.fromkeys(request.query_params.getlist('id')))
    if len(keys)>16 or any(len(key)>256 for key in keys):
        raise HTTPException(400)
    cards=[]
    for key in keys:
        source=db.execute('select name from sources where id=? and enabled=1',(key,)).fetchone()
        if source:
            entries=rows('select uid,title from headlines where id=? order by rank limit 3',key)
            cards.append(dict(id=key,name=source[0],entries=entries))
    return cards


def _build_rising(catalog):
    result=[]
    cutoff=int(time.time())-86400
    recent=[s for s in catalog if s['section']=='boards' and s['attempt']>=cutoff and not s['error']]
    for s in sorted(recent,key=lambda s:-s['pinned'])[:60]:
        pair=rows('select ts,items from history where id=? and ts>=? order by ts desc limit 2',s['id'],cutoff)
        if len(pair)<2:
            continue
        latest,previous=pair
        elapsed=latest['ts']-previous['ts']
        if elapsed<=0:
            continue
        ranks={x['uid']:i for i,x in enumerate(allowed(unpack(previous['items'])),1)}
        for rank,x in enumerate(allowed(unpack(latest['items'])),1):
            gain=ranks.get(x['uid'],rank)-rank
            if gain>0:
                result.append(dict(id=s['id'],name=s['name'],uid=x['uid'],title=x['title'],
                                   gain=gain,rank=rank,elapsed=elapsed,speed=gain*3600/max(elapsed,60)))
    return sorted(result,key=lambda r:(r['speed'],r['gain']),reverse=True)[:30]

def rising(catalog):
    if snapshot is not _snapshot:
        return _build_rising(catalog)
    return cached('rising',lambda:_build_rising(catalog),extra=len(catalog))


_AI_MODEL_RE=re.compile('模型|GPT|Claude|Gemini|DeepSeek|千问',re.I)
_AI_ACT_RE=re.compile('发布|上线|推出|开源')

def _build_recent_releases(limit=100):
    releases=[]
    seen_uids=set()
    for r in read_db().execute("select history.* from history join sources using(id) where enabled=1 and pos<200 order by ts desc limit 120"):
        for x in allowed(unpack(r['items'])):
            if _AI_MODEL_RE.search(x['title']) and _AI_ACT_RE.search(x['title']) and x['uid'] not in seen_uids:
                seen_uids.add(x['uid'])
                releases.append(dict(x,key=r['id'],ts=r['ts']))
        if len(releases)>=limit:
            break
    return releases

def recent_releases(limit=100):
    return cached(('releases',limit),lambda:_build_recent_releases(limit))


@app.get('/{verification}.txt')
async def verification_file(verification:str):
    if not content.index_key() or verification!=content.index_key():
        raise HTTPException(404)
    return Response(verification,media_type='text/plain')

@app.post('/local-view')
async def local_view(request:Request):
    # Native browser cache hits do not run the normal GET visit handlers.
    path=unquote(request.headers.get('x-whatshot-path',''))
    page=path.split('/')[1] if path.startswith('/') else ''
    if (request.headers.get('sec-fetch-site','same-origin')!='same-origin' or
        len(path)>512 or page not in {'events','news','boards','newsflash','flash','social','gold',
        'ai-timeline','archive','digest','topics','topic','trend','feature','focus','developers',
        'board','item','search','saved'}):
        raise HTTPException(400)
    if page in ('board','item'):
        entry=public_cache.get(path)
        if not entry:
            return Response(status_code=204)
        key=path.split('/')[2]
        s=find(key)
        members.remember(request,s,entry[6].get('item'))
        if page=='board':
            request.scope['path_params']={'key':key}
            with db:
                center.track(db,request,page)
    with db:
        db.execute('insert into views values(?,?,1) on conflict(day,page) do update set n=n+1',
                   (datetime.now().date().isoformat(),page))
    return Response(status_code=204)

@app.get('/home-parts/{key}')
async def home_part(key:str):
    if key not in modules or not ops.ttl:
        raise HTTPException(404)
    entry=public_cache.get('/')
    if not entry or entry[5]!=blocked or entry[0]+300<=time.monotonic():
        await page(Request(dict(type='http',method='GET',path='/',headers=[],query_string=b'')))
        entry=public_cache.get('/')
    parts=entry[6]['parts'] if entry else {}
    if key not in parts:
        raise HTTPException(404)
    return JSONResponse({'html':parts[key]},headers={'Cache-Control':f'public, max-age={min(ops.ttl,30)}'})

@app.get('/')
@app.get('/{section}')
async def page(request:Request,section:str='',q:str='',cat:str='',page:int=1,ai:int=0,days:int=7,scope:str='',result:int=1,view:str=''):
    section={'news':'boards','newsflash':'flash'}.get(section,section)
    if section not in nav and section not in ('search','saved','ai-timeline','developers'):
        raise HTTPException(404)
    if section!='events' or view not in ('cross','rising'):
        view=''
    if section!='search':
        q=''
    if section!='search' or scope not in ('boards','flash','social','gold'):
        scope=''
    if section not in ('boards','flash','social','gold'):
        cat=''
    if section!='gold':
        days=7
    if section!='events':
        ai=0
    if section not in ('boards','flash','social','gold','search'):
        page=1
    built_cards=[]
    def _build_page():
        nonlocal built_cards
        catalog=getattr(request.state,'catalog',None) or sources()
        stats=[] if section else [(len({s['id'].split('~')[0] for s in catalog}),'个来源'),(len(catalog),'个榜单'),(len({s['id'].split('~')[0] for s in catalog if s['section']=='flash'}),'个快讯来源'),(sum(bool(s['attempt'] and not s['error']) for s in catalog),'个榜单采集成功')]
        group=[s for s in catalog if s['section']==section]
        cats=list(dict.fromkeys(s['cat'] for s in group))
        if cat:
            group=[s for s in group if s['cat']==cat]
        hits=[]
        q_clean=q.strip()[:80]
        res_page=max(1,min(result,10000))
        if section=='search':
            q_words=split_terms(q_clean)
            group=[s for s in catalog if (not scope or s['section']==scope)
                   and all(w in normalize(s['name']+' '+s['id']+' '+s['cat']) for w in q_words)]
            if q_words:
                title_cond=' and '.join('instr(h.folded,?)>0' for _ in q_words)
                hits=rows(f'''select h.id,h.uid,h.title,h.rank,h.ts,s.name
                    from headlines h join sources s using(id)
                    where s.enabled=1 and (?='' or s.section=?) and {title_cond}
                    order by h.ts desc,h.rank,h.id limit 21 offset ?''',
                    scope,scope,*q_words,(res_page-1)*20)
        p_num=max(1,page)
        if section in ('boards','flash','social','gold','search') and group and p_num>(len(group)+7)//8:
            raise HTTPException(404)
        cards=snapshots(group[(p_num-1)*8:p_num*8])
        if not section:
            cards=[]
            candidates=[s for s in sorted(catalog,key=lambda x:-x['pinned']) if s['section']=='boards' and s['attempt'] and not s['error']]
            for idx in range(0,len(candidates),32):
                for current in snapshots(candidates[idx:idx+32]):
                    if current['entries']:
                        cards.append(current)
                        if len(cards)==16:
                            break
                if len(cards)==16:
                    break
        built_cards=cards
        climbs=rising(catalog) if view=='rising' else []
        hot=events(catalog,ai,view=='cross') if section in ('events','') and view!='rising' else []
        releases=recent_releases(100) if section in ('ai-timeline','') else []
        prices,trend,brand_trends=digest.gold_snapshot(catalog,days,with_history=(section=='gold')) if section in ('gold','') else ([],[],[])
        briefs=[]
        if not section:
            flash_candidates=[s for s in catalog if s['section']=='flash' and s['attempt'] and not s['error']][:4]
            briefs=snapshots(flash_candidates)
        return render(request,nav.get(section,{'developers':'开发者中心','search':'搜索榜单','saved':'我的收藏','ai-timeline':'AI 模型发布'}.get(section)),section,hits=hits,scope=scope,result=res_page,cards=cards,briefs=briefs,prices=prices,trend=trend,brand_trends=brand_trends,stats=stats,group=group,cats=cats,cat=cat,q=q_clean,page=p_num,ai=ai,days=days,hot=hot,view=view,climbs=climbs,cloud=content.cloud(hot),releases=releases,cfg=settings())
    if section=='search' and q:
        res=await read_page(_build_page)
        res.headers['Cache-Control']='no-store'
        return res
    key=page_key(section,cat=cat,page=page,ai=ai,days=days,scope=scope,view=view)
    request.state.canonical=key
    return await cached_html(request,key,_build_page,has_cards_fn=lambda:bool(built_cards))
