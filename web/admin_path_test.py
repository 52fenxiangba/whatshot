"""Check custom entry, auth, redirects, public isolation and recovery."""
import asyncio
import os
import sys
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch
import httpx


async def check(folder):
    os.environ.update(WEB_DB=str(Path(folder)/'site.sqlite'),COLLECT='0',ADMIN_PASSWORD='local-test',USE_LOG_FILE='false')
    from web import main as w,admin_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url='http://test') as c:
        auth=('admin','local-test')
        path='/ops_test-82'
        async def change(old,new):
            return await c.post(old,auth=auth,data=dict(action='admin_path',csrf=w.csrf,path=new))
        assert (await c.get('/admin')).status_code==401
        for invalid in ('news','/digest','/static','events','/account','/api','/mcp','/a/b','//host','/x','/a?q=1'):
            assert (await change('/admin',invalid)).status_code==400
        assert (await c.post('/admin',auth=auth,data=dict(action='admin_path',path=path))).status_code==403
        r=await change('/admin',path)
        assert r.status_code==303 and r.headers['location']==path+'?tab=runtime'
        assert w.settings()['admin_path']==path
        for old in ('/admin','/admin/','/admin?tab=runtime'):
            assert (await c.get(old,auth=auth)).status_code==404
            assert (await c.post(old,auth=auth)).status_code==404
        assert (await c.get(path)).status_code==401
        for tab in w.ADMIN_TABS:
            r=await c.get(path+'?tab='+tab,auth=auth)
            assert r.status_code==200 and 'href="'+path+'?tab='+tab+'"' in r.text
            assert 'href="/admin' not in r.text and 'action="/admin' not in r.text
        assert (await c.get(path+'?tab=queue&progress=1',auth=auth)).status_code==200
        r=await c.post(path,auth=auth,data=dict(action='purge',csrf=w.csrf))
        assert r.headers['location']==path+'?tab=runtime'
        home=(await c.get('/')).text
        assert 'href="https://hot.52fxb.com/"' in home and 'github.com/52fenxiangba' not in home
        assert 'href="/admin' not in home and path not in home
        for url in ('/robots.txt','/sitemap.xml','/sitemap/boards.xml','/account'):
            assert path not in (await c.get(url)).text
        with patch.object(w.ops,'maintenance',True):
            assert (await c.get(path,auth=auth)).status_code==200
            assert (await c.get('/admin')).status_code==404
            assert (await c.get('/')).status_code==503
        assert (await change(path,'admin')).headers['location']=='/admin?tab=runtime'
        assert (await c.get(path)).status_code==404
        await change('/admin',path)
        with patch.object(sys,'argv',['admin_path','show']),patch('builtins.print') as output:
            admin_path.main()
            output.assert_called_once_with(path)
        with patch.object(sys,'argv',['admin_path','reset']):
            admin_path.main()
        assert 'admin_path' not in w.settings()
    w.db.close()
    print('PASS custom entry, all tabs, maintenance, auth, redirects, public footer and reset')


if __name__=='__main__':
    with TemporaryDirectory() as folder:
        asyncio.run(check(folder))
