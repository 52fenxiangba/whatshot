"""SEO pages and opt-in delivery jobs."""
import asyncio
import hashlib
import hmac
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from web import content

schema="""
create table if not exists crawlers(day text,bot text,n integer,primary key(day,bot));
create table if not exists delivered(engine text,uid text,ts integer,primary key(engine,uid));
create table if not exists media_cache(hash text primary key,ts integer,remote text);
"""
bots=('Baiduspider','bingbot','Googlebot','Sogou web spider','360Spider','YisouSpider','Bytespider','YandexBot')
image_slots=asyncio.Semaphore(3)
formats={'png':b'\x89PNG\r\n\x1a\n','jpeg':b'\xff\xd8\xff','gif':b'GIF8'}

def identify(data):
    for fmt,magic in formats.items():
        if data.startswith(magic):
            return fmt
    if data.startswith(b'RIFF') and data[8:12]==b'WEBP':
        return 'webp'
    raise ValueError('仅支持位图')

def r2_ready():
    return bool(re.fullmatch('[a-fA-F0-9]{32}',os.getenv('R2_ACCOUNT_ID','')) and
                re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]',os.getenv('R2_BUCKET','')) and
                re.fullmatch(r'https://[a-zA-Z0-9.-]+',os.getenv('R2_PUBLIC_URL','').rstrip('/')) and
                os.getenv('R2_ACCESS_KEY_ID') and os.getenv('R2_SECRET_ACCESS_KEY'))

async def upload(filename,data,fmt):
    host=os.environ['R2_ACCOUNT_ID']+'.r2.cloudflarestorage.com'
    path='/'+os.environ['R2_BUCKET']+'/whatshot/'+filename
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    scope=stamp[:8]+'/auto/s3/aws4_request'
    payload=hashlib.sha256(data).hexdigest()
    headers={'content-type':'image/'+fmt,'host':host,'x-amz-content-sha256':payload,'x-amz-date':stamp}
    signed=';'.join(headers)
    canonical='PUT\n'+path+'\n\n'+''.join(k+':'+v+'\n' for k,v in headers.items())+'\n'+signed+'\n'+payload
    message='AWS4-HMAC-SHA256\n'+stamp+'\n'+scope+'\n'+hashlib.sha256(canonical.encode()).hexdigest()
    key=('AWS4'+os.environ['R2_SECRET_ACCESS_KEY']).encode()
    for segment in scope.split('/'):
        key=hmac.digest(key,segment.encode(),'sha256')
    signature=hmac.new(key,message.encode(),'sha256').hexdigest()
    headers['Authorization']=f"AWS4-HMAC-SHA256 Credential={os.environ['R2_ACCESS_KEY_ID']}/{scope}, SignedHeaders={signed}, Signature={signature}"
    async with httpx.AsyncClient(timeout=10,trust_env=False) as client:
        res=await client.put('https://'+host+path,headers=headers,content=data)
        res.raise_for_status()
    return os.environ['R2_PUBLIC_URL'].rstrip('/')+'/whatshot/'+filename

def cover(item):
    return item.get('cover') or (item.get('images') or [''])[0]

