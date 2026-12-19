"""Durable manual retries sharing slots with the single-process collector."""
import asyncio
import time
from fastapi import HTTPException
from fastapi.responses import RedirectResponse

labels={'waiting':'等待','running':'执行中','paused':'暂停','done':'成功','failed':'失败','cancelled':'取消'}


def install(module):
    global w
    w=module
    w.db.executescript("""
    create table if not exists jobs(
        seq integer primary key autoincrement,batch integer,id text,created integer,
        force_cn integer,priority integer,state text,result text default '');
    create unique index if not exists job_active on jobs(id) where state in ('waiting','running','paused');
    create index if not exists job_batch on jobs(batch);
    create table if not exists freshness(id text primary key,last_ok integer,changed integer,failed_since integer);
    insert or ignore into freshness
        select id,case when error='' then attempt else coalesce(latest,0) end,coalesce(latest,0),
        case when error!='' then attempt else 0 end from
        (select s.*,(select max(ts) from history h where h.id=s.id) latest from sources s);
    """)
    recover()


def recover():
    with w.db:
        w.db.execute("update jobs set state='waiting',result='重启恢复' where state='running'")


def observe(key,now,error,changed):
    w.db.execute("""insert into freshness values(?,?,?,?) on conflict(id) do update set
        last_ok=case when excluded.last_ok>0 then excluded.last_ok else last_ok end,
        changed=case when excluded.changed>0 then excluded.changed else changed end,
        failed_since=case when excluded.failed_since=0 then 0 when failed_since>0 then failed_since else excluded.failed_since end""",
        (key,0 if error else now,now if changed and not error else 0,now if error else 0))


def submit(ids,force_cn=False):
    if not isinstance(ids,list) or not 1<=len(ids)<=10 or not all(isinstance(k,str) for k in ids):
        raise HTTPException(400,'每批请选择 1–10 个有效渠道')
    if force_cn and not w.ops.cn_proxy:
        raise HTTPException(400,'请先配置国内代理')
    now=int(time.time())
    with w.db:
        batch=w.db.execute('select coalesce(max(batch),0)+1 from jobs').fetchone()[0]
        added=0
        for key in dict.fromkeys(ids):
            w.find(key)
            added+=w.db.execute("""insert or ignore into jobs(batch,id,created,force_cn,priority,state)
                values(?,?,?,?,0,'waiting')""",(batch,key,now,int(force_cn))).rowcount
        if not added:
            raise HTTPException(409,'渠道已有任务，请在采集队列查看或恢复')
        w.db.execute("""delete from jobs where batch<=? and batch not in
            (select batch from jobs where state in ('waiting','running','paused'))""",(batch-200,))
    w.status('retry_status',f'批次 #{batch} 已入队 {added} 个，重复跳过 {len(ids)-added} 个。请在采集队列查看执行结果')
    return batch


def control(f):
    batch=int(f['batch'])
    op=f['op']
    with w.db:
        if op=='first':
            w.db.execute("""update jobs set priority=(select max(priority)+1 from jobs)
                where batch=? and state='waiting'""",(batch,))
        elif op in ('pause','resume','cancel'):
            old,new={'pause':('waiting','paused'),'resume':('paused','waiting'),'cancel':('waiting','cancelled')}[op]
            w.db.execute("update jobs set state=? where batch=? and state in (?,?)",
                         (new,batch,old,'paused' if op=='cancel' else old))
        else:
            raise HTTPException(400)
    return RedirectResponse('/admin?tab=queue',303)


def occupied(key):
    return w.db.execute("select 1 from jobs where id=? and state in ('waiting','running','paused')",(key,)).fetchone()


def waiting():
    return w.db.execute("select count(*) from jobs where state='waiting'").fetchone()[0]


async def run(job):
    key=job['id']
    try:
        src=w.find(key)
        if job['force_cn'] and not w.ops.cn_proxy:
            state,result='failed','代理未配置'
        else:
            res=await (w.collect(src,force_cn=True) if job['force_cn'] else w.collect(src))
            if res.get('code')=='BUSY':
                state,result='waiting','等待空闲名额'
            else:
                state='done' if res['ok'] else 'failed'
                result=str(res.get('total',0))+' 条' if res['ok'] else res.get('code','ERROR')
    except HTTPException:
        state,result='cancelled','来源已停用'
    except Exception as exc:
        state,result='failed',type(exc).__name__
    with w.db:
        w.db.execute('update jobs set state=?,result=? where seq=?',(state,result,job['seq']))


def dispatch(group):
    free=w.ops.concurrency-len(w.locks)
    if free<=0:
        return
    jobs=w.rows("""select * from jobs where state='waiting'
        order by priority desc,seq limit ?""",w.ops.concurrency)
    for job in jobs:
        if job['id'] in w.locks:
            continue
        with w.db:
            w.db.execute("update jobs set state='running' where seq=?",(job['seq'],))
        group.create_task(run(job))
        free-=1
        if not free:
            break


async def worker():
    async with asyncio.TaskGroup() as group:
        while True:
            try:
                dispatch(group)
            except w.sqlite3.OperationalError as exc:
                w.status('scheduler_error',type(exc).__name__)
            await asyncio.sleep(1)


def dashboard(progress=False):
    batches=w.rows("""select batch,created,force_cn,count(*) total,
        sum(state='waiting') waiting,sum(state='paused') paused,sum(state='running') running,
        sum(state='done') done,sum(state='failed') failed,sum(state='cancelled') cancelled
        from jobs group by batch
        having waiting+paused+running>0 or batch>(select max(batch)-30 from jobs)
        order by (waiting+paused+running>0) desc,max(priority) desc,batch desc""")
    for b in batches:
        b['finished']=b['done']+b['failed']+b['cancelled']
        b['tasks']=w.rows("""select j.*,s.name from jobs j join sources s using(id)
            where batch=? order by seq""",b['batch'])
    data=dict(batches=batches,labels=labels,busy=sorted(w.locks),
              counts=dict(w.db.execute('select state,count(*) from jobs group by state')))
    if progress:
        return data
    now=int(time.time())
    rows=w.rows("""select s.id,s.name,s.error,coalesce(f.last_ok,0) last_ok,coalesce(f.changed,0) changed,
        coalesce(f.failed_since,0) failed_since from sources s left join freshness f using(id)
        where enabled=1 order by last_ok,s.pos""")
    groups={'长期失败':[],'超 24 小时未成功':[],'超 6 小时未成功':[],'内容 24 小时未变':[],'暂无成功记录':[],'近期成功':[]}
    for s in rows:
        if s['failed_since'] and now-s['failed_since']>=3*86400:
            label='长期失败'
        elif not s['last_ok']:
            label='暂无成功记录'
        elif now-s['last_ok']>=86400:
            label='超 24 小时未成功'
        elif now-s['last_ok']>=21600:
            label='超 6 小时未成功'
        elif s['changed'] and now-s['changed']>=86400:
            label='内容 24 小时未变'
        else:
            label='近期成功'
        groups[label].append(s)
    return dict(data,groups=groups)
