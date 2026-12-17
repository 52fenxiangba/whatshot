import asyncio
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse, JSONResponse
from web import backup

schema="""
create table if not exists members(
 mid integer primary key, name text unique collate nocase, password text,
 created integer, enabled integer default 1,email text default '',notify integer default 0);
create table if not exists sessions(token text primary key,mid integer,expires integer);
create table if not exists shelf(mid integer,id text,kind text,ts integer,primary key(mid,id,kind));
create table if not exists visits(mid integer,id text,uid text,title text,ts integer,primary key(mid,id,uid));
create table if not exists watches(mid integer,word text,primary key(mid,word));
create table if not exists alerts(mid integer,id text,uid text,title text,ts integer,pending integer,primary key(mid,uid));
create table if not exists mailcodes(mid integer primary key,address text,code text,ts integer,tries integer);
create table if not exists views(day text,page text,n integer,primary key(day,page));
create table if not exists limits(bucket text primary key,n integer,expires integer);
"""

def now():
    return int(time.time())

def client_ip(request):
    return request.client.host if request.client else 'unknown'

def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()

def password(value,salt):
    return salt+':'+hashlib.scrypt(value.encode(),salt=salt.encode(),n=32768,r=8,p=2,maxmem=67108864).hex()

def email_ready():
    return all(os.getenv(k) for k in ('SMTP_HOST','SMTP_USER','SMTP_PASSWORD','SMTP_FROM'))

def send(address,subject,body):
    msg=EmailMessage()
    msg['To']=address
    msg['From']=os.environ['SMTP_FROM']
    msg['Subject']=subject
    msg.set_content(body)
    with smtplib.SMTP_SSL(os.environ['SMTP_HOST'],int(os.getenv('SMTP_PORT') or 465),
                          timeout=12,context=ssl.create_default_context()) as smtp:
        smtp.login(os.environ['SMTP_USER'],os.environ['SMTP_PASSWORD'])
        smtp.send_message(msg)

def user(request):
    token=request.cookies.get('wh_session')
    if not token:
        return None
    result=w.rows('''select m.mid,m.name,m.email,m.notify from sessions join members m using(mid)
                     where token=? and expires>? and enabled=1''',digest(token),now())
    return result[0] if result else None

def throttle(key,limit,seconds):
    with w.db:
        w.db.execute('delete from limits where expires<=?',(now(),))
        w.db.execute('insert into limits values(?,1,?) on conflict(bucket) do update set n=n+1',(digest(key),now()+seconds))
    if w.db.execute('select n from limits where bucket=?',(digest(key),)).fetchone()[0]>limit:
        raise HTTPException(429,'操作频繁，请稍后再试')

def remember(request,s,item=None):
    member=user(request)
    if not member:
        return
    mid=member['mid']
    with w.db:
        w.db.execute('insert or replace into visits values(?,?,?,?,?)',
                     (mid,s['id'],item['uid'] if item else '',item['title'] if item else s['name'],now()))
        w.db.execute('delete from visits where mid=? and rowid not in (select rowid from visits where mid=? order by ts desc,rowid desc limit 100)',(mid,mid))

def scan(src,items):
    row=w.db.execute('select enabled from sources where id=?',(src['id'],)).fetchone()
    if not row or not row[0]:
        return
    subscriptions=w.rows('select mid,word,notify from watches join members using(mid) where enabled=1')
    if not subscriptions:
        return
    for item in w.allowed(items):
        title=w.normalize(item['title'])
        for sub in subscriptions:
            if sub['word'] in title:
                w.db.execute('insert or ignore into alerts values(?,?,?,?,?,?)',
                    (sub['mid'],src['id'],item['uid'],item['title'],now(),sub['notify']))

async def deliver():
    if not email_ready():
        return
    for m in w.rows("""select distinct members.mid,email from members join alerts using(mid)
                       join sources using(id) where pending=1 and notify=1 and members.enabled=1 and sources.enabled=1 and email!='' limit 20"""):
        hits=w.rows('''select alerts.* from alerts join sources using(id)
                   where mid=? and enabled=1 and pending=1 order by ts desc limit 20''',m['mid'])
        lines=[r['title']+'\n'+w.base+'/item/'+quote(r['id'])+'/'+r['uid']+'.html' for r in hits if w.visible(r)]
        if lines:
            if not w.db.execute('select 1 from members where mid=? and enabled=1 and notify=1 and email=?',(m['mid'],m['email'])).fetchone():
                continue
            try:
                await asyncio.to_thread(send,m['email'],'订阅关键词有新热点','\n\n'.join(lines)+'\n\n管理订阅 '+w.base+'/account')
            except Exception as exc:
                w.status('mail_status','发送失败 '+type(exc).__name__)
                continue
            w.status('mail_status','已发送关键词通知')
        with w.db:
            w.db.executemany('update alerts set pending=0 where mid=? and uid=?',[(m['mid'],r['uid']) for r in hits])

