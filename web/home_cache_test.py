import os, asyncio, time, tempfile, json, threading
from pathlib import Path
import httpx
async def run():
    from web import main as w
    now=int(time.time())
    with w.db:
        w.db.executemany("insert into history values('weibo',?,'[]')",((now-i,) for i in range(1,100001)))
        w.db.execute("update sources set attempt=? where id='weibo'",(now,))
        w.db.execute("insert into history values('weibo',?,?)",(now,json.dumps([dict(title='首次标题',uid='a'*20,url='',text='')])))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url='http://test') as c:
        t=time.perf_counter()
        first=await c.get('/')
        print('cold ms',round((time.perf_counter()-t)*1000,2))
        assert '首次标题' in first.text
        assert 'data-later' in first.text and '常刷的平台' not in first.text
        part=await c.get('/home-parts/top')
        assert '常刷的平台' in part.json()['html']
        assert (await c.get('/home-parts/unknown')).status_code==404
        assert 'data-icon=' in first.text and '<img class="platform"' not in first.text
        t=time.perf_counter()
        for _ in range(20):
            assert (await c.get('/')).headers['x-home-cache']=='HIT'
        print('hit avg ms',round((time.perf_counter()-t)*50,2))
        with w.db:
            w.db.execute("insert into settings values('brand','新版站点')")
        old=w.build_home
        start=threading.Event()
        gate=threading.Event()
        def slow(builder):
            start.set()
            gate.wait(5)
            return old(builder)
        w.build_home=slow
        w.public_cache['/']=(time.monotonic()-1,*w.public_cache['/'][1:])
        task=asyncio.create_task(w.home_loop())
        assert await asyncio.to_thread(start.wait,3)
        stale=await asyncio.wait_for(c.get('/'),2)
        assert stale.headers['x-home-cache']=='STALE' and stale.content==first.content
        gate.set()
        for i in range(100):
            await asyncio.sleep(.05)
            if '新版站点' in (await c.get('/')).text: break
        else: raise AssertionError('refresh')
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        w.clear_caches()
        await asyncio.gather(*(c.get('/') for _ in range(6)))
        assert w.ops.misses==3,w.ops.misses
        print('PASS stale, refresh, single build')
        # Capture actual ASGI delivery, not the completion of background work.
        count=lambda:w.db.execute("select sum(n) from views where page='home'").fetchone()[0]
        before=count()
        sent=asyncio.Event()
        async def send(msg):
            if msg['type']=='http.response.body' and not msg.get('more_body'):
                sent.set()
        async def receive():
            await asyncio.Event().wait()
        scope=dict(type='http',method='GET',path='/',headers=[],query_string=b'',http_version='1.1')
        for path in ('/','/news','/board/weibo'):
            # The board fixture includes 100,000 snapshot options. Measure delivery after warming.
            await c.get(path,headers={'X-Whatshot-Preload':'1'})
            sent.clear()
            scope['path']=path
            w.db.execute('begin immediate')
            try:
                t=time.perf_counter()
                request=asyncio.create_task(w.app(dict(scope),receive,send))
                await asyncio.wait_for(sent.wait(),1)
                print('locked response ms',path,round((time.perf_counter()-t)*1000,2))
            finally:
                w.db.rollback()
            await request
        assert count()==before+1
        warm={'X-Whatshot-Preload':'1'}
        for path in ['/events','/news','/newsflash','/social','/gold','/topics','/digest',
                     '/archive','/ai-timeline','/developers','/search','/saved','/events?ai=1',
                     '/events?view=cross','/events?view=rising','/boards','/flash']:
            r=await c.get(path,headers=warm)
            assert r.status_code==200 and 'max-age=' in r.headers['cache-control'],path
        assert count()==before+1
        print('PASS 17 background pages')
        w.ops.ttl=0
        assert (await c.get('/news',headers=warm)).status_code==204
        full=await c.get('/')
        assert '常刷的平台' in full.text and 'data-later' not in full.text
    w.db.close()
with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(WEB_DB=str(Path(tmp)/'test.sqlite'),COLLECT='0',ADMIN_PASSWORD='testonly',USE_LOG_FILE='false')
    asyncio.run(run())
