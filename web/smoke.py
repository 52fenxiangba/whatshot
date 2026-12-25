"""Run from project root using python -m web.smoke."""
import os
import asyncio
import json
import time
import xml.etree.ElementTree as ET
from unittest.mock import patch, AsyncMock
import httpx

os.environ.update(WEB_DB=':memory:', COLLECT='0', ADMIN_PASSWORD='local-test',USE_LOG_FILE='false')
from web import main as w

async def check():
    assert len(w.routes)>=2000
    transport=httpx.ASGITransport(app=w.app)
    async with httpx.AsyncClient(transport=transport,base_url='http://test') as c:
        first=await c.get('/')
        assert first.content==(await c.get('/')).content
        raw=await c.get('/',headers={'accept-encoding':'identity'})
        assert raw.content==first.content and 'content-encoding' not in raw.headers
        assert (await c.get('/admin')).status_code==401
        c.auth=('admin','local-test')
        assert (await c.post('/admin',data={'csrf':'bad'})).status_code==403
        data=dict(csrf=w.csrf,action='settings',ad='展示',link='javascript:alert(1)',interval='600',proxy='{}')
        assert (await c.post('/admin',data=data)).status_code==400
        data.update(link='https://example.com',proxy='{"github.com":"socks5://127.0.0.1:1080"}')
        assert (await c.post('/admin',data=data)).status_code==303
        assert w.config.ROUTE_PROXY==data['proxy']
        form=dict(csrf=w.csrf,name='测试',section='boards',cat='独立',pos=0,enabled='on',url='https://example.com/feed')
        assert (await c.post('/admin',data=form)).status_code==303
        s=next(a for a in w.sources() if a['url'])
        with patch.object(w,'rss_input',new=AsyncMock(return_value=[dict(title='标题',url='https://example.com/a',hot=42)])):
            await w.collect(s)
        b=w.snapshot(s)
        w.db.execute('insert into history values(?,?,?)',(s['id'],b['ts']-60,json.dumps([dict(b['entries'][0],hot=20)])))
        item='/item/'+s['id']+'/'+b['entries'][0]['uid']+'.html'
        assert (await c.get(item[:-5])).status_code==301
        assert '20, 1]' in (await c.get(item)).text
        assert '42, 1]' in (await c.get(item)).text
        assert (await c.get('/api/'+s['id'])).json()['data'][0]['hot']==42
        before=b['ts']-86400
        old=[dict(b['entries'][0],hot=0)]
        w.db.execute('insert into history values(?,?,?)',(s['id'],before,json.dumps(old)))
        path='/board/'+s['id']
        assert '0, 1]' in (await c.get(item)).text
        assert '回到最新' in (await c.get(path+'?ts='+str(before))).text
        assert (await c.get(path+'?ts='+str(before+1))).status_code==404
        assert (await c.get(path+'?ts=-1')).status_code==400
        old.insert(0,dict(old[0],uid='a'*20,title='新话题'))
        w.db.execute('update history set items=? where id=? and ts=?',(json.dumps(old),s['id'],b['ts']-60))
        assert '↑ 1' in (await c.get(path)).text
        prior=(await c.get(path+'?ts='+str(b['ts']-60))).text
        assert '↓ 1' in prior and '新上榜' in prior
        w.db.execute('delete from headlines')
        w.sync_titles()
        assert item in (await c.get('/search?q=标题&scope=boards')).text
        assert item not in (await c.get('/search?q=标题&scope=gold')).text
        assert item in (await c.get('/sitemap/1.xml')).text
        assert '/sitemap/1.xml' in (await c.get('/sitemap.xml')).text
        assert (await c.get('/sitemap/2.xml')).status_code==404
        assert (await c.get('/news')).headers.get('content-encoding')=='gzip'
        for path in ['/rss/'+s['id'],'/sitemap.xml','/sitemap/boards.xml','/sitemap/1.xml']:
            ET.fromstring((await c.get(path)).content)
        for k in [*w.nav,'admin','saved','ai-timeline','search','board/'+s['id']]:
            assert (await c.get('/'+k)).status_code==200,k
        policy=dict(csrf=w.csrf,action='content',quota=1,blocked='标题',friends='示例|https://example.com')
        assert (await c.post('/admin',data=policy)).status_code==303
        assert (await c.get(item)).status_code==404
        assert item not in (await c.get('/search?q=标题')).text
        assert (await c.get('/api/'+s['id'])).json()['data']==[]
        assert '标题' not in (await c.get('/rss/'+s['id'])).text
        assert (await c.get('/sitemap/1.xml')).status_code==404
        policy['blocked']=''
        assert (await c.post('/admin',data=policy)).status_code==303
        assert item in (await c.get('/sitemap/1.xml')).text
        assert '示例' in (await c.get('/')).text
        assert (await c.post('/admin',data=dict(policy,friends='坏|javascript:alert(1)'))).status_code==400
        assert (await c.post('/admin',data=dict(form,id=s['id'],seconds=299))).status_code==400
        assert (await c.post('/admin',data=dict(form,id=s['id'],seconds=3600,pinned='on'))).status_code==303
        prefs=w.rows('select * from preferences where id=?',s['id'])[0]
        assert prefs['seconds']==3600 and prefs['pinned']==1
        requests=[]
        def mock(request):
            requests.append(request)
            if request.url.path=='/v1/chat/completions':
                return httpx.Response(200,json={'choices':[{'message':{'content':'模拟摘要<script>'}}]})
            if request.url.host=='api.indexnow.org':
                assert json.loads(request.content)['host']=='example.com'
                return httpx.Response(202)
            assert request.url.host=='data.zz.baidu.com'
            return httpx.Response(200,json={'success':2})
        original=httpx.AsyncClient
        env=dict(AI_BASE_URL='https://example.com/v1',AI_MODEL='demo',AI_API_KEY='fake-secret',
                 INDEXNOW_KEY='test-key-123',BAIDU_TOKEN='example')
        with patch.dict(os.environ,env),patch.object(w,'base','https://example.com'),patch.object(
                w.content.httpx,'AsyncClient',side_effect=lambda **kw:original(transport=httpx.MockTransport(mock),**kw)):
            await w.ai_once()
            await w.ai_once()
            assert w.ai_count()==1 and len(requests)==1
            assert '模拟摘要&lt;script&gt;' in (await c.get(item)).text
            assert (await c.get('/test-key-123.txt')).text=='test-key-123'
            for engine in ('baidu','bing'):
                assert (await c.post('/admin',data=dict(action='push',csrf=w.csrf,engine=engine))).status_code==303
            assert len(requests)==3 and 'fake-secret' not in (await c.get('/admin')).text
        assert w.content.cloud([{'title':'人工智能发展'},{'title':'人工智能技术'}])['人工智能']==2
        form.pop('enabled')
        form['id']=s['id']
        await c.post('/admin',data=form)
        assert (await c.get(item)).status_code==404
        assert item not in (await c.get('/search?q=标题')).text
        assert (await c.get('/sitemap/1.xml')).status_code==404
        assert s['id'] not in (await c.get('/sitemap/boards.xml')).text
        look=dict(csrf=w.csrf,action='appearance',brand='测试站',seo='测试首页',
                  top_link='javascript:bad',top_ad='广告测试',sort_events=99)
        assert (await c.post('/admin',data=look)).status_code==400
        look['top_link']='https://example.com/'
        assert (await c.post('/admin',data=look)).status_code==303
        home=(await c.get('/')).text
        assert '<title>测试首页</title>' in home and '广告测试' in home and '测试站' in home
        assert home.index('data-module="first"')<home.index('data-module="events"')
        assert '一件事为什么火' in (await c.get('/home-parts/events')).json()['html']
        batch=dict(csrf=w.csrf,action='batch',ids=json.dumps(['weibo','bogus']),enabled=0)
        assert (await c.post('/admin',data=batch)).status_code==400
        assert w.find('weibo')
        batch['ids']=json.dumps(['weibo','zhihu'])
        for value in (0,1):
            batch['enabled']=value
            assert (await c.post('/admin',data=batch)).status_code==303
            assert (await c.get('/api/weibo')).status_code==(200 if value else 404)
        with patch.object(w,'rss_input',new=AsyncMock(side_effect=TimeoutError())):
            for delay in (60,180,0):
                await w.collect(s)
                retry=w.rows('select * from retries where id=?',s['id'])[0]
                assert abs(retry['next_ts']-int(time.time())-delay)<=1 if delay else not retry['next_ts']
        with patch.object(w,'rss_input',new=AsyncMock(return_value=[dict(title='恢复',url='https://example.com/')])):
            await w.collect(s)
        assert not w.rows('select * from retries where id=?',s['id'])
        assert 'TimeoutError' in (await c.get('/admin')).text
        def fixture(src):
            title='今日重要科技产品正式发布第'+('２' if src['id']=='b' else '3' if src['id']=='c' else '2')+'代'
            return dict(ts=1,entries=[dict(uid='a',title=title)])
        with patch.object(w,'snapshot',fixture):
            ranked=w.events([dict(id=k,name=k,section='boards',pos=1) for k in ['a','a~2','b','c']],False)
            assert len(ranked)==2 and ranked[0]['score']==20 and len(ranked[0]['refs'])==3
        # Four slots, then refill around one slow request.
        started=[]
        async def fake_collect(src):
            key=src['id']
            started.append(key)
            w.locks.add(key)
            try:
                if len(started)==1:
                    await asyncio.Event().wait()
                w.db.execute('update sources set attempt=? where id=?',(int(time.time()),key))
            finally:
                w.locks.discard(key)
        sleep=asyncio.sleep
        async def tick(seconds):
            await sleep(0)
            if len(started)>=7:
                raise asyncio.CancelledError()
        with patch.object(w,'collect',fake_collect),patch.object(asyncio,'sleep',tick):
            try:
                await asyncio.wait_for(w.scheduler(),timeout=2)
            except asyncio.CancelledError:
                pass
        assert len(set(started))==7 and not w.locks
        print('PASS',len(w.routes),'boards, admin, RSS, API, history, sitemap')

asyncio.run(check())
