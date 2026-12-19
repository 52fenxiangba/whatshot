"""Regression tests for v0.17.0 independent failed-sources diagnostics, proxy trace, manual retry and global alerts."""
import asyncio
import json
import os
import ssl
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
from whats_hot_api.fetch.errors import FetchUpstreamError


async def check():
    # 1. Error unwrap & classification (including FetchUpstreamError wrapping and secret stripping)
    req = httpx.Request('GET', 'https://user:secret@api.example.cn/hot?token=topsecret')
    resp403 = httpx.Response(403, request=req)
    http_exc = httpx.HTTPStatusError('forbidden', request=req, response=resp403)
    try:
        raise FetchUpstreamError('wrapped') from http_exc
    except FetchUpstreamError as wrapped:
        d = w.ops.classify_error(wrapped)
        assert d['code'] == 'HTTP_403' and d['http_status'] == 403 and d['short'] == 'HTTP 403'
        assert d['target'] == 'https://api.example.cn/hot'
        assert 'secret' not in d['target'] and 'topsecret' not in d['target']

    proxy_err = httpx.ProxyError('socks5://hot:mypass@172.18.0.1:11080 failed')
    dp = w.ops.classify_error(proxy_err)
    assert dp['code'] == 'PROXY_ERROR' and dp['short'] == 'ProxyError' and 'mypass' not in dp['reason']
    assert w.ops.classify_error(TimeoutError())['code'] == 'TIMEOUT'
    assert w.ops.classify_error(ValueError('empty'))['code'] == 'EMPTY_DATA'
    assert w.ops.classify_error(ssl.SSLError('bad cert'))['code'] == 'SSL_ERROR'
    assert w.ops.classify_error(json.JSONDecodeError('err', '{', 0))['code'] == 'PARSE_ERROR'

    # 2. collect() records direct / fallback_cn / cn_proxy trajectories and sanitized target URL
    from whats_hot_api.utils import http_client as core_http

    class DummyData:
        def model_dump(self, mode='json'):
            return {'data': [dict(title='测试恢复热点', desc='', url='')]}

    class DummyRes:
        data = DummyData()

    # 2a. Direct fail without CN proxy configured
    w.ops.cn_proxy = ''
    w.ops.cn_fallback = False
    async def fail_403(req_obj):
        core_http._get_proxy_for_url('https://api.example.cn/v1/list?key=abc')
        raise http_exc
    with patch.object(w.fetch_service, 'fetch', side_effect=fail_403):
        res = await w.collect(w.find('weibo'))
    assert not res['ok'] and res['route'] == 'direct' and res['used_cn'] == 0 and res['code'] == 'HTTP_403'
    diag = w.rows("select * from source_diag where id='weibo'")[0]
    assert diag['route'] == 'direct' and diag['used_cn'] == 0 and diag['code'] == 'HTTP_403' and diag['http_status'] == 403
    assert diag['target'] == 'https://api.example.cn/hot' and 'abc' not in diag['target']

    # 2b. Direct fail -> CN proxy retry also fails (double-stage trace recorded)
    w.ops.cn_proxy = 'socks5://hot:superpass@172.18.0.1:11080'
    w.ops.cn_fallback = True
    w.ops.cn_routed.clear()
    async def fail_both(req_obj):
        p = core_http._get_proxy_for_url('https://zhihu.example.cn/api/hot?k=1')
        if not p:
            raise httpx.ConnectError('foreign blocked')
        raise httpx.ProxyError('proxy refused')
    with patch.object(w.fetch_service, 'fetch', side_effect=fail_both):
        res2 = await w.collect(w.find('zhihu'))
    assert not res2['ok'] and res2['route'] == 'fallback_cn' and res2['used_cn'] == 1 and res2['code'] == 'PROXY_ERROR'
    diag2 = w.rows("select * from source_diag where id='zhihu'")[0]
    assert 'CONNECT_ERROR' in diag2['detail'] and 'PROXY_ERROR' in diag2['detail']
    assert 'superpass' not in diag2['detail']

    # 2c. force_cn=True succeeds and clears failure
    async def ok_on_cn(req_obj):
        p = core_http._get_proxy_for_url('https://zhihu.example.cn/api/hot')
        assert p == 'socks5://hot:superpass@172.18.0.1:11080'
        return DummyRes()
    with patch.object(w.fetch_service, 'fetch', side_effect=ok_on_cn):
        res3 = await w.collect(w.find('zhihu'), force_cn=True)
    assert res3['ok'] and res3['route'] == 'cn_proxy' and res3['used_cn'] == 1

    # Restore zhihu as failed via direct -> CN fallback for UI filter checks
    w.ops.cn_routed.clear()
    with patch.object(w.fetch_service, 'fetch', side_effect=fail_both):
        await w.collect(w.find('zhihu'))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url=w.base, auth=('admin', 'local-test')) as c:
        # 3. Independent /admin?tab=failures page shows codes, Chinese reasons, proxy status and filters
        html = (await c.get('/admin?tab=failures')).text
        assert '采集失败诊断中心' in html
        assert 'HTTP_403' in html and 'PROXY_ERROR' in html
        assert '仅直连' in html and '直连失败 → 国内代理' in html
        assert 'superpass' not in html and 'secret' not in html

        html_cn = (await c.get('/admin?tab=failures&route=cn')).text
        assert '知乎' in html_cn and '微博' not in html_cn.split('class="failList"')[1]

        html_403 = (await c.get('/admin?tab=failures&code=HTTP_403')).text
        assert '微博' in html_403.split('class="failList"')[1] and '知乎' not in html_403.split('class="failList"')[1]

        # 4. Single retry with force_cn=1 and back=failures
        with patch.object(w.fetch_service, 'fetch', side_effect=ok_on_cn):
            r_retry = await c.post('/admin', data=dict(csrf=w.csrf, action='refresh', id='weibo', back='failures', force_cn='1'))
        assert r_retry.status_code == 303 and r_retry.headers['location'] == '/admin?tab=failures'
        assert '重试成功' in w.settings()['retry_status']

        # 5. retry_batch, unpause_all, disable_one
        with w.db:
            w.db.execute('insert or replace into pauses values(?,?)', ('zhihu', int(time.time()) + 3600))
        with patch.object(w, 'collect', new=AsyncMock(return_value={'ok': True})):
            rb = await c.post('/admin', data=dict(csrf=w.csrf, action='retry_batch', ids=json.dumps(['zhihu'])))
            assert rb.status_code == 303 and rb.headers['location'] == '/admin?tab=failures'
            await asyncio.gather(*list(w._bg_tasks), return_exceptions=True)

        with w.db:
            w.db.execute('insert or replace into pauses values(?,?)', ('zhihu', int(time.time()) + 3600))
        up = await c.post('/admin', data=dict(csrf=w.csrf, action='unpause_all'))
        assert up.status_code == 303 and not w.rows('select * from pauses')

        dis = await c.post('/admin', data=dict(csrf=w.csrf, action='disable_one', id='zhihu'))
        assert dis.status_code == 303 and w.db.execute("select enabled from sources where id='zhihu'").fetchone()[0] == 0

        # 6. Severe alert (>= 50 failed and >= 15%) shows global admin notice banner
        now = int(time.time())
        with w.db:
            w.db.execute("update sources set enabled=1, attempt=?, error='TimeoutError' where id in (select id from sources limit 60)", (now,))
        alerts = w.center.alerts_summary()
        assert any('大量渠道采集失败' in a for a in alerts), alerts
        ov_html = (await c.get('/admin?tab=overview')).text
        assert '异常通知' in ov_html and '大量渠道采集失败' in ov_html

    print('PASS v0.17.0 failures diagnostics, error unwrap, proxy trace, manual/batch retry, unpause and severe alerts')


if __name__ == '__main__':
    asyncio.run(check())
