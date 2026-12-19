"""Regression tests for v0.12.0 digest, aggregated RSS/API, MCP, cloud sync, private RSS, keyword trend, dedup, JSON source and admin tabs."""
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
    now = int(time.time())
    wb_entries = [
        dict(uid='a' * 20, title='人工智能芯片新突破', text='芯片进展', url='', hot=90000),
        dict(uid='b' * 20, title='黄金价格继续走高', text='金价走势', url='', hot=50000),
    ]
    zh_entries = [
        dict(uid='c' * 20, title='人工智能芯片技术解析', text='深度分析', url='', hot=70000),
    ]
    gold_entries = [
        dict(uid='g' * 20, title='足金饰品', sellPrice=780.5, url=''),
    ]
    with w.db:
        w.db.execute('insert into history values(?,?,?)', ('weibo', now, json.dumps(wb_entries)))
        w.index_titles('weibo', now, wb_entries)
        w.db.execute('insert into history values(?,?,?)', ('zhihu', now, json.dumps(zh_entries)))
        w.index_titles('zhihu', now, zh_entries)
        w.db.execute('insert into history values(?,?,?)', ('china-gold', now, json.dumps(gold_entries)))
        w.index_titles('china-gold', now, gold_entries)
        w.db.execute("update sources set attempt=? where id in ('weibo','zhihu','china-gold')", (now,))

    # 1. History snapshot content-hash deduplication within 6h
    s_weibo = w.find('weibo')
    before_count = w.db.execute("select count(*) from history where id='weibo'").fetchone()[0]
    with patch.object(w, 'fetch_service') as fs:
        class DummyData:
            def model_dump(self, mode='json'):
                return {'data': [dict(title='人工智能芯片新突破', desc='芯片进展', url='', hot=90000), dict(title='黄金价格继续走高', desc='金价走势', url='', hot=50000)]}
        class DummyRes:
            data = DummyData()
        # First collect inserts (since uid differs with empty url? actually same formula -> same uid -> deduped!)
        fs.fetch = AsyncMock(return_value=DummyRes())
        # Seed exact uid match first
        exact_uid = w.hashlib.sha256(('weibo||人工智能芯片新突破').encode()).hexdigest()[:20]
        exact_uid2 = w.hashlib.sha256(('weibo||黄金价格继续走高').encode()).hexdigest()[:20]
        with w.db:
            w.db.execute('delete from history where id=?', ('weibo',))
            w.db.execute('insert into history values(?,?,?)', ('weibo', now - 10, json.dumps([dict(uid=exact_uid, title='人工智能芯片新突破', hot=90000), dict(uid=exact_uid2, title='黄金价格继续走高', hot=50000)])))
        await w.collect(s_weibo)
        after_count = w.db.execute("select count(*) from history where id='weibo'").fetchone()[0]
        assert after_count == 1 and int(w.settings().get('dedup_saved', 0)) >= 1

    # 2. Custom JSON API source parsing & SSRF protection
    try:
        w.parse_json_spec('json|http://example.com/a|data|title|url')
        assert False, 'should reject non-https'
    except ValueError:
        pass
    spec = 'json|https://api.example.com/hot|data.items|title|link'
    payload = json.dumps({'data': {'items': [{'title': 'JSON 测试热点', 'link': 'https://example.com/j1', 'hot': 123}]}}).encode()
    with patch.object(w, 'public_bytes', new=AsyncMock(return_value=payload)):
        parsed_json = await w.json_input(spec)
        assert len(parsed_json) == 1 and parsed_json[0]['title'] == 'JSON 测试热点'

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url=w.base) as c:
        # 3. Daily digest (/digest, /digest/{day}.html, /digest/{day}.md, sitemap)
        d_res = await c.get('/digest')
        assert d_res.status_code == 200 and '每日热点简报' in d_res.text
        today = w.digest.list_days()[0]
        assert (await c.get(f'/digest/{today}.html')).status_code == 200
        md_res = await c.get(f'/digest/{today}.md')
        assert md_res.status_code == 200 and '跨平台热点' in md_res.text
        assert f'/digest/{today}.html' in (await c.get('/sitemap/boards.xml')).text

        # 4. Aggregated RSS (/rss/events, /rss/rising, /rss/ai, /rss/gold) + ETag 304
        for kind in ('events', 'rising', 'ai', 'gold'):
            r = await c.get(f'/rss/{kind}')
            assert r.status_code == 200 and 'etag' in r.headers
            ET.fromstring(r.content)
            assert (await c.get(f'/rss/{kind}', headers={'If-None-Match': r.headers['etag']})).status_code == 304

        # 5. Aggregated JSON API (/api/v1/*) + API_KEY auth + ETag 304
        for ep in ('/api/v1/events', '/api/v1/rising', '/api/v1/gold', '/api/v1/search?q=芯片', '/api/v1/topics', '/api/v1/digest'):
            r = await c.get(ep)
            assert r.status_code == 200 and 'etag' in r.headers
            assert (await c.get(ep, headers={'If-None-Match': r.headers['etag']})).status_code == 304
        with patch.dict(os.environ, API_KEY='secret-key-1'):
            assert (await c.get('/api/v1/events')).status_code == 401
            assert (await c.get('/api/v1/events', headers={'X-API-Key': 'secret-key-1'})).status_code == 200

        # 6. Built-in MCP endpoint (POST /mcp)
        init_res = await c.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
        assert init_res.status_code == 200 and init_res.json()['result']['serverInfo']['name'] == 'whatshot-web'
        tools_res = await c.post('/mcp', json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        assert len(tools_res.json()['result']['tools']) == 5
        call_res = await c.post('/mcp', json={'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'search_hot', 'arguments': {'q': '芯片'}}})
        assert '人工智能芯片' in call_res.json()['result']['content'][0]['text']

        # 7. Keyword 30-day trend page (/trend/{word}.html)
        t_res = await c.get('/trend/芯片.html')
        assert t_res.status_code == 200 and '30 天全站热度趋势' in t_res.text and '人工智能芯片' in t_res.text

        # 8. Cloud layout sync + private user RSS (/rss/u/{token})
        csrf_tok = (await c.get('/account/state')).json()['csrf']
        await c.post('/account', data=dict(action='register', name='v12user', password='test-password-123', csrf=csrf_tok))
        csrf_tok = (await c.get('/account/state')).json()['csrf']
        await c.post('/account', data=dict(action='follow', id='weibo', add='1', csrf=csrf_tok))
        layout_json = json.dumps({'order': ['gold', 'events'], 'hidden': ['links'], 'picked': [{'id': 'weibo', 'name': '微博'}]})
        assert (await c.post('/account', data=dict(action='sync_layout', layout=layout_json, csrf=csrf_tok))).status_code == 200
        st = (await c.get('/account/state')).json()
        assert st['layout']['order'] == ['gold', 'events'] and st['layout']['picked'][0]['id'] == 'weibo'

        assert (await c.post('/account', data=dict(action='rss_token', csrf=csrf_tok))).status_code == 303
        token_row = w.db.execute('select rss_token from member_prefs').fetchone()
        assert token_row and token_row[0]
        u_rss = await c.get('/rss/u/' + token_row[0])
        assert u_rss.status_code == 200 and '人工智能芯片新突破' in u_rss.text
        ET.fromstring(u_rss.content)
        # Ensure private RSS token is never logged to crawler_log
        await c.get('/rss/u/' + token_row[0], headers={'User-Agent': 'Googlebot'})
        assert not w.rows("select * from crawler_log where path like '/rss/u/%'")
        assert (await c.post('/account', data=dict(action='revoke_rss', csrf=csrf_tok))).status_code == 303
        assert (await c.get('/rss/u/' + token_row[0])).status_code == 404

        # 9. Admin 16 independent tabs, transfer count, JSON source creation, preset, gen_digest & push_digest
        c.auth = ('admin', 'local-test')
        for t in w.ADMIN_TABS:
            r_tab = await c.get(f'/admin?tab={t}')
            assert r_tab.status_code == 200, t
            assert f'href="/admin?tab={t}" aria-current="page"' in r_tab.text, t
        tr_text = (await c.get('/admin?tab=transfer')).text
        assert '导出 0 个榜单' not in tr_text and f'导出 {len(w.routes)} 个榜单' in tr_text
        assert (await c.get('/developers')).text.count('/mcp') >= 1
        assert (await c.post('/admin', data=dict(csrf=w.csrf, source_type='json', name='测试JSON', section='boards', cat='科技', pos=5, enabled='on', url='https://api.example.com/hot', json_path='data.items', json_title='title', json_url='link'))).status_code == 303
        assert any(s['id'].startswith('json-') for s in w.sources(True))
        r_pre = await c.post('/admin', data=dict(csrf=w.csrf, action='preset', confirm='yes', mode='featured'))
        assert r_pre.status_code == 303 and r_pre.headers['location'] == '/admin?tab=sources'
        assert (await c.post('/admin', data=dict(csrf=w.csrf, action='preset', confirm='yes', mode='all'))).status_code == 303
        r_gd = await c.post('/admin', data=dict(csrf=w.csrf, action='gen_digest'))
        assert r_gd.status_code == 303 and r_gd.headers['location'] == '/admin?tab=content'
        with patch.dict(os.environ, ALERT_WEBHOOK_URL='https://hook.example.com/digest'), \
             patch.object(w, 'public_post_json', new=AsyncMock(return_value=200)) as dp:
            assert (await c.post('/admin', data=dict(csrf=w.csrf, action='push_digest'))).status_code == 303
            assert dp.await_count == 1

        # 10. Admin UI AI config + secret protection + probe + gen_digest_ai + clear
        ai_form = dict(csrf=w.csrf, action='content', quota=5, blocked='', friends='',
                       ai_base_url='https://api.example.com/v1/chat/completions',
                       ai_model='demo-m', ai_api_key='ui-secret-999')
        assert (await c.post('/admin', data=ai_form)).status_code == 303
        assert w.settings()['ai_base_url'] == 'https://api.example.com/v1'
        content_html = (await c.get('/admin?tab=content')).text
        assert 'ui-secret-999' not in content_html and 'AI_API_KEY · 已配置' in content_html
        # Blank ai_api_key keeps existing secret
        assert (await c.post('/admin', data=dict(ai_form, ai_api_key=''))).status_code == 303
        assert w.content.ai_config(w.settings()) == ('https://api.example.com/v1', 'ui-secret-999', 'demo-m')
        with patch.object(w.ops.httpx.AsyncClient, 'get', new=AsyncMock(return_value=httpx.Response(200, request=httpx.Request('GET', 'https://api.example.com/v1/models')))):
            r_pa = await c.post('/admin', data=dict(csrf=w.csrf, action='probe', target='ai', back='content'))
            assert r_pa.status_code == 303 and r_pa.headers['location'] == '/admin?tab=content'
        with patch.object(w.content, 'analyze', new=AsyncMock(return_value='后台UI配置AI摘要')) as an:
            assert (await c.post('/admin', data=dict(csrf=w.csrf, action='gen_digest_ai'))).status_code == 303
            assert an.await_count == 1
        assert (await c.post('/admin', data=dict(ai_form, ai_api_key='', clear_ai_key='1'))).status_code == 303
        assert not w.settings().get('ai_api_key')

        # 11. Foreign IP direct-fail auto-fallback to CN proxy (with empty cn_domains) + probe
        proxy_form = dict(csrf=w.csrf, action='settings', interval='600', proxy='{}', ad='', link='',
                          cn_proxy='http://cn-fallback.test:8080', cn_domains='', cn_fallback='on')
        assert (await c.post('/admin', data=proxy_form)).status_code == 303
        assert w.ops.cn_fallback and w.ops.cn_proxy == 'http://cn-fallback.test:8080'

        from whats_hot_api.utils import http_client as core_http
        seen_proxies = []
        class DummyData2:
            def model_dump(self, mode='json'):
                return {'data': [dict(title='国内代理兜底采集成功', desc='', url='')]}
        class DummyRes2:
            data = DummyData2()
        async def fake_fetch(req):
            p = core_http._get_proxy_for_url('https://example.cn/api')
            seen_proxies.append(p)
            if p is None:
                raise httpx.ConnectError('foreign timeout')
            return DummyRes2()
        with patch.object(w.fetch_service, 'fetch', side_effect=fake_fetch):
            await w.collect(w.find('zhihu'))
        assert seen_proxies == [None, 'http://cn-fallback.test:8080']
        assert w.ops.should_use_cn('zhihu')

        with patch.object(w.ops.httpx.AsyncClient, 'head', new=AsyncMock(return_value=httpx.Response(200, request=httpx.Request('HEAD', 'https://www.baidu.com')))):
            r_cn = await c.post('/admin', data=dict(csrf=w.csrf, action='probe', target='cn_proxy', back='collector'))
            assert r_cn.status_code == 303 and r_cn.headers['location'] == '/admin?tab=collector'
            assert '连通正常' in w.settings()['probe_status']

        # 12. Structured CN proxy UI (no domain inputs, password protection, host-change reset, custom RSS fallback)
        col_html = (await c.get('/admin?tab=collector')).text
        assert '启用国内代理' in col_html
        for field in ('name="cn_scheme"', 'name="cn_host"', 'name="cn_port"', 'name="cn_user"', 'name="cn_pass"'):
            assert field in col_html, field
        for removed in ('name="cn_domains"', 'name="intl_domains"', 'name="intl_proxy"', 'name="proxy"'):
            assert removed not in col_html, removed

        base_p = dict(csrf=w.csrf, action='settings', interval='600', ad='', link='',
                      cn_fallback='on', cn_scheme='socks5', cn_host='172.19.0.1', cn_port='11080',
                      cn_user='aizixun', cn_pass='sec@pass#1')
        assert (await c.post('/admin', data=base_p)).status_code == 303
        assert w.ops.cn_proxy == 'socks5://aizixun:sec%40pass%231@172.19.0.1:11080' and w.ops.cn_fallback is True
        col_html2 = (await c.get('/admin?tab=collector')).text
        assert 'sec@pass#1' not in col_html2 and 'sec%40pass%231' not in col_html2 and '留空保留原密码' in col_html2

        # Blank password with same endpoint keeps original password
        assert (await c.post('/admin', data=dict(base_p, cn_pass=''))).status_code == 303
        assert w.ops.cn_proxy == 'socks5://aizixun:sec%40pass%231@172.19.0.1:11080'

        # Changing host with blank password clears stored password
        assert (await c.post('/admin', data=dict(base_p, cn_host='172.19.0.2', cn_pass=''))).status_code == 303
        assert w.ops.cn_proxy == 'socks5://aizixun@172.19.0.2:11080' and not w.settings().get('cn_pass')

        # Clearing user with blank password removes auth
        assert (await c.post('/admin', data=dict(base_p, cn_host='172.19.0.2', cn_user='', cn_pass=''))).status_code == 303
        assert w.ops.cn_proxy == 'socks5://172.19.0.2:11080'

        # Validation: bad port and password without user
        assert (await c.post('/admin', data=dict(base_p, cn_port='70000'))).status_code == 400
        assert (await c.post('/admin', data=dict(base_p, cn_user='', cn_pass='onlypass'))).status_code == 400

        # Custom RSS source falls back to CN proxy on direct connect failure
        rss_id = 'rss-00000000cafe'
        with w.db:
            w.db.execute("insert or replace into sources(id,name,section,cat,pos,enabled,url) values(?,?,'boards','测试',9,1,?)",
                         (rss_id, '测试RSS代理兜底', 'https://rss.example.cn/feed.xml'))
        seen_rss_proxies = []
        async def fake_rss_input(url, proxy=''):
            seen_rss_proxies.append(proxy)
            if not proxy:
                raise httpx.ConnectError('foreign timeout')
            return [dict(title='RSS代理兜底成功', url='https://rss.example.cn/1', desc='')]
        with patch.object(w, 'rss_input', side_effect=fake_rss_input):
            await w.collect(w.find(rss_id))
        assert seen_rss_proxies == ['', 'socks5://172.19.0.2:11080']
        assert w.ops.should_use_cn(rss_id)

        # Disable and clear proxy
        clear_p = dict(csrf=w.csrf, action='settings', interval='600', ad='', link='',
                       cn_scheme='socks5', cn_host='', cn_port='', cn_user='', cn_pass='')
        assert (await c.post('/admin', data=clear_p)).status_code == 303
        assert not w.ops.cn_fallback and not w.ops.cn_proxy

    print('PASS v0.12.0 digest, agg-RSS/API, MCP, cloud-sync, private-RSS, trend, dedup, json-source and admin-tabs')


if __name__ == '__main__':
    asyncio.run(check())
