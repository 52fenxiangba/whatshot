"""Offline search configuration and delivery tests."""
import asyncio
import json
import os
import time
from unittest.mock import AsyncMock,patch
import httpx

os.environ.update(WEB_DB=':memory:',SITE_URL='https://example.org',COLLECT='0',
                  ADMIN_PASSWORD='isolated',USE_LOG_FILE='false')
from web import main as w


async def check():
    now=int(time.time())
    for key,uid,title in [('weibo','a','人工智能产业发展'),('zhihu','b','人工智能前沿研究')]:
        items=[dict(title=title,uid=uid*20,text='摘要',url='')]
        with w.db:
            w.db.execute('insert into history values(?,?,?)',(key,now,json.dumps(items)))
            w.index_titles(key,now,items)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url=w.base) as c:
        async def post(**fields):
            return await c.post('/admin',data=dict(csrf=w.csrf,**fields))
        form=dict(action='metadata',shard=1000,meta_events_title='热点资讯',meta_events_keywords='热搜',
                  meta_detail_title='{title} · {source} #{rank}',features='ai|智能专题|人工智能')
        assert (await post(**form)).status_code==401
        c.auth=('admin','isolated')
        assert (await post(**dict(form,meta_detail_title='{bad}'))).status_code==400
        assert (await post(**form)).status_code==303
        assert '<title>热点资讯</title>' in (await c.get('/events')).text
        assert (await c.get('/focus/人工智能.html')).text.count('class="match"')==2
        assert (await c.get('/focus/虚构.html')).status_code==404
        assert '智能专题' in (await c.get('/feature/ai.html')).text
        assert '/feature/ai.html' in (await c.get('/sitemap/topics.xml')).text
        assert '/sitemap/topics.xml' in (await c.get('/sitemap.xml')).text
        assert (await post(action='content',quota=0,blocked='',friends='工具|示例|https://example.org')).status_code==303
        assert '<strong>工具</strong>' in (await c.get('/')).text
        assert (await post(action='friends',friends='坏|javascript:alert(1)')).status_code==400
        assert 'https://example.org' in w.settings()['friends']
        assert (await post(action='friends',friends='站点|https://example.net\n工具|工具站|https://example.org')).status_code==303
        assert (await post(action='content',quota=0,blocked='')).status_code==303
        for url in ('/','/events','/news','/search','/archive'):
            html=(await c.get(url)).text
            assert html.count('id="friends"')==1 and 'href="https://example.net"' in html
            assert html.index('</main>')<html.index('id="friends"')<html.index('<footer class="foot">')
        assert 'id="friends"' not in (await c.get('/admin?tab=friends')).text
        assert (await post(action='friends',friends='')).status_code==303
        assert 'id="friends"' not in (await c.get('/events')).text
        path='/item/weibo/'+'a'*20+'.html'
        page=await c.get(path+'?private=1',headers={'User-Agent':'Baiduspider'})
        assert '<title>人工智能产业发展 · 微博 #1</title>' in page.text
        assert w.seo.dashboard()['spiders'][0]['path']==path
        with patch.dict(os.environ,BAIDU_TOKEN='dummy'),patch.object(w.content,'push',
                new=AsyncMock(side_effect=[httpx.ConnectError('offline'),'百度返回成功 2 / 2 条'])) as push:
            assert (await post(action='seo',images='off',push_hours=24,baidu='on')).status_code==303
            await w.seo.scheduled()
            await w.seo.scheduled()
            assert push.await_count==1 and w.settings()['retry_baidu']=='1'
            with patch.object(time,'time',return_value=now+1000):
                await w.seo.scheduled()
            assert push.await_count==2 and w.settings()['retry_baidu']=='0'
            assert len(w.seo.dashboard()['pushes'])==2
        with w.db:
            w.db.execute("delete from headlines where id='weibo'")
        assert not (await post(action='dead')).text
        with w.db:
            w.db.execute("delete from history where id='weibo'")
        assert (await post(action='dead')).text==w.base+path+'\n'
        assert (await c.get(path)).status_code==404
        with w.db:
            w.db.executemany('insert into headlines values(?,?,?,?,?,?)',
                [('weibo',i,now,f'{i:020x}','测试','测试') for i in range(1,1001)])
        assert '/sitemap/2.xml' in (await c.get('/sitemap.xml')).text
        assert (await c.get('/sitemap/2.xml')).text.count('<loc>')==1
        assert (await c.get('/sitemap/1.xml')).text.count('<loc>')==1000
        print('PASS SEO templates, collections, sitemap, links, spider privacy, retry, dead links')


if __name__=='__main__':
    asyncio.run(check())
