const $=s=>document.querySelector(s)
const themeKey=document.body.classList.contains("admin")?"adminTheme":"theme"
const sysDark=matchMedia("(prefers-color-scheme:dark)")
const isDark=()=>{
 const pref=localStorage[themeKey]||localStorage.theme
 return pref?pref==="dark":sysDark.matches
}
const theme=()=>{
 const dark=isDark()
 document.documentElement.classList.toggle("dark",dark)
 document.documentElement.classList.toggle("light",!dark)
 const btn=$("#theme")
 if(btn){btn.textContent=dark?"☼":"☾";btn.setAttribute("aria-pressed",String(dark))}
}
theme()
sysDark.addEventListener("change",()=>{if(!(localStorage[themeKey]||localStorage.theme)){theme();draw()}})
$("#theme").onclick=()=>{localStorage[themeKey]=isDark()?"light":"dark";theme();draw()}
if($("#adminTheme"))$("#adminTheme").onclick=()=>$("#theme").click()
function menu(open){
 $("header").classList.toggle("open",open)
 $("#menu").setAttribute("aria-expanded",String(open))
}
$("#menu").onclick=()=>menu(!$("header").classList.contains("open"))
document.addEventListener("keydown",e=>{
 if(e.key==="Escape")menu(false)
 if(e.key==="/"&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!e.target.isContentEditable&&!/INPUT|TEXTAREA|SELECT/.test(e.target.tagName)){
  e.preventDefault()
  const box=$('input[type="search"]')
  if(box)box.focus()
  else location.href="/search"
 }
})
document.addEventListener("click",e=>{if(!e.target.closest("header"))menu(false)})
if($("#boardFilter")){
 const links=document.querySelectorAll("details .links a")
 $("#boardFilter").oninput=e=>{
  const term=e.target.value.trim().toLowerCase()
  let n=0
  for(const link of links){
   link.hidden=!link.textContent.toLowerCase().includes(term)
   if(!link.hidden)n++
  }
  $("#boardCount").textContent="　"+n+" 个榜单"
 }
}
function tick(){
 const now=new Date()
 $("time").textContent=(innerWidth>960?now.toLocaleDateString("sv-SE")+"\n":"")+now.toTimeString().slice(0,8)
}
tick();setInterval(tick,1000)
async function shelves(){
 const buttons=document.querySelectorAll("[data-fav],[data-follow]")
 if(!buttons.length&&!$("#saved"))return
 const response=await fetch("/account/state",{cache:"no-store"})
 if(!response.ok)throw Error("无法读取收藏")
 const state=await response.json()
 let local={}
 try{local=JSON.parse(localStorage.favorites||"{}")||{}}catch{}
 const saved=state.login?state.saved:local
 async function change(action,id,add){
  const result=await fetch("/account",{method:"POST",body:new URLSearchParams({action,id,add:add?"1":"0",csrf:state.csrf})})
  if(!result.ok)throw Error("请检查登录状态或刷新后重试")
 }
 function drawButtons(){
  for(const el of buttons){
   const fav=el.hasAttribute("data-fav")
   const id=fav?el.dataset.fav:el.dataset.follow
   const list=fav?saved:state.follow
   const active=Object.hasOwn(list,id)
   el.textContent=fav?(active?"★":"☆"):(active?"已关注":"＋ 关注")
   el.setAttribute("aria-pressed",String(active))
   el.onclick=async()=>{
    if(!state.login&&!fav){location.href="/account";return}
    el.disabled=true
    try{
     if(state.login)await change(fav?"saved":"follow",id,!active)
     if(active)delete list[id];else list[id]=el.dataset.name||id
     if(!state.login)localStorage.favorites=JSON.stringify(saved)
     if(!fav&&location.pathname==="/account")location.reload()
     drawButtons()
    }catch(e){alert(e.message)}finally{el.disabled=false}
   }
  }
 }
 drawButtons()
 if($("#saved")){
  for(const [id,name] of Object.entries(saved)){
   const a=document.createElement("a");a.href="/board/"+encodeURIComponent(id);a.textContent=name;$("#saved").append(a)
  }
  if(!$("#saved").children.length)$("#saved").textContent=state.login?"暂无账号收藏，点击榜单旁的 ☆ 添加。":"游客收藏保存在本机，登录后可手动导入。"
  const pending=Object.keys(local).filter(id=>!Object.hasOwn(saved,id))
  if(state.login&&pending.length){
   $("#merge").hidden=false
   $("#merge").onclick=async e=>{
    e.target.disabled=true
    let failed=0
    for(const id of pending)try{await change("saved",id,true)}catch{failed++}
    if(failed)alert(failed+" 个榜单未能导入，本机收藏已保留")
    location.reload()
   }
  }
 }
}
window.addEventListener("pageshow",e=>{
 if(e.persisted&&["/account","/saved"].includes(location.pathname))location.reload()
})
shelves().catch(e=>{if($("#saved"))$("#saved").textContent=e.message})
for(const field of document.querySelectorAll("#day,#history"))field.onchange=e=>location.search="?ts="+e.target.value
if($("#source")){
 const select=$("#source"),fields=$("#edit").elements
 function choose(){
  const src=JSON.parse(select.selectedOptions[0].dataset.source||'{"section":"boards","cat":"综合","pos":10,"enabled":1}')
  for(const key of ["id","name","section","cat","pos","url"])fields[key].value=src[key]??""
  fields.seconds.value=src.seconds||0;fields.pinned.checked=!!src.pinned
  fields.enabled.checked=!!src.enabled;fields.url.disabled=!!src.id;fields.url.required=!src.id;fields.action.hidden=!src.enabled||!src.id
  if($("#typeWrap"))$("#typeWrap").hidden=!!src.id
  for(const jf of document.querySelectorAll(".jsonField"))jf.hidden=!!src.id||fields.source_type?.value!=="json"
 }
 if(fields.source_type)fields.source_type.onchange=()=>{
  for(const jf of document.querySelectorAll(".jsonField"))jf.hidden=fields.source_type.value!=="json"
 }
 select.value=new URLSearchParams(location.search).get("edit")||""
 if(select.selectedIndex<0)select.selectedIndex=0
 choose();select.onchange=choose
 let state=""
 function matches(){
  return [...select.options].filter(o=>o.value&&!o.hidden).map(o=>o.value)
 }
 function count(){
  const n=matches().length
  $("#matches").textContent="匹配 "+n+" 个榜单"
  for(const b of document.querySelectorAll("#batch button"))b.disabled=!n
 }
 count()
 $("#batch").onsubmit=e=>{
  const ids=matches()
  if(!ids.length||!confirm("确认"+e.submitter.textContent+"当前匹配的 "+ids.length+" 个榜单？"))return e.preventDefault()
  $("#batch input[name=ids]").value=JSON.stringify(ids)
 }

 function filter(){
  const term=$("#filter").value.trim().toLowerCase()
  for(const o of select.options){
   if(!o.value)continue
   if(!o.dataset.state){
    const x=JSON.parse(o.dataset.source)
    o.dataset.state=!x.enabled?"disabled":x.error?"failed":x.attempt?"success":"pending"
   }
   o.hidden=!o.text.toLowerCase().includes(term)||!!state&&state!==o.dataset.state
  }
  count()
  select.selectedIndex=term||state?[...select.options].findIndex(o=>o.value&&!o.hidden):0
  if(select.selectedIndex<0)select.selectedIndex=0
  choose()
 }
 $("#filter").oninput=filter
 for(const btn of document.querySelectorAll(".health button")){
  btn.onclick=()=>{
   state=state===btn.dataset.state?"":btn.dataset.state
   for(const b of document.querySelectorAll(".health button"))b.setAttribute("aria-pressed",String(b.dataset.state===state))
   $("#filter").value=""
   filter()
   $("#filter").focus()
  }
 }
 const initState=new URLSearchParams(location.search).get("state")
 if(initState){
  const btn=document.querySelector('.health button[data-state="'+initState+'"]')
  if(btn)btn.click()
 }
}
const chart=$("canvas")
const all=chart?JSON.parse(chart.dataset.points):[]
const brandsData=chart?.dataset.brands?JSON.parse(chart.dataset.brands):[]
const brandColors=["#e5486f","#178aff","#11ae8b","#9b59b6","#e67e22","#2c3e50"]
const detail=!!$("#range")
let series=Number($('[data-series][aria-pressed="true"]')?.dataset.series||1)
let visible=[],positions=[],active=-1
function selectedBrands(){
 return [...document.querySelectorAll("#goldBrands input:checked")].map(i=>i.value)
}
function label(t){
 if(typeof t==="string")return t.slice(5)
 const d=new Date(t*1000+8*3600000).toISOString()
 return d.slice(5,10)+" "+d.slice(11,16)
}
function fmtNum(n){
 if(series===2)return "第 "+Math.round(n)+" 名"
 if(Math.abs(n)>=1e8)return (n/1e8).toFixed(1)+"亿"
 if(Math.abs(n)>=1e4)return (n/1e4).toFixed(1)+"万"
 return String(+n.toFixed(2))
}
function draw(){
 if(!chart)return
 const w=chart.clientWidth,h=chart.clientHeight,d=devicePixelRatio||1
 if(!w||!h)return
 chart.width=w*d;chart.height=h*d
 const ctx=chart.getContext("2d")
 ctx.scale(d,d)
 ctx.font="12px system-ui"
 const days=Number($("#range")?.value||0)
 const cutoff=Date.now()/1000-days*86400
 visible=all.filter(p=>(!days||p[0]>=cutoff)&&Number.isFinite(p[series]))
 const output=$("#reading")
 if(!visible.length){
  if(output)output.textContent="该时段暂无记录"
  return
 }
 const v=visible.map(p=>p[series])
 const picked=selectedBrands()
 const brandMap=Object.fromEntries(brandsData.map(b=>[b.name,Object.fromEntries(b.points)]))
 const extraVals=picked.flatMap(name=>visible.map(p=>brandMap[name]?.[p[0]]).filter(Number.isFinite))
 const lo=Math.min(...v,...extraVals),hi=Math.max(...v,...extraVals)
 const times=visible.map(p=>typeof p[0]==="number"?p[0]:Date.parse(p[0]))
 const span=times.at(-1)-times[0]
 const steps=hi===lo?0:series===2?Math.min(4,hi-lo):4
 const top=18,bottom=h-32,left=76,right=w-12
 const y=n=>hi===lo?(bottom+top)/2:top+(bottom-top)*(series===2?n-lo:hi-n)/(hi-lo)
 const ink=getComputedStyle(document.documentElement).getPropertyValue("--mut")
 for(let i=0;i<=steps;i++){
  const value=lo+(hi-lo)*i/(steps||1)
  const n=series===2?Math.round(value):value
  ctx.fillStyle=ink
  ctx.fillText(fmtNum(n),1,y(n)+4)
  ctx.globalAlpha=.23;ctx.fillRect(left,y(n),right-left,1);ctx.globalAlpha=1
 }
 ctx.fillText(label(visible[0][0]),left,h-6)
 if(span&&right-left>160){
  ctx.textAlign="right";ctx.fillText(label(visible.at(-1)[0]),right,h-6)
  ctx.textAlign="left"
 }
 positions=times.map(t=>span?left+(t-times[0])/span*(right-left):(left+right)/2)
 const color=detail?"#079da5":"#b87d0a"
 if(positions.length>1){
  const grad=ctx.createLinearGradient(0,top,0,bottom)
  grad.addColorStop(0,detail?"rgba(7,157,165,0.22)":"rgba(184,125,10,0.22)")
  grad.addColorStop(1,"rgba(0,0,0,0)")
  ctx.fillStyle=grad
  ctx.beginPath()
  ctx.moveTo(positions[0],bottom)
  positions.forEach((x,i)=>ctx.lineTo(x,y(v[i])))
  ctx.lineTo(positions.at(-1),bottom)
  ctx.closePath();ctx.fill()
 }
 ctx.strokeStyle=ctx.fillStyle=color
 ctx.lineWidth=2.2;ctx.beginPath()
 positions.forEach((x,i)=>ctx.lineTo(x,y(v[i])))
 ctx.stroke()
 if(v.length<60)positions.forEach((x,i)=>{ctx.beginPath();ctx.arc(x,y(v[i]),3,0,2*Math.PI);ctx.fill()})
 const j=active<0?visible.length-1:Math.min(active,visible.length-1)
 ctx.save();ctx.setLineDash([4,4]);ctx.globalAlpha=.35;ctx.beginPath();ctx.moveTo(positions[j],top);ctx.lineTo(positions[j],bottom);ctx.stroke();ctx.restore()
 ctx.beginPath();ctx.arc(positions[j],y(v[j]),5,0,2*Math.PI);ctx.fill()
 const legend=$("#goldLegend")
 if(legend){
  legend.replaceChildren()
  picked.forEach((name,idx)=>{
   const col=brandColors[idx%brandColors.length]
   ctx.strokeStyle=col;ctx.lineWidth=2;ctx.beginPath();let started=false
   visible.forEach((p,i)=>{
    const val=brandMap[name]?.[p[0]]
    if(Number.isFinite(val)){if(!started){ctx.moveTo(positions[i],y(val));started=true}else ctx.lineTo(positions[i],y(val))}
   })
   ctx.stroke()
   const tag=document.createElement("span");tag.style.color=col;tag.textContent="● "+name;legend.append(tag)
  })
 }
 if(output)output.textContent=label(visible[j][0])+"　"+(series===2?"第 "+v[j]+" 名":chart.dataset.unit+" "+v[j].toLocaleString("zh-CN"))+(v.length===1?" · 仅一次记录":"")
}
for(const box of document.querySelectorAll("#goldBrands input"))box.onchange=draw
if(detail){
 for(const btn of document.querySelectorAll("[data-series]"))btn.onclick=()=>{
  series=Number(btn.dataset.series)
  for(const other of document.querySelectorAll("[data-series]"))other.setAttribute("aria-pressed",String(btn===other))
  active=-1;draw()
 }
 $("#range").onchange=()=>{active=-1;draw()}
 chart.onpointerdown=chart.onpointermove=e=>{
  if(!visible.length)return
  const x=e.clientX-chart.getBoundingClientRect().left
  const next=positions.reduce((j,n,i)=>Math.abs(x-n)<Math.abs(x-positions[j])?i:j,0)
  if(active!==next){active=next;draw()}
 }
 chart.onkeydown=e=>{
  if(!visible.length||!["ArrowLeft","ArrowRight"].includes(e.key))return
  e.preventDefault()
  active=Math.max(0,Math.min(visible.length-1,(active<0?visible.length-1:active)+(e.key==="ArrowLeft"?-1:1)))
  draw()
 }
}
let resizeRaf
draw();window.addEventListener("resize",()=>{cancelAnimationFrame(resizeRaf);resizeRaf=requestAnimationFrame(draw)})
if($(".home .lead")&&!$(".home .tape a")){
 let checks=0
 const poll=setInterval(async()=>{
  if(document.hidden||$("#customize")?.open)return
  if(++checks>=8){
   clearInterval(poll)
   $(".home .lead").textContent="还没有榜单数据，请稍后刷新。"
  }
  try{
   const response=await fetch("/",{cache:"no-store",signal:AbortSignal.timeout(10000)})
   if(response.ok && (await response.text()).includes('class="lead" href="/item/')){
    clearInterval(poll)
    location.reload()
   }
  }catch{}
 },15000)
}


