"""Public collections and admin search diagnostics."""
import asyncio
import json
import re
import time
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

sections={'events':'热点','boards':'热榜','flash':'快讯','social':'社媒','gold':'金价',
          'archive':'归档','topics':'话题','ai-timeline':'AI 时间线','developers':'开发者','detail':'详情模板'}
fields={'title':150,'keywords':250,'description':300}
variables={'title','source','brand','rank','date','summary'}
shards=(1000,5000,10000)


def install(module):
    global w
    w=module
    w.db.executescript("""
    create table if not exists crawler_log(seq integer primary key,ts integer,bot text,path text,code integer);
    create table if not exists push_log(seq integer primary key,ts integer,engine text,kind text,paths text,msg text);
    create table if not exists seen_items(id text,uid text,ts integer,checked integer default 0,primary key(id,uid));
    create index if not exists seen_time on seen_items(ts);
    """)
    w.app.add_api_route('/feature/{slug}.html',feature)
    w.app.add_api_route('/focus/{word}.html',focus)
    w.app.add_api_route('/sitemap/topics.xml',topics_map)


def save(f):
    size=int(f['shard'])
    if size not in shards:
        raise ValueError
    values={'shard':str(size)}
    for section in sections:
        for field,limit in fields.items():
            key='meta_'+section+'_'+field
            value=f.get(key,'').strip()
            if len(value)>limit:
                raise ValueError
            if section=='detail' and re.search('[{}]',re.sub(r'\{(?:'+ '|'.join(variables)+r')\}','',value)):
                raise HTTPException(400,'详情模板包含未支持的变量')
            values[key]=value
    features={}
    for line in f.get('features','').splitlines():
        if not line.strip():
            continue
        slug,title,terms=map(str.strip,line.split('|'))
        words=list(dict.fromkeys(x.strip() for x in terms.split(',') if x.strip()))
        if (not re.fullmatch('[a-z0-9-]{1,40}',slug) or slug in features or not 1<=len(title)<=60
            or not 1<=len(words)<=6 or any(not 2<=len(x)<=32 for x in words) or len(features)>=20):
            raise HTTPException(400,'专题标识、标题或关键词不符合要求')
        features[slug]=[title,words]
    values.update(features=f.get('features',''),feature_data=json.dumps(features,ensure_ascii=False))
    with w.db:
        w.db.executemany('insert or replace into settings values(?,?)',values.items())
    w.clear_caches()
    return RedirectResponse('/admin?tab=searchTools',303)


def meta(title,section,ctx):
    cfg=ctx['cfg']
    item=ctx.get('item')
    brand=cfg.get('brand') or '什么火了'
    result=dict(title=title+' · '+brand,keywords=cfg.get('keywords',''),
                description=((item or {}).get('text') or title+' · 汇集全网热门话题、实时快讯与各平台热榜，查看排名变化和历史趋势。')[:150])
    if not section:
        result.update(title=cfg.get('seo') or result['title']+' · 今日热榜、全网热搜与实时快讯',
                      description=cfg.get('description') or result['description'])
    elif item or not any(ctx.get(key) for key in ('board','day','word','collection')):
        for key,n in fields.items():
            template=cfg.get('meta_'+('detail' if item else section)+'_'+key)
            if template:
                if item:
                    ts,_,rank=ctx['points'][-1]
                    values=dict(title=title,brand=brand,source=ctx['board']['name'],rank=str(rank),
                                date=w.stamp(ts,'%Y-%m-%d'),summary=item.get('text') or title)
                    template=re.sub(r'\{(\w+)\}',lambda m:values[m[1]],template)
                result[key]=template[:n]
    return result


def _build_collections():
    # Use a bounded sample for discovery, then show only distinct, matching stories.
    sample=w.rows("""select h.id,h.uid,h.title,h.rank,h.ts,s.name from headlines h join sources s using(id)
        where enabled=1 and h.rank<=10 order by s.pos,h.rank,h.id limit 1500""")
    result={}
    for slug,(title,words) in json.loads(w.settings().get('feature_data','{}')).items():
        needles=[x.casefold() for x in words]
        hits=[r for r in sample if any(x in r['title'].casefold() for x in needles)]
        if hits:
            result['/feature/'+slug+'.html']=(title,hits[:80])
    unique={r['title']:r for r in sample}
    for word in w.content.cloud(unique.values()):
        if not 4<=len(word)<=32:
            continue
        hits=[r for r in unique.values() if word in r['title'].casefold()]
        if len(hits)>=2 and len({r['id'].split('~')[0] for r in hits})>=2:
            result['/focus/'+word+'.html']=(word+' · 跨平台排名对比',hits[:80])
    return result