async def image(key:str,uid:str):
    mode=w.settings().get('images','off')
    if w.database==':memory:' or mode=='off' or not re.fullmatch('[a-f0-9]{20}',uid):
        raise HTTPException(404)
    src=w.find(key)
    async with image_slots:
        item=next((x for x in w.snapshot(src)['entries'] if x['uid']==uid),None)
        if not item or not isinstance(cover(item),str) or not cover(item):
            raise HTTPException(404)
        url=cover(item)
        name=hashlib.sha256(url.encode()).hexdigest()
        folder=Path(w.database).parent/'images'
        folder.mkdir(exist_ok=True)
        file=folder/name
        now=int(time.time())
        cached=w.db.execute('select ts,remote from media_cache where hash=?',(name,)).fetchone()
        remote=cached[1] if cached and cached[0]>now-604800 else ''
        if remote and mode=='r2' and r2_ready() and remote.startswith(os.environ['R2_PUBLIC_URL'].rstrip('/')+'/'):
            return RedirectResponse(remote)
        try:
            if file.exists() and file.stat().st_mtime>now-604800:
                data=file.read_bytes()
            else:
                async with asyncio.timeout(10):
                    data=await w.public_bytes(url)
                identify(data)
                tmp=file.with_suffix('.tmp')
                tmp.write_bytes(data)
                tmp.replace(file)
            fmt=identify(data)
        except (ValueError,httpx.HTTPError,OSError,TimeoutError):
            raise HTTPException(404)
        remote=''
        if mode=='r2' and r2_ready() and (not cached or cached[0]<now-600 or cached[1]):
            try:
                remote=await upload(name+'.'+fmt,data,fmt)
            except httpx.HTTPError:
                w.status('image_status','R2 上传失败，已使用本地缓存')
        if not cached or remote or cached[0]<now-600:
            with w.db:
                w.db.execute('insert or replace into media_cache values(?,?,?)',(name,now,remote))
        if remote:
            return RedirectResponse(remote)
        return FileResponse(file,media_type='image/'+fmt,headers={'X-Content-Type-Options':'nosniff','Cache-Control':'public,max-age=3600'})

def track(request):
    agent=request.headers.get('user-agent','').lower()
    bot=next((b for b in bots if b.lower() in agent),None)
    if bot:
        w.db.execute('insert into crawlers values(?,?,1) on conflict(day,bot) do update set n=n+1',
                     (datetime.now().date().isoformat(),bot))

def _build_terms():
    titles=w.rows('''select title from headlines join sources using(id)
       where enabled=1 and rank<=3 and section='boards' order by pos,id,rank limit 300''')
    common={'有哪些','如何评价','领导人','回应','哪些','vs','有哪','结束','今天','近日','这个','他们','宣布','表示','正式','发布'}
    cloud=content.cloud(list({r['title']:r for r in titles}.values()))
    return {word:n for word,n in cloud.items() if word not in common and len(word)<=32}

def terms():
    return w.cached('seo_terms',_build_terms)

def _build_days():
    # Probe each day using the timestamp index instead of grouping all retained snapshots.
    today=datetime.now().replace(hour=0,minute=0,second=0,microsecond=0)
    result=[]
    for offset in range(31):
        start=today-timedelta(days=offset)
        if w.db.execute("""select 1 from history h indexed by recent join sources s using(id)
                           where h.ts>=? and h.ts<? and s.enabled=1 and s.section='boards' limit 1""",
                        (start.timestamp(),(start+timedelta(days=1)).timestamp())).fetchone():
            result.append(start.date().isoformat())
    return result

def days():
    return w.cached('seo_days',_build_days)

def extra_paths():
    return ['/archive']+['/archive/'+d+'.html' for d in days()]