for(const img of document.querySelectorAll("img.platform")){
 const show=()=>{if(img.naturalWidth)img.parentElement.classList.add("loaded")}
 img.addEventListener("load",show)
 if(img.complete)show()
}

if($("#push"))$("#push").onsubmit=e=>{if(!confirm(e.submitter.textContent+"，确认提交本站公开网址？"))e.preventDefault()}
for(const btn of document.querySelectorAll("[data-copy]")){
 btn.onclick=async()=>{
  const text=btn.dataset.copy||""
  try{
   await navigator.clipboard.writeText(text)
   const old=btn.textContent;btn.textContent="已复制";setTimeout(()=>{btn.textContent=old},1800)
  }catch{prompt("复制内容",text)}
 }
}

const coverImage=document.querySelector("img.cover")
if(coverImage){
 coverImage.onerror=()=>{coverImage.hidden=true}
 if(coverImage.complete&&!coverImage.naturalWidth)coverImage.hidden=true
}

if(document.querySelector('#queueLive')){
 const live=document.querySelector('#queueLive')
 async function updateJobs(){
  try{
   if(!document.hidden&&!live.contains(document.activeElement)){
    const r=await fetch('/admin?tab=queue&progress=1',{cache:'no-store'})
    if(r.ok){
     const next=new DOMParser().parseFromString(await r.text(),'text/html').querySelector('#queueLive')
     if(next&&!live.contains(document.activeElement)&&!live.querySelector('button:hover'))live.replaceChildren(...next.childNodes)
    }
   }
  }catch{ /* 下一轮重试，保留上次进度 */ }finally{setTimeout(updateJobs,5000)}
 }
 setTimeout(updateJobs,5000)
}
