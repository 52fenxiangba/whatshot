"""Isolated SEO and delivery tests. No external network."""
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from bs4 import BeautifulSoup

os.environ.update(WEB_DB=':memory:',SITE_URL='https://example.com',COLLECT='0',USE_LOG_FILE='false',ADMIN_PASSWORD='local-test')
from web import main as w,seo

async def run():
    ts=int(time.time())
    uid='a'*20
    for key,title in [('weibo','人工智能市场发布报告'),('zhihu','人工智能产业前景分析')]:
        data=[dict(title=title,uid=uid if key=='weibo' else 'b'*20,cover='https://example.com/cover.png',text='素材',url='')]
        with w.db:
            w.db.execute('insert into history values(?,?,?)',(key,ts,json.dumps(data)))
            w.index_titles(key,ts,data)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url=w.base) as c:
        url='/item/weibo/'+uid
        assert (await c.get(url)).headers['location']==url+'.html'
        r=await c.get(url+'.html',headers={'User-Agent':'Baiduspider'})
        html=BeautifulSoup(r.text,'html.parser')
        assert html.select_one('.related a')['href'].endswith('.html')
        assert json.loads(html.select_one('script[type="application/ld+json"]').string)['breadcrumb']['itemListElement'][-1]['item']==w.base+url+'.html'
        assert seo.dashboard()['bots'][0]['n']==1
        assert (await c.get('/archive/'+seo.days()[0]+'.html')).status_code==200
        assert (await c.get('/archive/1999-01-01.html')).status_code==404
        topic=await c.get('/topic/人工智能.html')
        assert topic.text.count('class="match"')==2
        assert 'ItemList' in topic.text
        assert '/archive/' in (await c.get('/archive')).text
        assert (await c.get('/archive/'+seo.days()[0]+'.html?page=99')).status_code==404
        assert (await c.get('/topic/空页面.html')).status_code==404
        assert '/archive/' in (await c.get('/sitemap/boards.xml')).text
        form=dict(action='seo',csrf=w.csrf,push_hours='6',images='local')
        auth=('admin','local-test')
        assert (await c.post('/admin',data=form,auth=auth)).status_code==303
        with tempfile.TemporaryDirectory() as tmp,patch.object(w,'database',str(Path(tmp)/'test.sqlite')),patch.object(
                w,'public_bytes',new=AsyncMock(return_value=b'\x89PNG\r\n\x1a\nsample')) as download:
            for _ in range(2):
                assert (await c.get('/image/weibo/'+uid)).headers['content-type']=='image/png'
            assert download.await_count==1
        assert not w.rows('select * from delivered')
        with patch.dict(os.environ,R2_ACCOUNT_ID='f'*32,R2_ACCESS_KEY_ID='test',R2_SECRET_ACCESS_KEY='dummy',
                        R2_PUBLIC_URL='https://img.example.com',R2_BUCKET='example',INDEXNOW_KEY='test-key-123',BAIDU_TOKEN='test'):
            assert seo.r2_ready()
            async def check_put(client,url,headers,content):
                assert url.endswith('/example/whatshot/test.png') and '/auto/s3/aws4_request' in headers['Authorization']
                return httpx.Response(200,request=httpx.Request('PUT',url))
            with patch.object(httpx.AsyncClient,'put',check_put):
                assert await seo.upload('test.png',b'bytes','png')=='https://img.example.com/whatshot/test.png'
            with patch.object(seo.content,'push',new=AsyncMock(return_value='百度返回成功 2 / 2 条')) as push:
                await seo.scheduled()
                assert not push.called
                assert (await c.post('/admin',data=dict(form,baidu='on',bing='on'),auth=auth)).status_code==303
                await seo.scheduled()
                await seo.scheduled()
                assert push.await_count==2 and len(w.rows('select * from delivered'))==4
                assert all(path.endswith('.html') for path in push.await_args.args[2])
        w.blocked=('人工智能',)
        assert (await c.get('/image/weibo/'+uid)).status_code==404
    print('PASS archives, topics, redirects, JSON-LD, crawlers, recommendations, local cache, mock R2 and push')

asyncio.run(run())
