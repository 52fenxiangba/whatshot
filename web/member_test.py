"""Offline account, notification and backup regression tests."""
import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

os.environ.update(WEB_DB=':memory:',COLLECT='0',ADMIN_PASSWORD='isolated',SITE_URL='https://test.local',USE_LOG_FILE='false')
from web import main as w, backup, members


async def check():
    def client():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url=w.base)
    async def submit(c,action,**values):
        token=(await c.get('/account/state')).json()['csrf']
        r=await c.post('/account',data=dict(action=action,csrf=token,**values))
        assert r.status_code in (200,303),r.text[:200]
        return r
    async with client() as a,client() as b,client() as other:
        assert (await a.post('/account',data={'action':'register'})).status_code==403
        login=dict(name='demo01',password='test-only-1234')
        await submit(a,'register',**login)
        await submit(b,'login',**login)
        await submit(other,'register',name='demo02',password='test-only-5678')
        for kind in ('saved','follow'):
            await submit(a,kind,id='weibo',add='1')
            assert 'weibo' in (await b.get('/account/state')).json()[kind]
            assert not (await other.get('/account/state')).json()[kind]
        await a.get('/board/weibo')
        assert w.db.execute('select count(*) from visits').fetchone()[0]==1
        assert '暂无浏览记录' in (await other.get('/account')).text
        assert '暂无浏览记录' not in (await b.get('/account')).text
        await submit(b,'clear')
        assert '暂无浏览记录' in (await a.get('/account')).text
        await submit(a,'watch',word='热点')
        with patch.object(members,'email_ready',return_value=True),patch.object(members,'send') as mail:
            await submit(a,'code',email='test@example.com')
            code=mail.call_args.args[2].split()[1].split('，')[0]
            await submit(a,'verify',code=code)
            for _ in range(2):
                members.scan(w.find('weibo'),[dict(uid='a'*20,title='今日热点测试')])
            assert '今日热点测试' in (await b.get('/account')).text
            assert '今日热点测试' not in (await other.get('/account')).text
            await members.deliver()
            await members.deliver()
            assert mail.call_count==2
            await submit(a,'unmail')
        assert w.db.execute('select sum(n) from views').fetchone()[0]>=1
        r=await other.post('/admin',data=dict(action='member',csrf=w.csrf,mid=1,enabled=0),auth=('admin','isolated'))
        assert r.status_code==303
        for c in (a,b):
            assert not (await c.get('/account/state')).json()['login']
        assert (await other.get('/account/state')).json()['login']
        await submit(other,'logout')
        assert not (await other.get('/account/state')).json()['login']
    w.db.commit()
    with tempfile.TemporaryDirectory() as folder:
        file=Path(folder)/'sample.sqlite'
        dest=sqlite3.connect(file)
        w.db.backup(dest)
        dest.close()
        saved=backup.backup(file)
        conn=sqlite3.connect(file)
        conn.execute("update members set name='changed' where mid=1")
        conn.commit()
        conn.close()
        backup.restore(file,saved.name)
        restored=sqlite3.connect(file)
        assert restored.execute('select name from members where mid=1').fetchone()[0]=='demo01'
        assert restored.execute('select count(*) from sessions').fetchone()[0]==0
        restored.close()
        assert len(list(saved.parent.glob('manual-*')))==1
    print('PASS account isolation, sync, subscriptions, mock SMTP, admin and SQLite restore')

asyncio.run(check())
