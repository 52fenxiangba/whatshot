"""Isolated full-capacity, restart, scheduling and freshness tests."""
import asyncio
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock,patch

import httpx


async def check(folder):
    os.environ.update(WEB_DB=str(folder/'test.sqlite'),COLLECT='0',ADMIN_PASSWORD='isolated',USE_LOG_FILE='false')
    from web import main as w,queueing as q
    now=int(time.time())
    w.ops.concurrency=1
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url='http://test',auth=('admin','isolated')) as c:
        async def post(action,**fields):
            return (await c.post('/admin',data=dict(csrf=w.csrf,action=action,**fields))).status_code
        async def step():
            async with asyncio.TaskGroup() as group:
                q.dispatch(group)
        w.locks.add('busy')
        with w.db:
            w.db.execute("insert into pauses values('weibo',?)",(now+3600,))
            w.db.execute("insert into retries values('zhihu',?,1)",(now+60,))
        assert await post('retry_batch',ids=json.dumps(['weibo','zhihu','weibo']))==303
        await step()
        assert q.waiting()==2 and len(w.rows('select * from pauses'))==len(w.rows('select * from retries'))==1
        assert await post('retry_batch',ids='["weibo"]')==409
        assert await post('queue',op='pause',batch=1)==303
        w.locks.clear()
        await step()
        assert q.dashboard(True)['counts']=={'paused':2}
        assert await post('queue',op='resume',batch=1)==303
        assert await post('retry_batch',ids='["baidu"]')==303
        assert await post('queue',op='first',batch=2)==303
        with patch.object(w,'collect',new=AsyncMock(return_value={'code':'BUSY'})) as collect:
            await step()
            assert collect.await_args.args[0]['id']=='baidu' and q.waiting()==3
        assert await post('queue',op='cancel',batch=2)==303
        with w.db:
            w.db.execute("update jobs set state='running' where id='weibo'")
        w.db.close()
        w.db=sqlite3.connect(w.database)
        w.db.row_factory=sqlite3.Row
        q.install(w)
        assert q.waiting()==2 and q.dashboard(True)['counts']['cancelled']==1
        with patch.object(w,'collect',new=AsyncMock(side_effect=[dict(ok=True,total=3),dict(ok=False,code='HTTP_403')])) as collect:
            await step()
            await step()
            assert [x.args[0]['id'] for x in collect.await_args_list]==['weibo','zhihu']
        assert q.dashboard(True)['counts']==dict(cancelled=1,done=1,failed=1)
        for path in ('/admin?tab=queue','/admin?tab=queue&progress=1'):
            r=await c.get(path)
            assert r.status_code==200 and 'HTTP_403' in r.text and '3 条' in r.text
        with w.db:
            q.observe('weibo',now-90000,'',True)
            q.observe('weibo',now,'',False)
            q.observe('zhihu',now-300000,'error',False)
            w.record('baidu',now,time.monotonic(),0,'HTTP 429',code='HTTP_429',retry_after=2400)
        groups=q.dashboard()['groups']
        assert groups['内容 24 小时未变'][0]['id']=='weibo'
        assert groups['长期失败'][0]['id']=='zhihu'
        assert w.rows("select next_ts from retries where id='baidu'")[0]['next_ts']==now+2400
        response=httpx.Response(429,headers={'Retry-After':'2400'},request=httpx.Request('GET','https://example.org'))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            assert w.ops.classify_error(e)['retry_after']==2400
        with patch.object(w.ops,'cn_proxy','http://localhost:8080'),patch.object(httpx.AsyncClient,'head',new=AsyncMock(return_value=response)):
            assert await post('probe',target='cn_proxy',back='queue')==303
            assert '429' in w.settings()['probe_status'] and 'ms' in w.settings()['probe_status']
    w.db.close()
    print('PASS saturation, dedup, priority, pause/resume/cancel, SQLite restart, progress, freshness, Retry-After and mock proxy')


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(check(Path(tmp)))
