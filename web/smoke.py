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
        item='/item/'+s['id']+'/'+b['entries'][0]['uid']
        assert '20, 1]' in (await c.get(item)).text
        assert '42, 1]' in (await c.get(item)).text
        assert (await c.get('/api/'+s['id'])).json()['data'][0]['hot']==42
        for path in ['/rss/'+s['id'],'/sitemap.xml']:
            ET.fromstring((await c.get(path)).content)
        for k in [*w.nav,'admin','saved','ai-timeline','search','board/'+s['id']]:
            assert (await c.get('/'+k)).status_code==200,k
        form.pop('enabled')
        form['id']=s['id']
        await c.post('/admin',data=form)
        assert (await c.get(item)).status_code==404
        assert item not in (await c.get('/sitemap.xml')).text
        print('PASS',len(w.routes),'boards, admin, RSS, API, history, sitemap')

asyncio.run(check())
