"""Run with python -m web.ops_test. Uses only a temporary database."""
import asyncio
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

import httpx


async def check(folder):
    os.environ.update(WEB_DB=str(folder/'test.sqlite'),COLLECT='0',ADMIN_PASSWORD='local-test',USE_LOG_FILE='false')
    from web import main as w
    from web import ops
    now=int(time.time())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app),base_url='http://test',
                                 auth=('admin','local-test')) as c:
        async def post(action, **fields):
            return (await c.post('/admin',data=dict(action=action,csrf=w.csrf,**fields))).status_code
        form=dict(concurrency='2',ttl='90',missing='页面 <b>失效')
        assert await post('runtime',**dict(form,concurrency=13))==400
        assert await post('runtime',**form)==303
        assert len(ops.due(now,1800))==2
        await c.get('/')
        await c.get('/')
        assert ops.hits==ops.misses==1 and w.public_cache
        assert await post('purge')==303 and not w.public_cache
        cfg=dict(interval=600,proxy='{}',ad='',link='',cn_domains='a.cn',cn_proxy='http://cn.test:80',
                 intl_domains='b.com',intl_proxy='socks5://intl.test:1080')
        assert await post('settings',**cfg)==303
        from whats_hot_api.utils.http_client import _get_proxy_for_url
        assert _get_proxy_for_url('https://a.cn')==cfg['cn_proxy']
        assert _get_proxy_for_url('https://b.com')==cfg['intl_proxy']
        assert await post('settings',**dict(cfg,intl_domains='a.cn'))==400
        assert await post('runtime',**form,maintenance='on')==303
        assert (await c.get('/')).status_code==503
        assert (await c.get('/api/weibo')).status_code==503
        assert (await c.get('/robots.txt')).status_code==200
        assert (await c.get('/admin')).status_code==200
        assert await post('runtime',**form)==303
        response=await c.get('/notfound',headers={'accept':'text/html'})
        assert response.status_code==404 and '&lt;b&gt;' in response.text
        with w.db:
            w.db.execute("update sources set enabled=(id='weibo')")
            for _ in range(3):
                w.record('weibo',now,time.monotonic(),0,'TimeoutError')
        assert not ops.due(now+3599,300)
        assert ops.due(now+3600,86400)[0]['id']=='weibo'
        assert ops.dashboard()['rates'][0]['rate']==0
        with w.db:
            w.record('weibo',now,time.monotonic(),10)
            for days in (9,8,1):
                w.db.execute("insert into history values('weibo',?,'[]')",(now-days*86400,))
            w.db.execute("insert into history values('baidu',?,'[]')",(now-9*86400,))
        stats=ops.dashboard()
        assert not stats['paused'] and stats['old']==2 and stats['rates'][0]['rate']==25
        args=dict(cutoff=stats['cutoff'],confirm='yes')
        assert await post('history',cutoff=args['cutoff'])==409
        with patch.object(ops,'backup',side_effect=OSError()):
            assert await post('history',**args)==500
        assert ops.dashboard()['old']==2
        assert await post('history',**args)==303
        assert len(w.rows('select * from history'))==2 and list((folder/'backups').glob('manual-*.sqlite'))
        directory=folder/'images'
        directory.mkdir()
        file=directory/('a'*64)
        file.write_bytes(b'image')
        os.utime(file,(now-100,now-100))
        (directory/'keep.txt').touch()
        assert await post('images',**args)==303
        assert not file.exists() and (directory/'keep.txt').exists()
    w.db.close()
    print('PASS concurrency, cache, proxies, 503/404, pause/recovery, availability, backup and cleanup')


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(check(Path(tmp)))
