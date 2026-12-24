(()=>{
 const get=s=>document.querySelector(s)
 const make=(tag,text)=>{
  const el=document.createElement(tag)
  el.textContent=text
  return el
 }
 function button(text,run){
  const b=make('button',text)
  b.onclick=run
  return b
 }
 function suggest(input,list,boards,select){
  let timer,request
  function lookup(){
   clearTimeout(timer)
   request?.abort()
   list.replaceChildren()
   const q=input.value.trim()
   if(!q)return
   timer=setTimeout(async()=>{
    request=new AbortController()
    try{
     const params=new URLSearchParams({q,boards,scope:get('[name=scope]')?.value||''})
     const result=await fetch('/discover/suggest?'+params,{signal:request.signal})
     if(!result.ok)return
     for(const row of await result.json()){
      if(boards)list.append(button('＋ '+row.name,()=>select(row)))
      else list.append(new Option(row,row))
     }
    }catch(e){if(e.name!=='AbortError'&&boards)list.textContent='无法读取榜单，请重试'}
   },250)
  }
  input.oninput=lookup
  if(!boards)get('[name=scope]').onchange=lookup
 }
 if(get('#suggestions'))suggest(get('[name=q]'),get('#suggestions'),false)

  function observeNearby(nodes,margin,load){
   if(!window.IntersectionObserver){nodes.forEach(load);return}
   const observer=new IntersectionObserver(entries=>{
    for(const e of entries)if(e.isIntersecting){
     observer.unobserve(e.target)
     load(e.target)
    }
   },{rootMargin:margin})
   nodes.forEach(el=>observer.observe(el))
  }
  // Limit simultaneous third-party requests. Keep the initial on failure.
  const pending=[],icons=new Map()
  let activeIcons=0
  function pump(){
   while(activeIcons<3&&pending.length){
    activeIcons++
    const {src,resolve}=pending.shift()
    const img=new Image()
    img.fetchPriority='low'
    img.referrerPolicy='no-referrer'
    img.decoding='async'
    img.className='platform'
    img.alt=''
    const timer=setTimeout(()=>{img.removeAttribute('src');finish(null)},5000)
    function finish(value){
     clearTimeout(timer)
     img.onload=img.onerror=null
     resolve(value)
     activeIcons--
     pump()
    }
    img.onload=()=>finish(img)
    img.onerror=()=>finish(null)
    img.src=src
   }
  }
  function badges(root){
   const nodes=root.querySelectorAll('[data-icon]:not([data-watched])')
   nodes.forEach(el=>el.dataset.watched='')
   observeNearby(nodes,'80px',el=>{
    const src=el.dataset.icon
    if(!icons.has(src)){
     icons.set(src,new Promise(resolve=>pending.push({src,resolve})))
     pump()
    }
    icons.get(src).then(img=>{
     if(img){el.append(img.cloneNode());el.classList.add('loaded')}
    })
   })
  }
 if(!document.body.classList.contains('admin')){
  requestAnimationFrame(()=>requestAnimationFrame(()=>setTimeout(()=>badges(document),350)))
 }
 if(get('#customize')){
  const features=get('#features'),panel=get('#moduleList'),status=get('#customStatus')
  const original=[...features.querySelectorAll('[data-module]')]
  const defaults=original.map(el=>el.dataset.module)
  let order=[...defaults],hidden=[],picked=[],drag,version=0,cloudCsrf='',isLogin=false
  try{
   const pref=JSON.parse(localStorage.homeLayout||'{}')
   if(Array.isArray(pref.order))order=[...new Set([...pref.order.filter(x=>defaults.includes(x)),...defaults])]
   if(Array.isArray(pref.hidden))hidden=pref.hidden.filter(x=>defaults.includes(x))
   if(Array.isArray(pref.picked))picked=pref.picked.filter(x=>typeof x?.id==='string'&&typeof x.name==='string').slice(0,16)
  }catch{}
  function save(){
   try{
    const payload=JSON.stringify({order,hidden,picked})
    localStorage.homeLayout=payload
    status.textContent='已保存到本机'
    if(isLogin&&cloudCsrf){
     fetch('/account',{method:'POST',body:new URLSearchParams({action:'sync_layout',layout:payload,csrf:cloudCsrf})}).then(r=>{if(r.ok)status.textContent='已同步到云端'}).catch(()=>{})
    }
   }catch{status.textContent='浏览器未允许本地保存'}
  }
  function move(from,to){
   if(from<0||to<0||to>=order.length||from===to)return
   order.splice(to,0,order.splice(from,1)[0])
   save()
   layout()
   panel.children[to].querySelector('input').focus()
  }
  function layout(){
   panel.replaceChildren()
   const ad=features.querySelector(':scope > .ad')
   order.forEach((key,i)=>{
    const el=original[defaults.indexOf(key)]
    el.hidden=hidden.includes(key)
    features.append(el)
    if(i===2&&ad)features.append(ad)
    const row=document.createElement('div'),label=make('label','⠿　'+el.dataset.label)
    const box=document.createElement('input')
    box.type='checkbox'
    box.checked=!el.hidden
    box.onchange=()=>{
     el.hidden=!box.checked
     hidden=box.checked?hidden.filter(x=>x!==key):[...hidden,key]
     save()
    }
    label.prepend(box)
    row.draggable=true
    row.ondragstart=e=>{drag=i;e.dataTransfer.setData('text/plain',key)}
    row.ondragover=e=>e.preventDefault()
    row.ondrop=e=>{e.preventDefault();if(Number.isInteger(drag))move(drag,i);drag=null}
    row.ondragend=()=>{drag=null}
    row.append(label)
    for(const [arrow,offset] of [['↑',-1],['↓',1]]){
     const b=button(arrow,()=>move(i,i+offset))
     b.disabled=!order[i+offset]
     b.setAttribute('aria-label',el.dataset.label+(offset<0?'上移':'下移'))
     row.append(b)
    }
    panel.append(row)
   })
  }
  async function cards(){
   const current=++version,area=get('#myBoards'),grid=area.querySelector('.mini'),list=get('#pickedList')
   list.replaceChildren()
   grid.replaceChildren()
   area.hidden=!picked.length
   if(!picked.length)return
   const params=new URLSearchParams()
   for(const [index,x] of picked.entries()){
    params.append('id',x.id)
    const row=document.createElement('div')
    row.append(make('span',x.name))
    for(const [icon,label,offset] of [['↑','上移',-1],['↓','下移',1],['×','移除',0]]){
     const b=button(icon,()=>{
      picked.splice(index,1)
      if(offset)picked.splice(index+offset,0,x)
      save();cards()
     })
     b.setAttribute('aria-label',label+x.name)
     b.disabled=!picked[index+offset]
     row.append(b)
    }
    list.append(row)
   }
   try{
    const response=await fetch('/discover/cards?'+params)
    if(!response.ok)throw Error()
    const rows=await response.json()
    if(version!==current)return
    for(const row of rows){
     const el=document.createElement('article'),heading=document.createElement('h3')
     const link=make('a',row.name)
     link.href='/board/'+encodeURIComponent(row.id)
     heading.append(link)
     el.append(heading)
     for(const [i,x] of row.entries.entries()){
      const a=make('a',(i+1)+'　'+x.title)
      a.href='/item/'+encodeURIComponent(row.id)+'/'+encodeURIComponent(x.uid)+'.html'
      el.append(a)
     }
     if(!row.entries.length)el.append(make('small','暂无在榜内容'))
     grid.append(el)
    }
    if(rows.length<picked.length)grid.append(make('small','部分榜单暂不可用，请重新选择。'))
   }catch{if(current===version)grid.textContent='榜单加载失败，请刷新重试'}
  }
  function add(rows){
   const unique=rows.filter(x=>!picked.some(p=>p.id===x.id))
   const available=16-picked.length
   picked.push(...unique.slice(0,available))
   save()
   if(available<unique.length)status.textContent='已达到 16 个榜单上限'
   get('#optionsList').replaceChildren()
   get('#chooseBoard').value=''
   cards()
  }
  suggest(get('#chooseBoard'),get('#optionsList'),true,row=>add([row]))
  get('#useFollow').onclick=async()=>{
   try{
    const data=await (await fetch('/account/state',{cache:'no-store'})).json()
    if(!data.login){location.href='/account';return}
    const rows=Object.entries(data.follow).map(([id,name])=>({id,name}))
    if(rows.length)add(rows)
    else status.textContent='还没有关注榜单，可到热榜页点击关注。'
   }catch{status.textContent='关注列表读取失败'}
  }
  get('#resetHome').onclick=()=>{
   order=[...defaults];hidden=[];picked=[]
   try{localStorage.removeItem('homeLayout')}catch{}
   layout();cards();status.textContent='已恢复默认布局'
  }
  layout();cards()
  async function fill(el){
   try{
    const response=await fetch('/home-parts/'+el.dataset.module,{signal:AbortSignal.timeout(10000)})
    if(!response.ok)throw Error()
    const data=await response.json()
    el.innerHTML=data.html
    el.removeAttribute('data-later')
    badges(el)
   }catch{
    el.removeAttribute('data-later')
    const retry=make('button','重新加载')
    retry.onclick=()=>{retry.remove();fill(el)}
    el.append(retry)
   }
  }
  observeNearby(features.querySelectorAll('[data-later]'),'420px 0px',fill)
  fetch('/account/state',{cache:'no-store',priority:'low'}).then(r=>r.ok?r.json():null).then(st=>{
   if(!st||!st.login)return
   isLogin=true;cloudCsrf=st.csrf||''
   if(st.layout&&!localStorage.homeLayout){
    if(Array.isArray(st.layout.order))order=[...new Set([...st.layout.order.filter(x=>defaults.includes(x)),...defaults])]
    if(Array.isArray(st.layout.hidden))hidden=st.layout.hidden.filter(x=>defaults.includes(x))
    if(Array.isArray(st.layout.picked))picked=st.layout.picked.filter(x=>typeof x?.id==='string'&&typeof x.name==='string').slice(0,16)
    layout();cards()
   }
  }).catch(()=>{})
 }
 const cal=get('#calendar')
 if(cal)cal.onchange=()=>{
  const day=cal.value,select=get('#day')
  if(!day)return
  if(select){
   const slot=[...select.options].find(o=>o.text===day)
   if(slot){location.href='?ts='+slot.value;return}
  }else if(JSON.parse(cal.dataset.dates).includes(day)){
   location.href='/archive/'+day+'.html';return
  }
  get('#dateHint').textContent='当天没有快照，请选择其他日期'
 }
 const watch=get('.watchNow')
 if(watch)watch.onclick=async()=>{
  watch.disabled=true
  try{
   const state=await (await fetch('/account/state',{cache:'no-store'})).json()
   if(!state.login){location.href='/account';return}
   const form=document.createElement('form')
   form.method='post';form.action='/account'
   for(const [name,value] of Object.entries({action:'watch',word:watch.dataset.word,csrf:state.csrf})){
    const input=document.createElement('input')
    input.type='hidden';input.name=name;input.value=value;form.append(input)
   }
   document.body.append(form);form.submit()
  }catch{watch.disabled=false;watch.textContent='暂时无法订阅，点击重试'}
 }
 const poster=get('#poster')
 if(poster){
  const title=get('.detail h1').textContent
  get('#shareLink').onclick=async e=>{
   const btn=e.currentTarget
   try{
    if(navigator.share)await navigator.share({title,url:location.href})
    else{await navigator.clipboard.writeText(location.href);btn.textContent='已复制链接'}
   }catch(err){if(err.name!=='AbortError')prompt('复制链接',location.href)}
  }
  poster.onclick=()=>{
   const canvas=document.createElement('canvas')
   canvas.width=1080;canvas.height=1350
   const c=canvas.getContext('2d'),meta=poster.dataset
   c.fillStyle='#102932';c.fillRect(0,0,1080,1350)
   c.fillStyle='#26d8bf';c.fillRect(76,86,20,60)
   c.font='bold 50px sans-serif';c.fillText(meta.brand,120,135,860)
   c.fillStyle='#f6faf9'
   c.beginPath();c.roundRect(64,230,952,860,32);c.fill()
   const tag=meta.source+'  ·  第 '+meta.rank+' 名'
   c.font='bold 34px sans-serif'
   const tagW=Math.min(820,c.measureText(tag).width+60)
   c.fillStyle='#e1f5f2';c.beginPath();c.roundRect(116,292,tagW,68,34);c.fill()
   c.fillStyle='#087873';c.fillText(tag,146,338,760)
   c.fillStyle='#12272f';c.font='bold 62px sans-serif'
   let line='',y=460
   for(const ch of title){
    if(c.measureText(line+ch).width>836){
     if(y>=760){line=line.slice(0,-1)+'…';break}
     c.fillText(line,120,y);line='';y+=86
    }
    line+=ch
   }
   c.fillText(line,120,y,836)
   const summary=(meta.summary||'').trim()
   if(summary&&summary!==title){
    c.fillStyle='#50666e';c.font='30px sans-serif'
    let sl='',sy=y+88,lines=0
    for(const ch of summary){
     if(c.measureText(sl+ch).width>836){
      c.fillText(sl,120,sy);sl='';sy+=46;if(++lines>=2)break
     }
     sl+=ch
    }
    if(sl&&lines<2)c.fillText(sl+(summary.length>40?'…':''),120,sy,836)
   }
   c.fillStyle='#99e4d9';c.font='36px sans-serif'
   c.fillText(meta.date+'  ·  '+location.host,76,1210,920)
   c.font='24px sans-serif';c.fillText(location.pathname,76,1270,920)
   const name='whatshot-'+meta.source.replace(/[\\/:*?"<>|\s]+/g,'-')+'-'+meta.rank+'.png'
   const finish=href=>{
    const link=document.createElement('a')
    link.download=name;link.href=href;link.click()
   }
   if(canvas.toBlob)canvas.toBlob(blob=>{
    if(!blob){finish(canvas.toDataURL());return}
    const url=URL.createObjectURL(blob);finish(url);setTimeout(()=>URL.revokeObjectURL(url),4000)
   })
   else finish(canvas.toDataURL())
  }
 }
 const path=location.pathname
 const active=path==='/boards'||path.startsWith('/board/')?'/news':path
 for(const a of document.querySelectorAll('.dock a'))if(a.pathname===active)a.setAttribute('aria-current','page')
})()

// Warm the browser HTTP cache, leaving navigation, history and CSP to the browser.
;(()=>{
 if(!document.body.hasAttribute('data-prepare'))return
 const mains=['/events','/news','/newsflash','/social','/gold','/topics','/digest',
  '/archive','/ai-timeline','/developers','/search','/saved','/events?ai=1',
  '/events?view=cross','/events?view=rising','/boards','/flash']
 const here=location.pathname+location.search
 function publicLink(url){
  if(url.origin!==location.origin||url.username||url.password)return
  const path=url.pathname,q=new URLSearchParams(url.search)
  if(path==='/search'&&url.search)return
  if(!mains.includes(path)&&path!=='/'&&
    !/^\/(board|item|topic|trend|archive|digest|feature|focus)\//.test(path))return
  for(const [k,v] of q)if(!['cat','page','days','ts','view','ai'].includes(k)||v.length>80)return
  return path+url.search
 }
 const nav=performance.getEntriesByType('navigation')[0]
 if(nav&&nav.transferSize===0&&nav.decodedBodySize>0&&location.pathname!=='/'&&publicLink(location)){
  fetch('/local-view',{method:'POST',headers:{'X-Whatshot-Path':location.pathname},
   cache:'no-store',priority:'low'}).catch(()=>{})
 }
 const slow=()=>navigator.connection?.saveData||['slow-2g','2g','3g'].includes(navigator.connection?.effectiveType)
 if(slow())return
 const seen=new Set([here]),priority=[],visible=[]
 const queue=[...mains]
 let busy=false,remaining=24,bytes=0,started=false,timer
 function promote(el,urgent){
  if(!el||el.hasAttribute('download')||el.relList.contains('external'))return
  const path=publicLink(el)
  if(!path||seen.has(path))return
  const list=urgent?priority:visible
  if(list.length<12&&!list.includes(path))list.push(path)
  if(urgent&&started&&!busy)schedule(60)
 }
 let hover
 document.addEventListener('pointerover',e=>{
  clearTimeout(hover)
  const link=e.target.closest('a[href]')
  if(link)hover=setTimeout(()=>promote(link,true),160)
 })
 document.addEventListener('pointerout',()=>clearTimeout(hover))
 document.addEventListener('focusin',e=>promote(e.target.closest('a[href]'),true))
 function nearby(){
  for(const link of document.querySelectorAll('main a[href]:not(details:not([open]) a)')){
   if(visible.length>=5)break
   const r=link.getBoundingClientRect()
   if(r.width&&r.top<innerHeight&&r.bottom>0&&r.left<innerWidth&&r.right>0)promote(link,false)
  }
 }
 function schedule(delay){
  clearTimeout(timer)
  if(document.hidden||!remaining||bytes>=6000000||slow())return
  timer=setTimeout(()=>{
   if(window.requestIdleCallback)requestIdleCallback(next,{timeout:1500})
   else next()
  },delay)
 }
 async function next(){
  if(busy||document.hidden||!remaining||bytes>=6000000||slow())return
  let path
  do{
   path=priority.shift()||queue.shift()||visible.shift()
   if(!path)return
  }while(seen.has(path))
  busy=true
  seen.add(path)
  remaining--
  const controller=new AbortController()
  const cancel=setTimeout(()=>controller.abort(),8000)
  const stop=()=>{if(document.hidden)controller.abort()}
  document.addEventListener('visibilitychange',stop)
  try{
   const res=await fetch(path,{mode:'same-origin',redirect:'error',priority:'low',
    signal:controller.signal,headers:{'X-Whatshot-Preload':'1'}})
   if(res.status===429||res.status===503)remaining=0
   if(res.ok&&res.body){
    const reader=res.body.getReader()
    for(;;){
     const {done,value}=await reader.read()
     if(done)break
     bytes+=value.byteLength
     if(bytes>=6000000){await reader.cancel();break}
    }
   }
  }catch{}finally{
   clearTimeout(cancel)
   document.removeEventListener('visibilitychange',stop)
   busy=false
   schedule(priority.length?150:1350)
  }
 }
 let scrollTimer
 addEventListener('scroll',()=>{
  clearTimeout(scrollTimer)
  scrollTimer=setTimeout(()=>{
   if(started&&!document.hidden&&remaining&&bytes<6000000){nearby();if(!busy)schedule(450)}
  },500)
 },{passive:true})
 document.addEventListener('visibilitychange',()=>{if(started&&!document.hidden)schedule(1200)})
 setTimeout(()=>{started=true;nearby();schedule(150)},1400)
})()