def collections():
    return w.cached('collections',_build_collections,extra=w.settings().get('feature_data',''))


async def show(request,path):
    def _build():
        groups=collections()
        if path not in groups:
            raise HTTPException(404)
        title,hits=groups[path]
        return w.render(request,title,'topics',collection=True,groups=groups,matches=hits,cfg=w.settings())
    return await w.cached_html(request,path,_build,version=(w.data_fingerprint(),w.settings().get('feature_data','')))


async def feature(request:Request,slug:str):
    return await show(request,'/feature/'+slug+'.html')


async def focus(request:Request,word:str):
    return await show(request,'/focus/'+word+'.html')


async def topics_map():
    return w.xml_links(['/topics']+['/topic/'+t+'.html' for t in w.seo.terms()]+list(collections()))


def log_push(engine,kind,paths,msg):
    with w.db:
        w.db.execute('insert into push_log(ts,engine,kind,paths,msg) values(?,?,?,?,?)',
                     (int(time.time()),engine,kind,json.dumps(paths),msg))
        w.db.execute('delete from push_log where seq<=(select max(seq)-200 from push_log)')


def track(request,code):
    path=request.url.path
    if path.startswith(('/account','/admin','/static/','/rss/u/')):
        return
    agent=request.headers.get('user-agent','').lower()
    bot=next((b for b in w.seo.bots if b.lower() in agent),None)
    if bot:
        w.db.execute('insert into crawler_log(ts,bot,path,code) values(?,?,?,?)',
                     (int(time.time()),bot,path[:300],code))
        w.db.execute('delete from crawler_log where seq<=(select max(seq)-1000 from crawler_log)')
    if code==200 and hasattr(request.state,'snapshot_time'):
        w.db.execute('insert or replace into seen_items(id,uid,ts) values(?,?,?)',
                     (request.path_params['key'],request.path_params['uid'],request.state.snapshot_time))


async def dead():
    candidates=w.rows("""select i.id,i.uid,i.ts from seen_items i join sources s using(id)
        where enabled=1 and not exists(select 1 from history h where h.id=i.id and h.ts=i.ts)
        and not exists(select 1 from headlines h where h.id=i.id and h.uid=i.uid)
        order by i.checked,i.ts limit 100""")
    paths=[]
    for row in candidates:
        key,uid=row['id'],row['uid']
        if w.database==':memory:':
            item,points,_=w.read_trend(w.db,key,uid,True)
        else:
            async with w.trend_slots:
                item,points,_=await asyncio.to_thread(w.disk_trend,key,uid,True)
        if item and w.visible(item):
            with w.db:
                w.db.execute('update seen_items set ts=? where id=? and uid=?',(points[0][0],key,uid))
        elif not w.db.execute('select 1 from headlines where id=? and uid=?',(key,uid)).fetchone():
            paths.append(w.base+'/item/'+quote(key)+'/'+uid+'.html')
    with w.db:
        w.db.executemany('update seen_items set checked=? where id=? and uid=?',
            [(time.time_ns(),r['id'],r['uid']) for r in candidates])
    return PlainTextResponse(''.join(p+'\n' for p in paths),headers={
        'Content-Disposition':'attachment; filename="dead-links.txt"','Cache-Control':'no-store'})


def dashboard(stats):
    cfg=w.settings()
    checks=[('HTTPS 站点地址',stats['site_ok']),('首页标题',bool(cfg.get('seo'))),
            ('首页关键词',bool(cfg.get('keywords'))),('首页描述',bool(cfg.get('description'))),
            ('五个主栏目标题',all(cfg.get('meta_'+key+'_title') for key in list(sections)[:5])),
            ('详情标题模板',bool(cfg.get('meta_detail_title'))),('有效在榜详情',stats['titles']>0),
            ('历史归档',stats['days']>0),('热门话题',stats['topics']>0),('前台开放',cfg.get('maintenance')!='1')]
    return dict(checks=checks,score=sum(ok for _,ok in checks)*10,sections=sections,fields=fields,
        spiders=w.rows('select * from crawler_log order by seq desc limit 50'),
        pushes=w.rows('select * from push_log order by seq desc limit 30'))
