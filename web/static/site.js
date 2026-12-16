const $=s=>document.querySelector(s)
const theme=()=>document.documentElement.classList.toggle("dark",localStorage.theme==="dark")
theme()
$("#theme").onclick=()=>{localStorage.theme=localStorage.theme==="dark"?"light":"dark";theme();draw()}
$("#menu").onclick=()=>$("header").classList.toggle("open")
function tick(){
 const now=new Date()
 $("time").textContent=(innerWidth>960?now.toLocaleDateString("sv-SE")+"\n":"")+now.toTimeString().slice(0,8)
}
tick();setInterval(tick,1000)
const saved=JSON.parse(localStorage.favorites||'{}')
for(const el of document.querySelectorAll("[data-fav]")){
 const id=el.dataset.fav
 const update=()=>el.textContent=saved[id]?"★":"☆"
 update()
 el.onclick=()=>{if(saved[id])delete saved[id];else saved[id]=el.dataset.name;localStorage.favorites=JSON.stringify(saved);update()}
}
if($("#saved")){
 for(const [id,name] of Object.entries(saved)){
  const a=document.createElement("a");a.href="/board/"+encodeURIComponent(id);a.textContent=name;$("#saved").append(a)
 }
 if(!$("#saved").children.length)$("#saved").textContent="点击榜单旁的 ☆ 即可收藏，收藏保存在当前浏览器。"
}
if($("#history"))$("#history").onchange=e=>location.search="?ts="+e.target.value
if($("#source")){
 const select=$("#source"),fields=$("#edit").elements
 function choose(){
  const src=JSON.parse(select.selectedOptions[0].dataset.source||'{"section":"boards","cat":"综合","pos":10,"enabled":1}')
  for(const key of ["id","name","section","cat","pos","url"])fields[key].value=src[key]??""
  fields.enabled.checked=!!src.enabled;fields.url.disabled=!!src.id;fields.url.required=!src.id;fields.action.hidden=!src.enabled||!src.id
 }
 select.value=new URLSearchParams(location.search).get("edit")||""
 if(select.selectedIndex<0)select.selectedIndex=0
 choose();select.onchange=choose
 $("#filter").oninput=e=>{
  const term=e.target.value.toLowerCase()
  for(const o of select.options)o.hidden=!!o.value&&!o.text.toLowerCase().includes(term)
  select.selectedIndex=term?[...select.options].findIndex(o=>o.value&&!o.hidden):0
  if(select.selectedIndex<0)select.selectedIndex=0
  choose()
 }
}
function draw(){
 const c=$("canvas")
 if(!c)return
 const data=JSON.parse(c.dataset.points),v=data.map(x=>x[1]),lo=Math.min(...v),hi=Math.max(...v)
 const w=c.clientWidth,h=c.clientHeight,d=devicePixelRatio
 c.width=w*d;c.height=h*d
 const ctx=c.getContext("2d");ctx.scale(d,d);ctx.font="12px system-ui";ctx.fillStyle="#8995a3"
 for(let i=0;i<=4;i++){
  const y=16+i*40;ctx.fillText((hi-(hi-lo)*i/4).toFixed(1),0,y+4)
  ctx.fillRect(75,y,w-85,.4)
 }
 ctx.strokeStyle=ctx.fillStyle="#09a6aa";ctx.lineWidth=2;ctx.beginPath()
 data.forEach(([ts,n],i)=>{
  const x=80+i*(w-95)/Math.max(1,v.length-1),y=16+(hi-n)*160/(hi-lo||1)
  ctx.lineTo(x,y);ctx.fillRect(x-2,y-2,4,4)
 })
 ctx.stroke();ctx.fillText(data.length===1?"已记录 1 次，等待下次采集":"早 → 晚 · 共 "+data.length+" 次采集",78,h-6)
}
draw();window.addEventListener("resize",draw)
if($(".home .lead")&&!$(".home .tape a"))setTimeout(()=>location.reload(),15000)

