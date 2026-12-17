"""Offline fixtures and regression tests for discovery pages."""
import asyncio
import json
import os
import time

import httpx

os.environ.update(WEB_DB=':memory:',COLLECT='0',USE_LOG_FILE='false',SITE_URL='http://127.0.0.1:8790')
from web import main as w


def seed():
    now=int(time.time())
    a=dict(uid='a'*20,title='今日科技发布会正式开幕',text='测试内容',url='')
    b=dict(uid='b'*20,title='城市周末天气预报',text='测试内容',url='')
    with w.db:
        for key,items in [('weibo',[a,b]),('zhihu',[dict(a,uid='c'*20)])]:
            for ts,entries in [(now-86400,items),(now-1800,items[::-1]),(now,items)]:
                w.db.execute('insert into history values(?,?,?)',(key,ts,json.dumps(entries)))
            w.db.execute('update sources set attempt=? where id=?',(now,key))
            w.index_titles(key,now,items)


async def check():
    seed()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url=w.base) as c:
        home=await c.get('/')
        assert home.text.count('data-module=')==len(w.modules)
        assert 'id="customize"' in home.text
        cross=(await c.get('/events?view=cross')).text
        assert '今日科技发布会' in cross and '城市周末' not in cross
        rising=(await c.get('/events?view=rising')).text
        assert '2.0 名/小时' in rising and '城市周末' not in rising
        assert 'id="calendar"' in (await c.get('/archive')).text
        assert 'id="poster"' in (await c.get('/item/weibo/'+'a'*20+'.html')).text
        assert 'watchNow' in (await c.get('/search?q=科技')).text
        assert (await c.get('/discover/suggest?q=科技发布会')).json()==['今日科技发布会正式开幕']
        assert (await c.get('/discover/suggest?q=WEIBO&boards=true')).json()[0]['id']=='weibo'
        url='/discover/cards?id=zhihu&id=weibo&id=zhihu'
        assert [r['id'] for r in (await c.get(url)).json()]==['zhihu','weibo']
        assert (await c.get('/discover/cards',params={'id':list(range(17))})).status_code==400
        w.db.execute("update sources set enabled=0 where id='zhihu'")
        assert len((await c.get(url)).json())==1
        assert not w.events(w.sources(),False,True)
        assert 'id="calendar"' in (await c.get('/board/weibo')).text
        print('PASS home, suggestions, custom boards, cross-platform, rising, calendar, poster and subscriptions')


if __name__=='__main__':
    asyncio.run(check())
