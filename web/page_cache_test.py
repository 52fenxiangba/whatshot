"""Run python -m web.page_cache_test with an isolated, file-backed database."""
import asyncio
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import httpx


async def check():
    from web import main as w
    now=int(time.time())
    cat='自选 & + 分类'
    uid='a'*20
    with w.db:
        w.db.executemany("insert into sources(id,name,section,cat,pos,enabled,url) values(?,?,'boards',?,0,1,'')",
                         [(f'test{i}',f'测试榜{i}',cat) for i in range(9)])
        for i,key in enumerate(['weibo','zhihu']+[f'test{j}' for j in range(9)]):
            items=[dict(title='人工智能新突破'+str(i),uid=uid,text='',url='')]
            w.db.execute('insert into history values(?,?,?)',(key,now,json.dumps(items)))
            w.db.execute('update sources set attempt=? where id=?',(now,key))
            w.index_titles(key,now,items)
        w.db.execute("insert into settings values('feature_data',?)",(json.dumps({'ai':['前沿科技',['人工智能']]}),))
    await w.digest.generate()
    w.ops.ttl=300
    t=time.perf_counter()
    await w.warm_pages()
    print('warm',len(w.public_cache),'pages in',round(time.perf_counter()-t,2),'s')
    assert not w.rows('select * from views') and not w.rows('select * from visits')
    assert len(w.public_cache)>512
    assert not w._warm_keys.difference(w.public_cache)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url='http://test') as c:
        warm={'X-Whatshot-Preload':'1'}
        date=w.seo.days()[0]
        paths=['/events','/events?view=cross','/events?ai=1','/events?view=rising','/topics',
               '/archive',f'/archive/{date}.html','/digest',f'/digest/{date}.html','/feature/ai.html',
               '/ai-timeline','/developers','/search','/search?scope=flash','/saved','/board/weibo']
        paths.extend('/topic/'+word+'.html' for word in w.seo.terms())
        paths.extend(w.search_tools.collections())
        for row in w.rows('''select section,cat,count(*) n from sources where enabled group by section,cat
                             union all select section,'',count(*) from sources where enabled group by section'''):
            section=row['section']
            for page in range(1,(row['n']+7)//8+1):
                for days in ((7,30) if section=='gold' else (7,)):
                    for name in {section,{'boards':'news','flash':'newsflash'}.get(section,section)}:
                        paths.append('/'+name+'?'+urlencode(dict(page=page,cat=row['cat'],days=days)))
        for path in paths:
            r=await c.get(path,headers=warm)
            assert r.status_code==200 and r.headers.get('x-page-cache')=='HIT',path
            if path.startswith(('/search','/saved')):
                assert r.headers['cache-control']=='private, max-age=30'
            else:
                assert r.headers['cache-control']=='public, max-age=30, stale-while-revalidate=30'
        assert not w.rows('select * from views')
        print('PASS',len(paths),'warm requests covering every category and page, including aliases')
        key='/boards?'+urlencode(dict(cat=cat,page=2))
        r=await c.get(key)
        assert '测试榜8' in r.text and '第 2 / 2 页' in r.text
        assert (await c.get(key,headers={'If-None-Match':r.headers['etag']})).status_code==304
        assert (await c.get('/gold?page=2&days=30')).content!=(await c.get('/gold?page=2')).content
        assert (await c.get('/news?page=9999')).status_code==404
        assert (await c.get('/search?q=私人关键词')).headers['cache-control']=='no-store'
        assert (await c.get('/account')).headers['cache-control']=='no-store'
        item=f'/item/weibo/{uid}.html'
        deep=[item,'/trend/人工智能.html',f'/board/weibo?ts={now}',f'/archive/{date}.html?page=2']
        for path in deep:
            assert (await c.get(path)).headers['x-page-cache']=='MISS'
            assert (await c.get(path)).headers['x-page-cache']=='HIT'
            w.public_cache[path]=(time.monotonic()-1,*w.public_cache[path][1:])
        await w.warm_pages()
        for path in deep:
            assert (await c.get(path)).headers['x-page-cache']=='HIT'
        assert w.rows('select * from seen_items where uid=?',uid)
        start,gate=threading.Event(),threading.Event()
        original=w.cache_entry
        def slow(*args):
            start.set()
            assert gate.wait(5)
            return original(*args)
        with w.db:
            w.db.execute("insert into settings values('brand','刷新成功')")
        w.public_cache[key]=(time.monotonic()-1,*w.public_cache[key][1:])
        with patch.object(w,'cache_entry',side_effect=slow) as mock:
            try:
                replies=await asyncio.wait_for(asyncio.gather(*(c.get(key) for _ in range(6))),2)
                assert all(x.headers['x-page-cache']=='STALE' and x.content==r.content for x in replies)
                assert start.is_set() and mock.call_count==1
            finally:
                gate.set()
            await asyncio.gather(*list(w._building.values()))
        assert '刷新成功' in (await c.get(key)).text
        w.clear_caches()
        results=await asyncio.gather(*(c.get(key) for _ in range(8)))
        assert sum(x.headers['x-page-cache']=='MISS' for x in results)==1
        w.public_cache[key]=(time.monotonic()-301,*w.public_cache[key][1:])
        assert (await c.get(key)).headers['x-page-cache']=='MISS'
        gate.clear()
        start.clear()
        with patch.object(w,'cache_entry',side_effect=slow):
            with w.db:
                w.db.execute("update settings set v='旧配置' where k='brand'")
            pending=asyncio.create_task(c.get('/news'))
            try:
                assert await asyncio.to_thread(start.wait,3)
                with w.db:
                    w.db.execute("update settings set v='清理后' where k='brand'")
                w.clear_caches()
            finally:
                gate.set()
            refreshed=await pending
            assert '清理后' in refreshed.text and '旧配置' not in refreshed.text
        missing=w.find('baidu')
        landing='/boards?'+urlencode(dict(cat=missing['cat']))
        assert (await c.get(landing)).status_code==200
        assert 'baidu' in w.public_cache[landing][6]['waiting']
        missing['url']='https://example.com/'
        with patch.object(w,'rss_input',return_value=[dict(title='首次采集结果',url='')]):
            assert (await w.collect(missing))['ok']
        assert landing not in w.public_cache
        assert '首次采集结果' in (await c.get(landing)).text
        w.ops.ttl=0
        w.clear_caches()
        assert (await c.get(key,headers=warm)).status_code==204
        assert (await c.get(key)).headers['cache-control']=='no-store'
        assert not w.public_cache
        print('PASS deep URLs, stale, single flight, expiry, invalidation, private pages and TTL=0')
    w.db.close()


with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(WEB_DB=str(Path(tmp)/'cache.sqlite'),COLLECT='0',ADMIN_PASSWORD='testonly',USE_LOG_FILE='false')
    asyncio.run(check())
