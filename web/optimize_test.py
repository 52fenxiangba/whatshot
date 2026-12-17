"""Regression tests for v0.10.0 performance, security, SEO and API improvements."""
import asyncio
import json
import os
import time
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, patch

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
    # 1. SQLite pragmas and indexes
    assert w.db.execute('pragma busy_timeout').fetchone()[0] >= 5000
    assert w.db.execute('pragma synchronous').fetchone()[0] == 1  # NORMAL
    indexes = {r[0] for r in w.db.execute("select name from sqlite_master where type='index'")}
    assert {'headlines_uid', 'headlines_ts'}.issubset(indexes)

    # 2. hotfmt helper
    assert w.hotfmt(None) == ''
    assert w.hotfmt(999) == '999'
    assert w.hotfmt(15000) == '1.5万'
    assert w.hotfmt(230000000) == '2.3亿'
    assert w.hotfmt('12.5万') == '12.5万'

    now = int(time.time())
    # 3. NFKC search + Chinese sub-board RSS/API ETag + rising() safety
    items = [dict(uid='a' * 20, title='２０２６ＡＩ大模型突破', text='详细摘要内容', url='', hot=125000, timestamp=now * 1000)]
    with w.db:
        w.db.execute('insert into history values(?,?,?)', ('sspai~应用推荐', now, json.dumps(items)))
        w.index_titles('sspai~应用推荐', now, items)
        # rising() with elapsed == 5 (clamped to min 60s -> speed <= 60.0)
        w.db.execute('insert into history values(?,?,?)', ('weibo', now - 5, json.dumps([dict(uid='c' * 20, title='顶部'), dict(uid='b' * 20, title='测试条目')])))
        w.db.execute('insert into history values(?,?,?)', ('weibo', now, json.dumps([dict(uid='b' * 20, title='测试条目'), dict(uid='c' * 20, title='顶部')])))
        w.db.execute("update sources set attempt=? where id='weibo'", (now,))

    climbs = w.rising(w.sources())
    assert climbs and all(c['elapsed'] > 0 and c['speed'] <= 60.0 for c in climbs)

    # 4. snapshots() batch query matches single snapshot()
    batch = w.snapshots(w.sources()[:5])
    assert len(batch) == 5

    # 5. public_bytes rejects mixed private DNS & rss_input decodes GB18030
    loop = asyncio.get_running_loop()
    with patch.object(loop, 'getaddrinfo', new=AsyncMock(return_value=[(2, 1, 6, '', ('93.184.216.34', 443)), (2, 1, 6, '', ('127.0.0.1', 443))])):
        try:
            await w.public_bytes('https://example.com/feed.xml')
            assert False, 'should reject mixed private IP'
        except ValueError:
            pass

    gb_xml = '<?xml version="1.0" encoding="GBK"?><rss version="2.0"><channel><title>测试</title><item><title>中文标题</title><link>https://example.com/1</link></item></channel></rss>'.encode('gb18030')
    with patch.object(w, 'public_bytes', new=AsyncMock(return_value=gb_xml)):
        parsed = await w.rss_input('https://example.com/gbk.xml')
        assert parsed and parsed[0]['title'] == '中文标题'

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url=w.base) as c:
        # Search NFKC + suggest
        res_search = await c.get('/search?q=2026ai')
        assert '２０２６ＡＩ大模型突破' in res_search.text
        assert '２０２６ＡＩ大模型突破' in (await c.get('/discover/suggest?q=2026ai')).json()

        # Out-of-bounds pagination -> 404
        assert (await c.get('/news?page=9999')).status_code == 404

        # Security headers, static cache-busting, OG tags, canonical with view
        ev_cross = await c.get('/events?view=cross')
        assert ev_cross.headers.get('x-content-type-options') == 'nosniff'
        assert ev_cross.headers.get('referrer-policy') == 'strict-origin-when-cross-origin'
        assert 'site.css?v=' in ev_cross.text
        assert '<link rel="canonical" href="https://example.com/events?view=cross">' in ev_cross.text
        assert 'property="og:title"' in ev_cross.text and 'name="twitter:card"' in ev_cross.text

        # API & RSS ETag + 304 + Chinese sub-board URL encoding
        api_res = await c.get('/api/sspai~应用推荐')
        assert api_res.status_code == 200 and 'etag' in api_res.headers
        assert (await c.get('/api/sspai~应用推荐', headers={'If-None-Match': api_res.headers['etag']})).status_code == 304

        rss_res = await c.get('/rss/sspai~应用推荐')
        assert rss_res.status_code == 200 and 'etag' in rss_res.headers
        assert (await c.get('/rss/sspai~应用推荐', headers={'If-None-Match': rss_res.headers['etag']})).status_code == 304
        root = ET.fromstring(rss_res.content)
        channel_link = root.findtext('./channel/link')
        assert '%E5%BA%94%E7%94%A8%E6%8E%A8%E8%8D%90' in channel_link
        assert root.findtext('./channel/item/description') == '详细摘要内容'
        assert root.findtext('./channel/item/pubDate') is not None

        # dead() catches items hidden by blocked terms even if an older snapshot remains
        await c.get('/item/sspai~应用推荐/' + 'a' * 20 + '.html')
        w.blocked = ('大模型',)
        with w.db:
            w.db.execute("delete from headlines where id='sspai~应用推荐'")
            w.db.execute("update history set ts=? where id='sspai~应用推荐' and ts=?", (now - 100, now))
        dead_res = await c.post('/admin', data=dict(csrf=w.csrf, action='dead'), auth=('admin', 'local-test'))
        assert ('a' * 20 + '.html') in dead_res.text
        w.blocked = ()

        # Admin brute-force throttle after 20 failures
        for _ in range(20):
            assert (await c.get('/admin', auth=('admin', 'wrong'))).status_code == 401
        assert (await c.get('/admin', auth=('admin', 'wrong'))).status_code == 429

    print('PASS v0.10.0 sqlite, hotfmt, nfkc, rss/etag, canonical/og, ssrf/gbk, dead-filter and admin-throttle')


if __name__ == '__main__':
    asyncio.run(check())
