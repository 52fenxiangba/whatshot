"""Regression tests for v0.11.0 search, caching, clustering, probes and alert delivery."""
import asyncio
import json
import os
import time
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
    now = int(time.time())
    entries = [
        dict(uid='a' * 20, title='OpenAI 正式宣布开源新一代模型', text='开源模型摘要', url='', hot=50000),
        dict(uid='b' * 20, title='小米SU7降价', text='汽车降价', url='', hot=30000),
    ]
    zhihu_entries = [
        dict(uid='c' * 20, title='突发：小米SU7降价引发全网热议', text='跨平台报道', url='', hot=40000),
        dict(uid='d' * 20, title='小米SU8正式发布', text='不同数字不应合并', url='', hot=20000),
    ]
    with w.db:
        w.db.execute('insert into history values(?,?,?)', ('weibo', now, json.dumps(entries)))
        w.index_titles('weibo', now, entries)
        w.db.execute('insert into history values(?,?,?)', ('zhihu', now, json.dumps(zhihu_entries)))
        w.index_titles('zhihu', now, zhihu_entries)
        w.db.execute("update sources set attempt=? where id in ('weibo','zhihu')", (now,))

    # 1. short_error strips sensitive details and preserves HTTP status
    req = httpx.Request('GET', 'https://secret:pass@example.com/feed')
    resp = httpx.Response(403, request=req)
    assert w.short_error(httpx.HTTPStatusError('forbidden', request=req, response=resp)) == 'HTTP 403'
    assert w.short_error(httpx.ProxyError('proxy secret@1.2.3.4 failed', request=req)) == 'ProxyError'
    assert w.short_error(TimeoutError()) == 'TimeoutError'

    # 2. events() noise removal + short-title subset clustering + number isolation
    cross = w.events(w.sources(), False, cross=True)
    assert any('小米SU7' in e['title'] and len(e['platforms']) == 2 for e in cross)
    assert not any('小米SU8' in e['title'] and len(e['platforms']) >= 2 for e in cross)

    # 3. cached() hits, resists attempt thrashing, and invalidates on enabled/clear_caches
    calls = 0
    def sample_builder():
        nonlocal calls
        calls += 1
        return {'v': calls}
    assert w.cached('test_key', sample_builder) == {'v': 1}
    assert w.cached('test_key', sample_builder) == {'v': 1}
    assert calls == 1
    with w.db:
        w.db.execute("update sources set attempt=? where id='weibo'", (now + 1,))
    assert w.cached('test_key', sample_builder) == {'v': 1}
    assert calls == 1
    with w.db:
        w.db.execute("update sources set enabled=0 where id='sspai'")
    assert w.cached('test_key', sample_builder) == {'v': 2}
    with w.db:
        w.db.execute("update sources set enabled=1 where id='sspai'")
    w.clear_caches()
    assert w.cached('test_key', sample_builder) == {'v': 3}
    assert calls == 3

    # Warm seo.terms, seo.related, search_tools.collections caches
    assert isinstance(w.seo.terms(), dict)
    assert isinstance(w.seo.related(entries[0]), list)
    assert isinstance(w.search_tools.collections(), dict)

    # 4. Multi-term search + XSS-safe highlight + manifest.json
    assert '<mark>OpenAI</mark>' in str(w.highlight('OpenAI 模型', 'openai'))
    xss_hl = str(w.highlight('<script>alert(1)</script>', 'script'))
    assert '<script>' not in xss_hl and '&lt;<mark>script</mark>&gt;' in xss_hl

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url=w.base) as c:
        s_res = await c.get('/search?q=openai 开源')
        assert '<mark>OpenAI</mark>' in s_res.text and '<mark>开源</mark>' in s_res.text
        assert 'OpenAI 正式宣布开源新一代模型' in (await c.get('/discover/suggest?q=openai 开源')).json()

        manifest = await c.get('/static/manifest.json')
        assert manifest.status_code == 200 and manifest.json()['display'] == 'standalone'
        assert 'manifest.json' in (await c.get('/')).text

        # 5. Admin probe (AI, SMTP, Webhook, invalid) + ai_now + del_insight
        c.auth = ('admin', 'local-test')
        assert (await c.post('/admin', data=dict(csrf=w.csrf, action='probe', target='bad'))).status_code == 400

        with patch.dict(os.environ, AI_BASE_URL='https://api.example.com/v1', AI_API_KEY='k', AI_MODEL='m',
                        ALERT_WEBHOOK_URL='https://hook.example.com/notify'):
            with patch.object(w.ops.httpx.AsyncClient, 'get', new=AsyncMock(return_value=httpx.Response(200, request=httpx.Request('GET', 'https://api.example.com/v1/models')))):
                assert (await c.post('/admin', data=dict(csrf=w.csrf, action='probe', target='ai'))).status_code == 303
                assert 'HTTP 200' in w.settings()['probe_status']

            with patch.object(w, 'public_post_json', new=AsyncMock(return_value=200)) as hook_post:
                assert (await c.post('/admin', data=dict(csrf=w.csrf, action='probe', target='webhook'))).status_code == 303
                assert hook_post.await_count == 1
                assert 'HTTP 200' in w.settings()['probe_status']

            # Manual AI trigger and delete insight
            with patch.object(w.content, 'analyze', new=AsyncMock(return_value='手动测试解读')), \
                 patch.object(w, 'clear_caches') as _:
                with w.db:
                    w.db.execute("insert or replace into settings values('quota','5')")
                assert (await c.post('/admin', data=dict(csrf=w.csrf, action='ai_now'))).status_code == 303
                row = w.db.execute('select uid,body from insights').fetchone()
                assert row and row['body'] == '手动测试解读'
                assert (await c.post('/admin', data=dict(csrf=w.csrf, action='del_insight', uid=row['uid']))).status_code == 303
                assert not w.db.execute('select 1 from insights').fetchone()

        with patch.object(w.members, 'email_ready', return_value=True), \
             patch.object(w.ops, '_smtp_ping') as smtp_ping:
            assert (await c.post('/admin', data=dict(csrf=w.csrf, action='probe', target='smtp'))).status_code == 303
            assert smtp_ping.call_count == 1
            assert '成功' in w.settings()['probe_status']

    # 6. Ops alert delivery + 6h deduplication
    with w.db:
        w.db.execute('insert into pauses values(?,?)', ('weibo', now + 3600))
    with patch.dict(os.environ, ALERT_WEBHOOK_URL='https://hook.example.com/alert', ALERT_EMAIL='ops@example.com'), \
         patch.object(w, 'public_post_json', new=AsyncMock(return_value=200)) as wh, \
         patch.object(w.members, 'email_ready', return_value=True), \
         patch.object(w.members, 'send') as mail_send:
        await w.center.notify_alerts()
        await w.center.notify_alerts()  # deduplicated within 6h
        assert wh.await_count == 1 and mail_send.call_count == 1
        assert '已发送运维告警' in w.settings()['alert_status']

    print('PASS v0.11.0 multi-term search, highlight, cache, clustering, short_error, probes, ai_now and alerts')


if __name__ == '__main__':
    asyncio.run(check())