async def maintenance():
    last=0
    while True:
        try:
            if now()-last>=3600:
                last=now()
                with w.db:
                    for table,field,deadline in [('sessions','expires',now()),('mailcodes','ts',now()-600),
                           ('alerts','ts',now()-2592000),('visits','ts',now()-2592000)]:
                        w.db.execute(f'delete from {table} where {field}<?',(deadline,))
                    w.db.execute("delete from views where day<date('now','-90 days')")
                w.center.maintain()
                await w.center.notify_alerts()
                if w.database!=':memory:' and os.getenv('BACKUP_KEEP','3')!='0':
                    saved=await asyncio.to_thread(backup.backup,w.database)
                    w.status('last_backup',saved.name)
        except Exception as exc:
            w.status('maintenance_error',type(exc).__name__)
        try:
            await deliver()
        except Exception as exc:
            w.status('maintenance_error',type(exc).__name__)
        await asyncio.sleep(600)

def dashboard(term):
    return dict(users=w.rows('''select mid,name,created,enabled,notify from members
               where instr(lower(name),lower(?))>0 order by mid desc limit 50''',term),
        query=term,total=w.db.execute('select count(*) from members').fetchone()[0],
        days=w.rows('select day,sum(n) n from views group by day order by day desc limit 7'),
        pages=w.rows('select page,sum(n) n from views where day=? group by page order by n desc limit 10',datetime.now().date().isoformat()))

def toggle(mid,state):
    if state not in ('0','1'):
        raise ValueError
    with w.db:
        if not w.db.execute('update members set enabled=? where mid=?',(int(state),mid)).rowcount:
            raise ValueError
        if state=='0':
            w.db.execute('delete from sessions where mid=?',(mid,))
            w.db.execute('delete from mailcodes where mid=?',(mid,))
            w.db.execute('update alerts set pending=0 where mid=?',(mid,))

def csrf(request):
    return request.cookies.get('wh_form') or secrets.token_urlsafe(32)

def secure():
    return w.base.startswith('https://')

def protect(request,form):
    expected=request.cookies.get('wh_form','')
    if not expected or not hmac.compare_digest(expected.encode(),str(form.get('csrf','')).encode()):
        raise HTTPException(403,'请刷新页面后重试')

async def state(request:Request):
    m=user(request)
    data={'csrf':csrf(request),'saved':{},'follow':{},'login':bool(m)}
    if m:
        for r in w.rows('select id,kind,name from shelf join sources using(id) where mid=? and enabled=1',m['mid']):
            data[r['kind']][r['id']]=r['name']
    result=JSONResponse(data,headers={'Cache-Control':'private, no-store'})
    if not request.cookies.get('wh_form'):
        result.set_cookie('wh_form',data['csrf'],secure=secure(),httponly=True,samesite='lax')
    return result

def account_page(request,m,notice=''):
    info={}
    if m:
        mid=m['mid']
        info['watches']=w.rows('select word from watches where mid=?',mid)
        for table in ('alerts','visits'):
            info[table]=[r for r in w.rows(f'''select t.* from {table} t join sources using(id)
                where mid=? and enabled=1 order by t.ts desc,t.rowid desc limit 100''',mid) if w.visible(r)]
        info['following']=w.rows("""select s.* from sources s join shelf f using(id)
            where mid=? and kind='follow' and s.enabled=1 order by f.ts desc""",mid)
        info['cards']=[w.snapshot(s) for s in info['following'][:8]]
    token=csrf(request)
    result=w.render(request,'个人中心','account',member=m,formtoken=token,cfg=w.settings(),
                    email_ready=email_ready(),notice=notice,**info)
    if not request.cookies.get('wh_form'):
        result.set_cookie('wh_form',token,httponly=True,samesite='lax',secure=secure())
    return result

hash_slots=asyncio.Semaphore(2)