async def archive(request:Request,day:str='',page:int=1):
    def _build():
        dates=days()
        cards=[]
        pages=1
        if day:
            if day not in dates:
                raise HTTPException(404)
            start=datetime.fromisoformat(day)
            boards=w.rows("""select s.*,(select max(h.ts) from history h where h.id=s.id and h.ts>=? and h.ts<?) latest
                   from sources s where s.enabled=1 and s.section='boards' and latest is not null order by s.pos,s.id""",
                   int(start.timestamp()),int((start+timedelta(days=1)).timestamp()))
            pages=max(1,(len(boards)+7)//8)
            if not 1<=page<=pages:
                raise HTTPException(404)
            cards=[w.snapshot(s,s['latest']) for s in boards[(page-1)*8:page*8]]
        return w.render(request,(day+' ' if day else '')+'每日热榜归档','archive',dates=dates,
                        day=day,cards=cards,page=page,pages=pages,cfg=w.settings())
    ckey=f'/archive/{day}?p={page}' if day else '/archive'
    ttl_ovr=300 if day and day!=datetime.now().date().isoformat() else 0
    return await w.cached_html(request,ckey,_build,ttl_override=ttl_ovr,version=w.data_fingerprint())

async def topic(request:Request,word:str=''):
    def _build():
        cloud=terms()
        if word and word not in cloud:
            raise HTTPException(404)
        matches=w.rows("""select h.*,s.name from headlines h join sources s using(id)
            where enabled=1 and instr(folded,?)>0 order by ts desc,rank limit 80""",w.normalize(word)) if word else []
        return w.render(request,(word+' 相关热点与榜单' if word else '热门话题'),'topics',
                        word=word,topics=cloud,groups=w.search_tools.collections() if not word else {},matches=matches,cfg=w.settings())
    ckey=f'/topic/{word}' if word else '/topics'
    return await w.cached_html(request,ckey,_build,version=w.data_fingerprint())

def _grams(t):
    return {t[i:i+2] for i in range(len(t)-1) if t[i:i+2].isalnum()}

def _build_related_pool():
    rows=w.rows("""select h.id,h.uid,h.title,s.name from headlines h join sources s using(id)
                  where enabled=1 and rank<=10 order by pos,rank limit 2000""")
    return [(r,r['title'].casefold(),_grams(r['title'][:100].casefold())) for r in rows]

def related(item):
    title=item['title'].casefold()
    keys=_grams(title[:100])
    if not keys:
        return []
    found={}
    for r,r_fold,r_grams in w.cached('related_pool',_build_related_pool):
        if r['uid']==item['uid'] or r['title'] in found or r_fold==title:
            continue
        overlap=len(keys & r_grams)
        if overlap>=min(2,len(keys)):
            found[r['title']]=dict(r,score=overlap)
    return sorted(found.values(),key=lambda x:-x['score'])[:6]

def metadata(req,title,section,ctx):
    path={'/news':'/boards','/newsflash':'/flash'}.get(req.url.path,req.url.path)
    if path.startswith('/archive/') and ctx.get('page',1)>1:
        path+='?page='+str(ctx['page'])
    elif path in ('/boards','/news','/flash','/newsflash','/social','/events','/gold') and req.url.query:
        from urllib.parse import urlencode
        query=urlencode([(k,req.query_params[k]) for k in ('cat','page','ai','days','view') if req.query_params.get(k)])
        if query:
            path+='?'+query
    crumbs=[('首页','/')]
    if ctx.get('item'):
        b=ctx['board']
        crumbs.extend([(w.nav[section],'/'+section),(b['name'],'/board/'+quote(b['id'],safe=''))])
    elif ctx.get('board'):
        crumbs.append((w.nav[section],'/'+section))
    elif ctx.get('word') or ctx.get('collection'):
        crumbs.append(('热门话题','/topics'))
    elif ctx.get('day') and section=='archive':
        crumbs.append(('每日热榜归档','/archive'))
    elif section=='digest' and ctx.get('digest'):
        crumbs.append(('每日热点简报','/digest'))
    elif section=='trend':
        crumbs.append(('热门话题','/topics'))
    if section:
        crumbs.append((title,path))
    meta=w.search_tools.meta(title,section,ctx)
    data={'@context':'https://schema.org','@type':'WebPage','name':title,'description':meta['description'],'url':w.base+path}
    if section:
        data['breadcrumb']={'@type':'BreadcrumbList','itemListElement':[
            {'@type':'ListItem','position':i,'name':name,'item':w.base+link}
            for i,(name,link) in enumerate(crumbs,1)]}
    else:
        data.update({'@type':'WebSite','name':ctx['cfg'].get('brand') or '什么火了'})
    og_image=''
    if ctx.get('item'):
        data['datePublished']=datetime.fromtimestamp(ctx['points'][0][0],timezone.utc).isoformat()
        data['dateModified']=datetime.fromtimestamp(ctx['points'][-1][0],timezone.utc).isoformat()
        if ctx.get('picture') and ctx['cfg'].get('images') in ('local','r2'):
            og_image=w.base+'/image/'+quote(ctx['board']['id'],safe='')+'/'+ctx['item']['uid']
            data['image']=og_image
    elif ctx['cfg'].get('logo'):
        og_image=ctx['cfg']['logo']
    if ctx.get('matches'):
        data['mainEntity']={'@type':'ItemList','itemListElement':[
            {'@type':'ListItem','position':i,'name':r['title'],'url':w.base+'/item/'+quote(r['id'],safe='')+'/'+r['uid']+'.html'}
            for i,r in enumerate(ctx['matches'],1)]}
    return dict(path=path,crumbs=crumbs,structured=data,meta=meta,og_image=og_image)

def dashboard():
    stats=dict(site_ok=bool(re.fullmatch(r'https://[a-zA-Z0-9.-]+[.][a-zA-Z]{2,}',w.base)),
                submitted=w.rows('select engine,count(*) n from delivered group by engine'),
                media=w.db.execute('select count(*) from media_cache').fetchone()[0],
                bots=w.rows("""select bot,sum(n) n from crawlers where day>=date('now','localtime','-6 days')
                        group by bot order by n desc"""),
                titles=w.db.execute('select count(*) from headlines join sources using(id) where enabled=1').fetchone()[0],
                topics=len(terms()),days=len(days()),r2=r2_ready())

    stats.update(w.search_tools.dashboard(stats))
    return stats

def save(f):
    mode=f['images']
    interval=int(f['push_hours'])
    if mode not in ('off','local','r2') or (mode=='r2' and not r2_ready()) or interval not in (1,6,12,24):
        raise ValueError
    values=dict(images=mode,push_hours=str(interval))
    for engine in ('bing','baidu'):
        enabled=engine in f
        if enabled and not re.fullmatch(r'https://[a-zA-Z0-9.-]+[.][a-zA-Z]{2,}',w.base):
            raise ValueError
        if enabled and not (content.index_key() if engine=='bing' else os.getenv('BAIDU_TOKEN')):
            raise ValueError
        values['auto_'+engine]='1' if enabled else '0'
    with w.db:
        w.db.executemany('insert or replace into settings values(?,?)',values.items())

async def scheduled():
    now=int(time.time())
    cfg=w.settings()
    for engine in ('baidu','bing'):
        retry=int(cfg.get('retry_'+engine,0))
        delay=(900 if retry==1 else 3600) if retry else int(cfg.get('push_hours',24))*3600
        if cfg.get('auto_'+engine)!='1' or now-int(cfg.get('last_'+engine,0))<delay:
            continue
        if retry:
            import json
            last=w.db.execute("select paths from push_log where engine='baidu' and kind!='手动' order by seq desc limit 1").fetchone()
            ids=[path.split('/')[-1][:-5] for path in json.loads(last[0]) if path.endswith('.html')] if last else []
            entries=w.rows("select h.id,h.uid from headlines h join sources s using(id) where enabled=1 and h.uid in ("+
                ','.join('?' for _ in ids)+")",*ids)
            if not entries:
                with w.db:
                    w.db.execute("delete from settings where k='retry_baidu'")
                continue
        else:
            entries=w.rows("""select h.id,h.uid from headlines h join sources s using(id)
                 where enabled=1 and not exists(select 1 from delivered d where d.engine=? and d.uid=h.uid)
                 order by ts desc,rank limit 20""",engine)
        if not entries:
            continue
        w.status('auto_status_'+engine,'请求中')
        with w.db:
            w.db.execute('insert or replace into settings values(?,?)',('last_'+engine,str(now)))
        paths=[f"/item/{x['id']}/{x['uid']}.html" for x in entries]
        success=False
        try:
            msg=await content.push(engine,w.base,paths)
            success=engine=='bing' or msg.startswith('百度返回成功 '+str(len(entries))+' /')
            if success:
                with w.db:
                    w.db.executemany('insert or replace into delivered values(?,?,?)',[(engine,x['uid'],now) for x in entries])
        except (ValueError,KeyError,TypeError,httpx.HTTPError):
            msg='推送失败，请检查配置与网络'
        w.search_tools.log_push(engine,'重试 '+str(retry) if retry else '自动',paths,msg)
        if engine=='baidu':
            with w.db:
                w.db.execute('insert or replace into settings values(?,?)',
                    ('retry_baidu',str(0 if success or retry>=2 else retry+1)))
        w.status('auto_status_'+engine,msg)

async def jobs():
    while True:
        try:
            await scheduled()
            now=int(time.time())
            with w.db:
                w.db.execute('delete from seen_items where ts<?',(now-7776000,))
                w.db.execute('delete from delivered where ts<?',(now-2592000,))
                w.db.execute("delete from crawlers where day<date('now','-90 days')")
                for row in w.rows('select hash from media_cache where ts<? limit 100',now-604800):
                    if w.database!=':memory:' and re.fullmatch('[0-9a-f]{64}',row['hash']):
                        (Path(w.database).parent/'images'/row['hash']).unlink(missing_ok=True)
                    w.db.execute('delete from media_cache where hash=?',(row['hash'],))
        except Exception as exc:
            w.status('seo_error',type(exc).__name__)
        await asyncio.sleep(300)

def _scan_keyword_trend(connection,needle,cutoff):
    days_map={}
    matches=[]
    seen_uid=set()
    sql="""select h.id,h.ts,h.items,s.name from history h indexed by recent join sources s using(id)
           where h.ts>=? and s.enabled=1 and s.section!='gold' order by h.ts desc limit 1200"""
    for r in connection.execute(sql,(cutoff,)):
        raw=w.zlib.decompress(r[2]) if isinstance(r[2],bytes) else r[2].encode()
        if needle.encode() not in raw.lower():
            pass
        entries=w.allowed(w.json.loads(raw))
        day_str=w.stamp(r[1],'%Y-%m-%d')
        plat=r[0].split('~')[0]
        for rank,x in enumerate(entries,1):
            if needle in w.normalize(x['title']):
                info=days_map.setdefault(day_str,[set(),rank])
                info[0].add(plat)
                info[1]=min(info[1],rank)
                if x['uid'] not in seen_uid and len(matches)<40:
                    seen_uid.add(x['uid'])
                    matches.append(dict(id=r[0],uid=x['uid'],title=x['title'],name=r[3],rank=rank,ts=r[1]))
    points=[(d,len(v[0]),v[1]) for d,v in sorted(days_map.items())]
    return points,matches

async def keyword_trend(request:Request,word:str=''):
    word=word.strip()
    if not 1<=len(word)<=32:
        raise HTTPException(404)
    needle=w.normalize(word)
    async def _build():
        cutoff=int(time.time())-30*86400
        if w.database==':memory:':
            points,matches=_scan_keyword_trend(w.db,needle,cutoff)
        else:
            import sqlite3
            def _disk():
                conn=sqlite3.connect(Path(w.database).resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
                try:
                    return _scan_keyword_trend(conn,needle,cutoff)
                finally:
                    conn.close()
            async with w.trend_slots:
                points,matches=await asyncio.to_thread(_disk)
        return w.render(request,f'{word} · 30 天全站热度趋势','trend',word=word,points=points,matches=matches,cfg=w.settings())
    return await w.cached_html(request,f'/trend/{needle}',_build,ttl_override=300,version=w.data_fingerprint())

def install(module):
    global w
    w=module
    w.db.executescript(schema)
    for path,fn in [('/archive',archive),('/archive/{day}.html',archive),('/topics',topic),
                    ('/topic/{word}.html',topic),('/trend/{word}.html',keyword_trend),('/image/{key}/{uid}',image)]:
        w.app.add_api_route(path,fn)
