"""Admin analytics and source configuration transfer."""
import asyncio
from datetime import date, timedelta
import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse, RedirectResponse


def install(module):
    global w
    w = module
    w.db.executescript("""
    create table if not exists popularity(day text,kind text,label text,n integer,primary key(day,kind,label));
    create table if not exists daily_jobs(day text primary key,n integer,ok integer);
    create table if not exists admin_log(seq integer primary key,ts integer,action text,code integer);
    """)
    with w.db:
        w.db.execute("""insert or ignore into daily_jobs
            select date(ts,'unixepoch','localtime'),count(*),sum(error='') from attempts group by 1""")


def track(conn,request,page):
    if page=='board':
        label=request.path_params.get('key')
    elif page=='search' and request.query_params.get('result','1')=='1':
        if not conn.execute("select 1 from settings where k='terms_on' and v='1'").fetchone():
            return
        label=' '.join(request.query_params.get('q','').split()).casefold()
        if not re.fullmatch(r'[\w .+\-]{2,32}',label) or re.search(r'\d{7}',label):
            return
    else:
        return
    if label:
        today=date.today().isoformat()
        if page=='search' and conn.execute("select count(*) from popularity where day=? and kind='search'",(today,)).fetchone()[0]>=2000:
            conn.execute('update popularity set n=n+1 where day=? and kind=? and label=?',(today,page,label))
            return
        conn.execute('insert into popularity values(?,?,?,1) on conflict(day,kind,label) do update set n=n+1',
                     (today,page,label))


def record(ts,error):
    w.db.execute("""insert into daily_jobs values(date(?,'unixepoch','localtime'),1,?)
        on conflict(day) do update set n=n+1,ok=ok+excluded.ok""",(ts,int(not error)))


def maintain():
    with w.db:
        for table in ('daily_jobs','popularity'):
            w.db.execute(f'delete from {table} where day<?',((date.today()-timedelta(days=89)).isoformat(),))
    if w.settings().get('optimize','1')=='1':
        w.db.execute('pragma optimize')
        w.status('optimized','已执行 SQLite optimize')


def alert_channels():
    return dict(webhook=bool(os.getenv('ALERT_WEBHOOK_URL','').strip()),
                email=bool(os.getenv('ALERT_EMAIL','').strip() and w.members.email_ready()))

def alerts_summary():
    today=date.today().isoformat()
    row=w.db.execute('select n,ok from daily_jobs where day=?',(today,)).fetchone()
    n,ok=(row[0],row[1]) if row else (0,0)
    cfg=w.settings()
    alerts=[]
    attempted=w.db.execute('select count(*) from sources where enabled=1 and attempt>0').fetchone()[0]
    failed=w.db.execute("select count(*) from sources where enabled=1 and error!=''").fetchone()[0]
    if attempted and ((failed>=50 and failed*100>=attempted*15) or (attempted>=10 and failed*100>=attempted*50)):
        alerts.append(f'大量渠道采集失败：{failed} / {attempted}（{failed*100/attempted:.1f}%），请检查网络或国内代理')
    if n>=10 and ok*100<n*int(cfg.get('threshold',70)):
        alerts.append(f'今日采集成功率 {ok/n:.1%}，低于设定值')
    if cfg.get('maintenance_error'):
        alerts.append('最近维护异常 · '+cfg['maintenance_error'])
    paused=w.db.execute('select count(*) from pauses join sources using(id) where enabled=1').fetchone()[0]
    if paused:
        alerts.append(f'{paused} 个数据源自动暂停')
    return alerts


async def notify_alerts():
    alerts=alerts_summary()
    ch=alert_channels()
    if not alerts or not (ch['webhook'] or ch['email']):
        return
    sig=hashlib.sha256('\n'.join(alerts).encode()).hexdigest()[:16]
    cfg=w.settings()
    now_ts=int(time.time())
    if cfg.get('last_alert_hash')==sig and now_ts-int(cfg.get('last_alert_ts',0))<21600:
        return
    lines=['[WhatsHot 运维告警]','站点: '+w.base,*('- '+a for a in alerts)]
    fd=w.ops.failures_dashboard()
    if fd['total_failed']:
        top_codes='，'.join(f'{c}×{cnt}' for c,cnt in fd['by_code'][:3])
        if top_codes:
            lines.append('主要错误码: '+top_codes)
        sample='、'.join(f"{x['name']}({x['code']})" for x in fd['items'][:5])
        if sample:
            lines.append('失败示例: '+sample)
        if w.templates.globals['admin_path']=='/admin':
            lines.append('诊断页面: '+w.base+'/admin?tab=failures')
        else:
            lines.append('请在后台查看采集失败诊断')
    text='\n'.join(lines)
    sent=False
    err=''
    if ch['webhook']:
        try:
            await w.public_post_json(os.getenv('ALERT_WEBHOOK_URL','').strip(),{'msg_type':'text','content':{'text':text},'text':text})
            sent=True
        except Exception as exc:
            err=w.short_error(exc)
    if ch['email']:
        try:
            await asyncio.to_thread(w.members.send,os.getenv('ALERT_EMAIL','').strip(),'WhatsHot 运维告警',text)
            sent=True
        except Exception as exc:
            err=err or type(exc).__name__
    if sent:
        with w.db:
            w.db.executemany('insert or replace into settings values(?,?)',[('last_alert_hash',sig),('last_alert_ts',str(now_ts))])
        w.status('alert_status','已发送运维告警')
    elif err:
        w.status('alert_status','告警发送失败 · '+err)