async def account(request:Request):
    m=user(request)
    if request.method=='GET':
        return account_page(request,m)
    f=await request.form()
    protect(request,f)
    action=f.get('action')
    out=RedirectResponse('/account',303)
    if action in ('register','login'):
        if m:
            return out
        name=f.get('name','').strip()
        value=f.get('password','')
        if not re.fullmatch(r'[a-zA-Z0-9_\u4e00-\u9fff]{3,24}',name) or not 10<=len(value)<=128:
            return account_page(request,m,'用户名限 3–24 个中英文、数字或下划线，密码需 10–128 位。')
        ip=client_ip(request)
        throttle('auth:'+ip,30,600)
        throttle('name:'+name.lower(),10,600)
        if action=='register':
            throttle('signup:'+ip,6,3600)
        row=w.db.execute('select * from members where name=?',(name,)).fetchone()
        salt=row['password'].split(':')[0] if row else secrets.token_hex(16)
        async with hash_slots:
            hashed=await asyncio.to_thread(password,value,salt)
        if action=='register':
            try:
                with w.db:
                    mid=w.db.execute('insert into members(name,password,created) values(?,?,?)',(name,hashed,now())).lastrowid
            except sqlite3.IntegrityError:
                return account_page(request,m,'该用户名不可用。')
        elif row and row['enabled'] and hmac.compare_digest(row['password'],hashed):
            mid=row['mid']
        else:
            return account_page(request,m,'登录失败，请检查账号和密码。')
        token=secrets.token_urlsafe(32)
        with w.db:
            if not w.db.execute('select 1 from members where mid=? and enabled=1',(mid,)).fetchone():
                raise HTTPException(403)
            w.db.execute('delete from sessions where token=?',(digest(request.cookies.get('wh_session','')),))
            w.db.execute('insert into sessions values(?,?,?)',(digest(token),mid,now()+1209600))
        out.set_cookie('wh_session',token,max_age=1209600,httponly=True,samesite='lax',secure=secure())
        out.set_cookie('wh_form',secrets.token_urlsafe(32),httponly=True,samesite='lax',secure=secure())
        return out
    if not m:
        raise HTTPException(401,'请重新登录')
    mid=m['mid']
    if action=='code':
        address=f.get('email','').strip()
        if not email_ready() or len(address)>254 or not re.fullmatch(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}',address):
            return account_page(request,m,'邮箱格式或发信配置有误')
        throttle('address:'+address.lower(),3,3600)
        throttle('code:'+str(mid),1,60)
        code=secrets.token_urlsafe(9)
        try:
            await asyncio.to_thread(send,address,'验证关键词提醒邮箱','验证码 '+code+'，10 分钟有效。如非本人操作请忽略。')
        except Exception:
            return account_page(request,m,'发送失败，请检查 SMTP 配置。')
        with w.db:
            w.db.execute('insert or replace into mailcodes values(?,?,?,?,0)',(mid,address,digest(code),now()))
        return account_page(request,m,'请查看邮件并输入验证码。')
    with w.db:
        if action=='verify':
            check=w.db.execute('select * from mailcodes where mid=? and ts>? and tries<5',(mid,now()-600)).fetchone()
            if not check or not hmac.compare_digest(check['code'],digest(f.get('code','').strip())):
                w.db.execute('update mailcodes set tries=tries+1 where mid=?',(mid,))
                return account_page(request,m,'验证码错误或已过期。')
            w.db.execute('update members set email=?,notify=1 where mid=?',(check['address'],mid))
            w.db.execute('delete from mailcodes where mid=?',(mid,))
            w.db.execute('update alerts set pending=0 where mid=?',(mid,))
        elif action=='unmail':
            w.db.execute("update members set email='',notify=0 where mid=?",(mid,))
            w.db.execute('delete from mailcodes where mid=?',(mid,))
            w.db.execute('update alerts set pending=0 where mid=?',(mid,))
        elif action=='logout':
            w.db.execute('delete from sessions where token=?',(digest(request.cookies.get('wh_session','')),))
            out.delete_cookie('wh_session')
        elif action=='clear':
            w.db.execute('delete from visits where mid=?',(mid,))
        elif action in ('watch','remove'):
            word=w.normalize(f.get('word','').strip())
            if not 1<=len(word)<=32:
                raise HTTPException(400)
            if action=='remove':
                w.db.execute('delete from watches where mid=? and word=?',(mid,word))
                remaining=w.rows('select word from watches where mid=?',mid)
                for hit in w.rows('select uid,title from alerts where mid=? and pending=1',mid):
                    if not any(x['word'] in w.normalize(hit['title']) for x in remaining):
                        w.db.execute('update alerts set pending=0 where mid=? and uid=?',(mid,hit['uid']))
            elif w.db.execute('select count(*) from watches where mid=?',(mid,)).fetchone()[0]<20:
                w.db.execute('insert or ignore into watches values(?,?)',(mid,word))
            else:
                return account_page(request,m,'最多订阅 20 个关键词。')
        elif action in ('saved','follow'):
            key=f.get('id','')
            if f.get('add')=='1':
                w.find(key)
                w.db.execute('insert or replace into shelf values(?,?,?,?)',(mid,key,action,now()))
            else:
                w.db.execute('delete from shelf where mid=? and id=? and kind=?',(mid,key,action))
            return JSONResponse({'ok':True})
        else:
            raise HTTPException(400)
    return out

def install(module):
    global w
    w=module
    w.db.executescript(schema)
    w.app.add_api_route('/account/state',state)
    w.app.add_api_route('/account',account,methods=['GET','POST'])

    @w.app.middleware('http')
    async def traffic(request,call_next):
        response=await call_next(request)
        if request.method=='GET':
            is_html=response.status_code==200 and response.headers.get('content-type','').startswith('text/html')
            page=request.url.path.strip('/').split('/')[0] or 'home'
            track_html=is_html and page not in ('admin','account')
            with w.db:
                w.search_tools.track(request,response.status_code)
                if track_html:
                    w.seo.track(request)
                    w.center.track(request,page)
                    w.db.execute('insert into views values(?,?,1) on conflict(day,page) do update set n=n+1',
                                 (datetime.now().date().isoformat(),page))
        return response

