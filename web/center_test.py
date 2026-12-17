"""Run with python -m web.center_test, using an isolated in-memory database."""
import asyncio
import json
import os
import time
from unittest.mock import patch
import httpx

os.environ.update(WEB_DB=':memory:',COLLECT='0',ADMIN_PASSWORD='local-test',USE_LOG_FILE='false')
from web import main as w


async def check():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url='http://test') as c:
        async def post(action,files=None,**fields):
            return await c.post('/admin',data=dict(action=action,csrf=w.csrf,**fields),files=files)

        assert (await post('export')).status_code==401
        c.auth=('admin','local-test')
        await c.get('/search?q=private')
        assert not w.rows('select * from popularity')
        assert (await post('tasks',threshold=120)).status_code==400
        assert (await post('tasks',threshold=80,terms_on='on',optimize='on')).status_code==303
        with patch.dict(os.environ,COLLECT='1'):
            assert not w.center.collecting()
            with patch.object(w,'collect') as collect:
                await c.get('/board/weibo')
                collect.assert_not_called()
                await post('refresh',id='weibo')
                collect.assert_awaited_once()
            assert (await post('tasks',threshold=80,terms_on='on',optimize='on',schedule='on')).status_code==303
            assert w.center.collecting()
        await c.get('/search?q=person@example.com')
        for _ in range(3):
            await c.get('/search?q=Codex')
        with w.db:
            for i in range(10):
                w.record('weibo',int(time.time()),time.monotonic(),0,'TimeoutError' if i<4 else '')
        stats=w.center.dashboard()
        assert stats['series'][-1]['rate']==60 and stats['alerts']
        assert stats['terms']==[dict(label='codex',total=3)]
        assert stats['boards'][0]['id']=='weibo'
        assert len(w.rows('select * from popularity'))==2
        exported=await post('export')
        data=exported.json()
        assert len(data)==len(w.routes) and 'attachment' in exported.headers['content-disposition']

        async def upload(rows):
            return await post('import',files={'file':('sources.json',json.dumps(rows))},confirm='yes')

        assert (await upload(data)).status_code==303
        a=dict(data[0],name='已改名',seconds=600,pinned=1)
        assert (await upload([a,a])).status_code==400
        assert w.sources(True)[0]['name']==data[0]['name']
        rss=dict(a,id='rss-000000000001',url='https://example.org/feed')
        assert (await upload([a,dict(rss,url='http://example.org')])).status_code==400
        assert (await upload([a,rss])).status_code==303
        assert w.rows('select name from sources where id=?',a['id'])[0]['name']==a['name']
        assert w.rows('select seconds from preferences where id=?',rss['id'])[0]['seconds']==600
        w.db.execute("insert into popularity values('2000-01-01','search','old',1)")
        w.center.maintain()
        assert 'optimized' in w.settings() and not w.rows("select * from popularity where label='old'")
        assert w.center.dashboard()['audit'][0]['action']=='导入数据源'
        assert 'codex' in (await c.get('/admin')).text
        print('PASS dashboard, opt-in search, board visits, alerts, scheduling, source round trip, rollback, audit and optimize')


if __name__=='__main__':
    asyncio.run(check())