def collecting():
    return os.getenv('COLLECT','1')=='1' and w.settings().get('schedule','1')=='1'


def dashboard():
    days=[(date.today()-timedelta(days=i)).isoformat() for i in reversed(range(7))]
    visits=dict(w.db.execute('select day,sum(n) from views where day>=? group by day',(days[0],)))
    jobs={d:(n,ok) for d,n,ok in w.db.execute('select * from daily_jobs where day>=?',(days[0],))}
    series=[]
    for i,day in enumerate(days):
        n,ok=jobs.get(day,(0,0))
        series.append(dict(day=day[5:],pv=visits.get(day,0),n=n,ok=ok,
                           rate=round(ok*100/n,1) if n else None,x=30+i*90))
    alerts=alerts_summary()
    return dict(series=series,peak=max([1,*visits.values()]),alerts=alerts,
        terms=w.rows("""select label,sum(n) total from popularity where day>=? and kind='search'
            group by label having sum(n)>=3 order by total desc,label limit 10""",days[0]),
        boards=w.rows("""select s.id,s.name,sum(p.n) total from popularity p join sources s on p.label=s.id
            where p.day>=? and p.kind='board' and s.enabled=1 group by s.id order by total desc,s.id limit 10""",days[0]),
        channels=alert_channels(),
        audit=w.rows('select * from admin_log order by seq desc limit 30'))


actions={'admin_path':'修改后台访问地址','friends':'保存友情链接','queue':'管理采集队列','metadata':'搜索配置','dead':'导出死链','tasks':'定时任务','export':'导出数据源','import':'导入数据源','settings':'采集与代理',
         'runtime':'运行设置','purge':'清空页面缓存','history':'清理历史','images':'清理图片',
         'seo':'SEO 设置','member':'用户状态','content':'内容设置','push':'搜索推送',
         'batch':'批量启停','appearance':'网站设置','refresh':'手动采集',
         'probe':'连通性检测','ai_now':'手动 AI 分析','del_insight':'删除 AI 解读',
         'preset':'榜单预设','gen_digest':'生成简报','push_digest':'推送简报',
         'retry_batch':'批量重试失败源','unpause_all':'解除全部暂停','disable_one':'停用单个源'}


def log(action,code):
    with w.db:
        w.db.execute('insert into admin_log(ts,action,code) values(?,?,?)',
                     (int(time.time()),actions.get(action,'编辑数据源'),code))
        w.db.execute('delete from admin_log where seq<=(select max(seq)-500 from admin_log)')


fields=('id','name','section','cat','pos','enabled','url','seconds','pinned')


def import_sources(data):
    if not isinstance(data,list) or not 1<=len(data)<=5000:
        raise ValueError
    existing={s['id']:s['url'] for s in w.sources(True)}
    seen=set()
    with w.db:
        for row in data:
            if not isinstance(row,dict) or set(row)!=set(fields):
                raise ValueError
            key,name,section,cat,pos,enabled,url,seconds,pinned=(row[k] for k in fields)
            if (not all(isinstance(v,str) for v in (key,name,section,cat,url))
                or not all(type(v) is int for v in (pos,enabled,seconds,pinned))
                or key in seen or not name.strip() or not cat.strip()
                or section not in ('boards','flash','social','gold') or enabled not in (0,1)
                or pinned not in (0,1) or (seconds and not 300<=seconds<=86400)):
                raise ValueError
            seen.add(key)
            if key in existing:
                if existing[key]!=url:
                    raise ValueError
                w.db.execute('update sources set name=?,section=?,cat=?,pos=?,enabled=? where id=?',
                             (name,section,cat,pos,enabled,key))
            else:
                if key.startswith('json-'):
                    w.parse_json_spec(url)
                elif not (re.fullmatch('rss-[a-f0-9]{12}',key) and w.safe(url) and url.startswith('https://')
                        and urlsplit(url).port in (None,443)):
                    raise ValueError
                w.db.execute('insert into sources(id,name,section,cat,pos,enabled,url) values(?,?,?,?,?,?,?)',
                             (key,name,section,cat,pos,enabled,url))
            w.db.execute('insert or replace into preferences values(?,?,?)',(key,seconds,pinned))


async def handle(f):
    if f['action']=='export':
        return JSONResponse([{k:s[k] for k in fields} for s in w.sources(True)],
            headers={'Content-Disposition':'attachment; filename="whatshot-sources.json"','Cache-Control':'no-store'})
    if f['action']=='import':
        if f.get('confirm')!='yes' or not hasattr(f.get('file'),'read'):
            raise HTTPException(400,'请选择 JSON 文件并确认合并')
        raw=await f['file'].read(4*1024*1024+1)
        if len(raw)>4*1024*1024:
            raise HTTPException(413,'文件超过 4 MB')
        try:
            import_sources(json.loads(raw.decode('utf-8-sig')))
        except (ValueError,OverflowError,RecursionError):
            raise HTTPException(400,'导入失败，检查格式、重复 ID 和来源地址。未写入任何变更')
        w.clear_caches()
        return RedirectResponse('/admin?tab=transfer&imported=1',303)
    threshold=int(f['threshold'])
    if not 0<=threshold<=100:
        raise HTTPException(400,'告警阈值应在 0–100 之间')
    values={key:str(int(key in f)) for key in ('schedule','optimize','terms_on')}
    values['threshold']=str(threshold)
    with w.db:
        w.db.executemany('insert or replace into settings values(?,?)',values.items())
    return RedirectResponse('/admin?tab=tasks',303)
