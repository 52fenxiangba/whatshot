"""Regression tests for v0.15.0 multi-layer caching, ETag 304, static immutable headers and non-blocking collection."""
import asyncio
import json
import os
import time
from unittest.mock import patch

import httpx

os.environ.update(
    WEB_DB=':memory:',
    SITE_URL='https://example.com',
    COLLECT='0',
    ADMIN_PASSWORD='local-test',
    USE_LOG_FILE='false',
)
from web import main as w


async def check():
    now = int(time.time())
    wb_items = [
        dict(uid='a' * 20, title='芯片产业重大突破', text='热点内容', url='', hot=90000),
        dict(uid='b' * 20, title='城市科技大会开幕', text='科技资讯', url='', hot=50000),
    ]
    zh_items = [
        dict(uid='c' * 20, title='芯片产业深度解读', text='跨平台分析', url='', hot=70000),
    ]
    gold_items = [
        dict(uid='g' * 20, title='足金饰品', sellPrice=790.0, url=''),
    ]
    with w.db:
        w.db.execute('insert into history values(?,?,?)', ('weibo', now - 120, json.dumps(wb_items[::-1])))
        w.db.execute('insert into history values(?,?,?)', ('weibo', now, json.dumps(wb_items)))
        w.index_titles('weibo', now, wb_items)
        w.db.execute('insert into history values(?,?,?)', ('zhihu', now, json.dumps(zh_items)))
        w.index_titles('zhihu', now, zh_items)
        w.db.execute('insert into history values(?,?,?)', ('china-gold', now, json.dumps(gold_items)))
        w.index_titles('china-gold', now, gold_items)
        w.db.execute("update sources set attempt=? where id in ('weibo','zhihu','china-gold')", (now,))

    # 1. Default TTL is 60s and max TTL is 1800s
    assert w.ops.ttl == 60

    # 2. _mem_cache does not thrash when background polling updates sources.attempt
    w.clear_caches()
    calls = 0

    def builder():
        nonlocal calls
        calls += 1
        return {'calls': calls}

    assert w.cached('stable_key', builder) == {'calls': 1}
    with w.db:
        w.db.execute("update sources set attempt=? where id='weibo'", (now + 5,))
    assert w.cached('stable_key', builder) == {'calls': 1}
    assert calls == 1

    # 3. 6h dedup hit skips rewriting headlines when headlines already exist
    uid1 = w.hashlib.sha256(('weibo||芯片产业重大突破').encode()).hexdigest()[:20]
    uid2 = w.hashlib.sha256(('weibo||城市科技大会开幕').encode()).hexdigest()[:20]
    with w.db:
        w.db.execute('delete from history where id=?', ('weibo',))
        w.db.execute('delete from headlines where id=?', ('weibo',))
        dedup_items = [dict(uid=uid1, title='芯片产业重大突破', hot=90000), dict(uid=uid2, title='城市科技大会开幕', hot=50000)]
        w.db.execute('insert into history values(?,?,?)', ('weibo', now - 10, json.dumps(dedup_items)))
        w.index_titles('weibo', now - 10, dedup_items)

    class DummyData:
        def model_dump(self, mode='json'):
            return {'data': [dict(title='芯片产业重大突破', desc='', url='', hot=90000), dict(title='城市科技大会开幕', desc='', url='', hot=50000)]}

    class DummyRes:
        data = DummyData()

    async def fake_fetch(req):
        return DummyRes()

    with patch.object(w.fetch_service, 'fetch', side_effect=fake_fetch):
        await w.collect(w.find('weibo'))
    hl_ts = w.db.execute("select ts from headlines where id='weibo' and rank=1").fetchone()[0]
    assert hl_ts == now - 10

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url=w.base) as c:
        # 4. Full-site public HTML cache + ETag 304 across all public routes
        w.clear_caches()
        w.ops.hits = w.ops.misses = 0
        topic_word = next(iter(w.seo.terms()))
        paths = [
            '/',
            '/events?view=cross',
            '/events?view=rising',
            '/news?page=1',
            '/gold?days=30',
            '/board/weibo',
            f'/board/weibo?ts={now - 10}',
            f'/item/weibo/{uid1}.html',
            '/topics',
            f'/topic/{topic_word}.html',
            '/archive',
            '/digest',
            '/trend/芯片.html',
            '/developers',
        ]
        for idx, p in enumerate(paths, 1):
            r1 = await c.get(p)
            assert r1.status_code == 200, (p, r1.status_code)
            assert 'etag' in r1.headers, p
            assert 'public, max-age=' in r1.headers.get('cache-control', ''), (p, r1.headers)
            r2 = await c.get(p)
            assert r2.status_code == 200 and r2.content == r1.content, p
            r304 = await c.get(p, headers={'If-None-Match': r1.headers['etag']})
            assert r304.status_code == 304, p
        assert w.ops.misses == len(paths) and w.ops.hits == len(paths) * 2

        # 5. Private routes keep no-store
        c.auth = ('admin', 'local-test')
        for p in ('/admin', '/account', '/search?q=芯片'):
            r = await c.get(p)
            assert r.status_code == 200, p
            assert 'no-store' in r.headers.get('cache-control', ''), (p, r.headers)
        for p in ('/saved','/search'):
            r=await c.get(p)
            assert r.headers['cache-control']=='private, max-age=30'
            assert 'set-cookie' not in r.headers
        def views():
            return w.db.execute('select sum(n) from views').fetchone()[0]
        before=views()
        warm={'X-Whatshot-Preload':'1'}
        assert (await c.get('/board/weibo',headers=warm)).status_code==200
        assert (await c.get('/news',headers=warm)).status_code==200
        assert views()==before
        assert (await c.post('/local-view',headers={'X-Whatshot-Path':'/board/weibo'})).status_code==204
        assert views()==before+1
        assert (await c.post('/local-view',headers={'X-Whatshot-Path':'/admin'})).status_code==400

        # 6. Static asset cache headers
        css = await c.get(f"/static/site.css?v={w.assets['site.css']}")
        assert css.status_code == 200 and 'immutable' in css.headers.get('cache-control', '')
        svg = await c.get('/static/fire.svg')
        assert svg.status_code == 200 and 'max-age=3600' in svg.headers.get('cache-control', '')

        # 7. Uncollected board never blocks request when center.collecting() is True
        started_bg = asyncio.Event()
        async def slow_collect(s):
            started_bg.set()
            await asyncio.sleep(5)

        with patch.dict(os.environ, COLLECT='1'), \
             patch.object(w.center, 'collecting', return_value=True), \
             patch.object(w, 'collect', side_effect=slow_collect):
            assert (await c.get('/board/baidu',headers=warm)).status_code==204
            await asyncio.sleep(0)
            assert not started_bg.is_set()
            t0 = time.monotonic()
            r_uncollected = await c.get('/board/baidu')
            elapsed = time.monotonic() - t0
            assert r_uncollected.status_code == 200 and elapsed < 0.8
            await asyncio.sleep(0.05)
            assert started_bg.is_set()
        for task in list(w._bg_tasks):
            task.cancel()
        await asyncio.gather(*list(w._bg_tasks), return_exceptions=True)

        # 8. Runtime TTL accepts up to 1800 and rejects 1801; dashboard displays hit rate & counts
        assert (await c.post('/admin', data=dict(csrf=w.csrf, action='runtime', concurrency='4', ttl='1801', missing=''))).status_code == 400
        assert (await c.post('/admin', data=dict(csrf=w.csrf, action='runtime', concurrency='4', ttl='1800', missing=''))).status_code == 303
        assert w.ops.ttl == 1800
        rt_html = (await c.get('/admin?tab=runtime')).text
        assert '命中率' in rt_html and '已缓存页面' in rt_html and '内存聚合缓存' in rt_html

    print('PASS v0.15.0 full-site cache, ETag 304, static immutable, non-blocking board and runtime TTL')


if __name__ == '__main__':
    asyncio.run(check())
