// Independent from the HUD. Keys always include project, origin and call; a detail pins a run.
import {createMailbox} from './workbench-messages.js';
const $ = id => document.getElementById(id);
function el(tag,cls='',text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
function group(tag,cls,...children) {
  const n=el(tag,cls);
  for (const kid of children) if (kid!=null) n.append(kid);
  return n;
}
const box=(cls,...items)=>group('div',cls,...items);
const span=(cls,...items)=>group('span',cls,...items);
const ns='http://www.w3.org/2000/svg';
function vector(tag,attrs){
  const n=document.createElementNS(ns,tag);
  for(const [key,val] of Object.entries(attrs)) n.setAttribute(key,val);
  return n;
}
const shapes={
  panel:'M3 4h18v16H3zM9 4v16', inbox:'M4 5h16l2 10v5H2v-5zM2 14h6l1 3h6l1-3h6M8 9h8',
  message:'M5 4h14q2 0 2 2v10q0 2-2 2h-9l-6 4v-4q-2 0-2-2V6q0-2 3-2ZM7 9h10M7 13h6',
  write:'M13 5H5Q3 5 3 7v12q0 2 2 2h12q2 0 2-2v-7M15.5 5.5l3 3M9 15l1-4 8-8q1-1 2 0l1 1q1 1 0 2l-8 8Z',
  list:'M4 5h.5M4 12h.5M4 19h.5M9 5h12M9 12h12M9 19h12',
  board:'M3 4h18v16H3ZM9 4v16M15 4v16', graph:'M3 3h6v5H3zM15 16h6v5h-6zM3 16h6v5H3zM6 8v8M6 11h12v5',
  branch:'M6 3v13M9 19a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM21 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0ZM6 16q0-4 6-4t6-3',
  folder:'M3 6q0-2 2-2h5l2 3h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2z',
  layers:'M12 3 2 8l10 5 10-5ZM2 12l10 5 10-5M2 16l10 5 10-5',
  fold:'m8 4 4 4 4-4M8 20l4-4 4 4',
  right:'m9 5 7 7-7 7', left:'m15 5-7 7 7 7',
  search:'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6',
  device:'M3 4h18v13H3zM12 17v4M8 21h8',
  person:'M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0ZM4 21a8 6 0 0 1 16 0',
  calendar:'M3 5h18v16H3zM3 10h18M8 3v4m8-4v4M8 14h1m3 0h1m3 0h1m-9 3h1m3 0h1',
  filter:'M3 5h18l-7 8v6l-4 2v-8Z',sort:'M7 3v18m-4-4 4 4-4-4M12 5h9m-9 5h6m-6 5h3',
  refresh:'M20 12a8 8 0 1 1-2-5l2 2m0-6v6h-6',close:'M5 5l14 14M19 5 5 19',
  circle:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Z', copy:'M8 8h12v13H8zM4 16H3V3h12v1',
  check:'m5 12 5 5 9-10', tick:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0Zm-13 0 3 3 5-6',
  error:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v6m0 3v.4',
  clock:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l4 2',
  play:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM10 8l6 4-6 4z',
  dot:'M18 12a6 6 0 1 1-12 0 6 6 0 1 1 12 0Z',
  link:'m9 15 6-6M9 8l3-3a5 5 0 0 1 7 7l-3 3M15 16l-3 3a5 5 0 0 1-7-7l3-3',
  file:'M5 3h9l5 5v13H5ZM14 3v6h5M9 13h6M9 17h4',
  repeat:'m16 2 4 4-4 4M4 12V9q0-3 3-3h13M8 22l-4-4 4-4m12-2v3q0 3-3 3H4',
  arrow:'M3 12h17m-6-6 6 6-6 6', box:'M3 7l9-4 9 4v11l-9 4zM3 7l9 4 9-4m-9 4v11',
};
function icon(id) {
  const n=vector('svg',{viewBox:'0 0 24 24',class:'icon','aria-hidden':'true',focusable:'false'});
  n.append(vector('path',{d:shapes[id] || shapes.circle}));
  return n;
}
document.querySelectorAll('[data-icon]').forEach(n=>n.prepend(icon(n.dataset.icon)));
function button(label,fn,cls='',symbol) {
  const btn=el('button',cls,label);
  btn.type='button';
  if (symbol) btn.prepend(icon(symbol));
  btn.addEventListener('click',fn);
  return btn;
}
function label(n,text) {
  n.title=text;
  n.setAttribute('aria-label',text);
  return n;
}
const iconButton=(name,text,fn)=>label(button('',fn,'icon-only',name),text);
function keyed(n,key) {
  n.dataset.key=key;
  return n;
}
const taskKey=t=>[t.project,t.origin,t.call_id].join(':');
const roundKey=t=>taskKey(t)+':'+(t.run_id||'');
const treeKey=t=>t.project+':'+t.id;
const short=id=>id?.split('_').pop()?.slice(-8) || '—';
const tag=id=>id?.replace(/^node_/,'').slice(0,8) || '';
const number=n=>String(n).padStart(2,'0');
function stamp(epoch,day='auto') {
  if (!epoch) return '—';
  const d=new Date(epoch*1000);
  const same=d.toDateString()===new Date().toDateString();
  const hm=number(d.getHours())+':'+number(d.getMinutes());
  const md=number(d.getMonth()+1)+'-'+number(d.getDate());
  return day==='full' ? [d.getFullYear()+'-'+md,hm+':'+number(d.getSeconds())].join(' ')
    : day==='short' || (same&&day==='auto') ? hm : md+' '+hm;
}
function clock(epoch) {
  const t=el('time','',stamp(epoch));
  if (epoch) {t.dateTime=new Date(epoch*1000).toISOString(); t.title=stamp(epoch,'full')}
  return t;
}
function duration(t) {
  let s=t.duration;
  if (s==null&&t.execution==='运行中'&&t.started) s=Date.now()/1000-t.started;
  if (s==null||s<0) return '—';
  s=Math.floor(s);
  return (s>=3600?Math.floor(s/3600)+' 小时 ':'')+(s>=60?Math.floor(s/60)%60+' 分 ':'')+s%60+' 秒';
}
const modes={tasks:[['list','列表','list'],['board','看板','board'],['graph','依赖','graph']],
             trees:[['list','表格','list'],['map','关系图','branch']],messages:[]};
const names={tasks:'任务',trees:'工作树',messages:'消息'};
const lanes={plan:'待规划',develop:'开发中',verify:'验证中',approve:'等待审批',done:'已完成'};
const risks={blocked:0,error:1,unknown:2,resource:3,waiting:4,active:5,idle:6,ok:7};
const tones={blocked:'wait',error:'bad',resource:'bad',unknown:'wait',waiting:'wait',active:'active',ok:'good',idle:'muted'};
const stateChoices={
 tasks:[['focus','需关注'],['blocked','阻塞'],['error','错误 / 超时'],['unknown','未知'],['resource','资源不足'],
        ['active','运行中'],['waiting','等待处理'],['verify','待验证'],['approve','待审批'],['ok','已通过'],['idle','待派']],
 trees:[['busy','占用中'],['conflict','占用冲突'],['dirty','有修改'],['clean','干净'],['missing','缺失'],['removed','已清理'],['stale','待更新'],['blocked','已阻断']],
 messages:[['open','处理中'],['attention','需核对'],['received','已送达'],['reply','已回复'],['picked','已查收'],['accepted','通过']],
};
const small=matchMedia('(max-width:1000px)');
const sheet=matchMedia('(max-width:1180px)');
const state={
  data:null, view:'tasks', mode:{tasks:'list',trees:'list',messages:'list'}, query:'', group:null,
  taskMap:new Map(),treeMap:new Map(),groups:new Map(),projectMap:new Map(),deviceMap:new Map(),people:new Map(),
  open:new Set(),closed:new Set(),expanded:70,selection:null,detail:null,back:null,returnKey:null,
  version:0,loaded:false,more:false,request:0,renderVersion:'',filters:{},last:null,
};
const content=$('content'),inspector=$('inspector'),side=$('sidebar');
const spaces=id=>state.projectMap.get(id)?.name||id||'未归属';
const actorName=id=>state.people.get(id)?.name||id||'未指定';
function nodeName(id) {
  if (!id || id==='local') return '本机';
  const row=state.deviceMap.get(id);
  return (row?.label||'设备')+' · '+tag(id);
}
function byRef(pid,ref) {
  return ref ? state.taskMap.get(taskKey({...ref,project:pid})) : null;
}
function exactTask(t) {
  if(!t) return null;
  const task=state.taskMap.get(taskKey(t));
  if(!task) return null;
  if(!t.run_id) return task.run_id?null:task;
  const cycle=task.runs.find(r=>r.run_id===t.run_id);
  return cycle ? {...task,...cycle} : null;
}
const linkedTree=t=>state.treeMap.get(roundKey(t));
const contains=(text,q)=>String(text??'').toLocaleLowerCase().includes(q);
function marked(text,cls='') {
  const out=el('span',cls+' ell');
  const value=String(text||'—'),q=state.query,i=q?value.toLocaleLowerCase().indexOf(q):-1;
  out.title=value;
  if(i<0) out.textContent=value;
  else out.append(value.slice(0,i),el('mark','',value.slice(i,i+q.length)),value.slice(i+q.length));
  return out;
}
function status(value,caption='') {
  const groups=[
    ['bad','error',['超时','错误','已撤权','拒绝','已阻断','已过期','缺失','占用冲突','失败']],
    ['wait','clock',['需修改','待查收','待审批','中止请求','排队中','有修改','待更新','离线','未知','待核对','等待执行者读取']],
    ['good','tick',['通过','已合并','已回复','已送达']],
    ['active','play',['运行中','启动中','传输中','校验中','占用中','验证中']],
    ['muted','circle',['未交付','未验证','待派','待接单','已清理','已中止']],
  ];
  const [color,symbol]=groups.find(g=>g[2].includes(value))||['','check'];
  return span('badge '+color,caption?el('span','mini-label',caption):null,icon(symbol),value||'未知');
}

// A decoded source can cost far more than its PNG. Check the IHDR before decoding,
// serialize large originals, and share only a small thumbnail among matching rows.
const pictures=new Map();
const pictureBytes=8*1024*1024;
let pictureQueue=Promise.resolve();
async function readPicture(id) {
  let bitmap;
  try {
    const key=id==='cursor-cli'?'cursor':id;
    const signal=globalThis.AbortSignal?.timeout?.(10000);
    const resp=await fetch('/assets/'+encodeURIComponent(key)+'.png',{signal});
    if(!resp.ok || Number(resp.headers.get('Content-Length'))>pictureBytes) {
      await resp.body?.cancel();
      return null;
    }
    const blob=await resp.blob();
    if(blob.type!=='image/png' || blob.size<33 || blob.size>pictureBytes) return null;
    const header=new DataView(await blob.slice(0,24).arrayBuffer());
    if(header.getUint32(0)!==0x89504e47 || header.getUint32(4)!==0x0d0a1a0a ||
       header.getUint32(8)!==13 || header.getUint32(12)!==0x49484452) return null;
    const w=header.getUint32(16),h=header.getUint32(20),side=Math.min(w,h);
    if(!side || w>4096 || h>4096 || w*h>8*1024*1024) return null;
    bitmap=await createImageBitmap(blob,Math.floor((w-side)/2),Math.floor((h-side)/2),side,side,
      {resizeWidth:64,resizeHeight:64,resizeQuality:'high'});
    const c=el('canvas'); c.width=c.height=64;
    const ctx=c.getContext('2d');
    ctx.imageSmoothingQuality='high';
    ctx.drawImage(bitmap,0,0,64,64);
    return c;
  } catch {return null}
  finally {bitmap?.close?.()}
}
function avatar(id) {
  const person=state.people.get(id);
  const initial=person?.short || id?.slice(0,2) || '—';
  const out=span('avatar',span('',initial));
  out.dataset.initial=initial;
  out.setAttribute('aria-hidden','true');
  if(!person) return out;
  if(!pictures.has(id)) {
    const pending=pictureQueue.then(()=>readPicture(id));
    pictures.set(id,pending);
    pictureQueue=pending.then(c=>{
      if(!c && pictures.get(id)===pending) pictures.set(id,null);
    });
  }
  pictures.get(id)?.then(c=>{
    if(!c || !out.isConnected) return;
    const tile=c.cloneNode(false);
    const ctx=tile.getContext('2d');
    if(!ctx) return;
    ctx.drawImage(c,0,0);
    out.replaceChildren(tile);
  });
  return out;
}
function actor(t,compact=false) {
  const where=nodeName(t.device),live=t.device_status||'待核对';
  const remote=!!t.device&&t.device!=='local';
  const place=remote?live+' · '+where:where;
  // Reserve the short device id even when two machines use the same label.
  const device=remote?span('note device-line',span('device-live',live),
      marked('· '+(state.deviceMap.get(t.device)?.label||'设备'),'device-name'),
      span('device-tag','· '+tag(t.device))):marked(place,'note');
  const n=span('actor',avatar(t.agent),span('owner-text',marked(t.agent,'actor-name'),
      compact?null:device));
  n.title=actorName(t.agent)+' ('+t.agent+') · '+place+' · '+(t.device||'local');
  return n;
}
function empty(symbol,title,text,action=null){
  return box('empty',icon(symbol),el('h2','',title),el('p','',text),action);
}
let toastTimer=0;
function toast(text) {
  const n=$('toast'); n.textContent=text; n.hidden=false;
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>n.hidden=true,2600);
}
async function copyValue(value) {
  try{
    await navigator.clipboard.writeText(String(value));
    toast('已复制');
  }catch{
    const src=el('textarea'); src.value=value;
    const active=document.activeElement;
    document.body.append(src);
    src.select();
    let ok=false;
    try{ok=document.execCommand('copy')}catch{}
    src.remove();
    active?.focus({preventScroll:true});
    toast(ok?'已复制':'未能复制，请选中文字手动复制。');
  }
}
function copy(value,shortText,cls='copy') {
  const b=button('',()=>copyValue(value),cls);
  b.append(span('',shortText||value),icon('copy'));
  return label(b,'复制 '+value);
}
async function api(endpoint,args={},opts={}) {
  const url=new URL('/api/workbench/'+endpoint,location.origin);
  for(const [key,val] of Object.entries(args)) if(val!==null && val!==undefined && val!=='') url.searchParams.set(key,val);
  const ctl=new AbortController(),timeout=setTimeout(()=>ctl.abort(),18000);
  try{
    const res=await fetch(url,{cache:'no-store',signal:ctl.signal,...opts,headers:{'X-Collab-View':'workbench',...opts.headers}});
    const data=await res.json();
    if(!res.ok||!data.ok) throw Object.assign(new Error(data.error || '无法读取工作台。'),{status:res.status});
    return data;
  }catch(e){
    if(e.name==='AbortError'||e instanceof TypeError||e instanceof SyntaxError)
      throw new Error('无法连接本机 Collab，检查服务后再刷新。');
    throw e;
  }finally{clearTimeout(timeout)}
}
function notice(text,error=false) {
  const n=$('notice'); n.hidden=!text; n.textContent=text;
  n.classList.toggle('danger',!!error);
}
function activeKey(value,root=document){
  if(!value) return null;
  return root.querySelector('[data-key="'+CSS.escape(value)+'"]');
}
function replaceAnchored(root,children,{reset=false}={}){
  const active=root.contains(document.activeElement)?document.activeElement.dataset.key:null;
  const prior=root.scrollTop,left=root.scrollLeft,top=root.getBoundingClientRect().top;
  let anchor=null,offset=0;
  if(!reset&&prior>0) {
    const row=[...root.querySelectorAll('[data-stable]')].find(n=>n.getBoundingClientRect().top>=top);
    if(row) {anchor=row.dataset.key;offset=row.getBoundingClientRect().top-top}
  }
  root.replaceChildren(...children);
  root.scrollTop=reset?0:prior; root.scrollLeft=reset?0:left;
  const newRow=activeKey(anchor,root);
  if(newRow) root.scrollTop+=newRow.getBoundingClientRect().top-top-offset;
  if(active) (activeKey(active,root)||root).focus({preventScroll:true});
}

// Keep references to the exact round for a search hit on an older execution.
function matchedRound(t) {
  if(!state.query) return null;
  return [...t.runs].reverse().find(r=>[r.run_id,r.delivery_id,r.snapshot_id,linkedTree({...t,...r})?.branch].some(x=>contains(x,state.query)));
}
function pickRound(t) {
  const r=matchedRound(t);
  if(!r||r.run_id===t.run_id) return t;
  return {...t,...r,prior:true};
}
function taskMatch(t,{ignoreScope=false}={}) {
  const f=state.filters,q=state.query;
  if(!ignoreScope && ((f.project&&t.project!==f.project)||(state.group&&t.group_id!==state.group))) return false;
  if(f.agent && t.agent!==f.agent) return false;
  if(f.device && t.device!==f.device && t.peer!==f.device) return false;
  if(f.period&&t.created<Date.now()/1000-86400*Number(f.period)) return false;
  if(f.state && f.state!==t.risk && f.state!==t.stage && !(f.state==='focus'&&risks[t.risk]<=risks.waiting)) return false;
  if(!q) return true;
  return [t.subject,t.call_id,t.agent,t.sender,actorName(t.agent),spaces(t.project),nodeName(t.device),t.reason,
    state.groups.get(t.project+':'+t.group_id)?.title].some(x=>contains(x,q)) || !!matchedRound(t);
}
function treeCondition(t) {
  if(t.status!=='active') return ({missing:'缺失',removed:'已清理',stale:'待更新',blocked:'已阻断'})[t.status]||'未知';
  return t.conflict?'占用冲突':t.busy?'占用中':t.kind==='managed'?'空闲':'外部';
}
function cleanliness(t) {
  return t.status!=='active'||t.dirty==null?'未知':t.dirty?'有修改':'干净';
}
function treeMatch(t) {
  const f=state.filters,q=state.query, task=exactTask(t);
  if(f.project&&f.project!==t.project || f.device&&f.device!==t.device || f.agent&&f.agent!==t.agent) return false;
  if(f.period&&(!task||task.created<Date.now()/1000-86400*Number(f.period))) return false;
  if(f.state) {
    const flags={dirty:cleanliness(t)==='有修改',clean:cleanliness(t)==='干净',busy:t.busy,conflict:t.conflict};
    if(t.status!==f.state&&flags[f.state]!==true) return false;
  }
  return !q||[t.branch,t.call_id,t.run_id,t.head_commit,t.base_commit,t.base_ref,t.target_ref,
    t.subject,t.agent,t.id,spaces(t.project)].some(x=>contains(x,q));
}
function treeRank(t){
  return t.conflict?0:t.status==='missing'||t.status==='blocked'?1:t.busy?2:t.dirty?3:t.status==='active'?4:5;
}
function visibleRows(){
  if(!state.data) return [];
  const f=state.filters;
  if(state.view==='trees') {
    return state.data.trees.filter(treeMatch).sort((a,b)=>(f.sort==='priority'?treeRank(a)-treeRank(b):0)
      || ((exactTask(b)?.created||0)-(exactTask(a)?.created||0))*(f.sort==='oldest'?-1:1)
      ||(a.branch||'').localeCompare(b.branch||''));
  }
  return state.data.tasks.map(pickRound).filter(t=>taskMatch(t)).sort((a,b)=>
    (f.sort==='priority'?(a.stage==='approve'?-1:risks[a.risk])-(b.stage==='approve'?-1:risks[b.risk]):0)
    ||(b.created-a.created)*(f.sort==='oldest'?-1:1));
}
function options(id,first,items){
  const s=$(id),value=s.value,key=JSON.stringify([first,items]);
  if(s.dataset.choices===key) return;
  s.dataset.choices=key;
  const rows=[['',first],...items];
  if(value&&!rows.some(([key])=>key===value)) rows.push([value,'已不可用 · '+value.slice(0,18)]);
  s.replaceChildren(...rows.map(([v,l])=>new Option(l,v)));
  s.value=value;
}
const filterKeys=['project','device','agent','period','state','sort'];
function readFilters(){
  const f=Object.fromEntries(filterKeys.map(id=>[id,$(id).value]));
  state.query=$('search').value.trim().toLocaleLowerCase();
  let count=0;
  for (const id of filterKeys){
    const select=$(id),selected=!!select.value&&id!=='sort';
    select.parentElement.classList.toggle('selected',selected);
    select.title=select.selectedOptions[0]?.textContent||'';
    if(selected)count++;
  }
  $('clear').hidden=!count&&!state.query&&!state.group;
  $('filter-button').lastChild.textContent='筛选'+(count?' '+count:'');
  state.filters=f;
}
function resetAll(project='',group=null){
  for (const id of filterKeys) $(id).selectedIndex=0;
  $('project').value=project;
  $('search').value='';
  state.group=group;
  applyFilters();
}
function applyFilters(){
  closeInspect(false);
  readFilters();
  state.expanded=70;
  draw({reset:true});
}
function syncOptions(){
  options('project','全部项目',state.data.projects.map(p=>[p.id,p.name]));
  options('device','全部设备',state.data.devices.map(d=>[d.id,nodeName(d.id)+(d.id==='local'?'':' · '+d.status)]));
  const names=new Set([...state.people.keys(),...state.data.tasks.map(t=>t.agent)]);
  options('agent','全部执行者',[...names].filter(Boolean).map(a=>[a,a]));
  options('state','全部状态',stateChoices[state.view]);
}
function setModes() {
  document.querySelectorAll('#sections [data-view]').forEach(b=>{
    if(b.dataset.view===state.view) b.setAttribute('aria-current','page');
    else b.removeAttribute('aria-current');
  });
  $('heading').textContent=names[state.view];
  const inMail=state.view==='messages';
  $('search').placeholder=inMail?'搜索消息、执行者或 ID':'搜索标题、分支或 ID';
  $('search').setAttribute('aria-label',inMail?'搜索消息标题、执行者或 ID':'搜索标题、分支、工单或运行 ID');
  $('modes').hidden=!modes[state.view].length;
  $('modes').replaceChildren(...modes[state.view].map(([id,name,symbol])=>{
    const btn=button(name,()=>{
      state.mode[state.view]=id;
      if(id==='board') closeInspect(false);
      setModes(); draw({reset:true});
      activeKey('mode:'+id)?.focus({preventScroll:true});
    },'',symbol);
    btn.setAttribute('aria-pressed',String(state.mode[state.view]===id));
    return keyed(btn,'mode:'+id);
  }));
  document.title=names[state.view]+' · Collab 工作台';
}
function switchView(view,clear=false){
  if(!Object.hasOwn(names,view)) return;
  closeInspect(false);
  state.view=view;
  state.group=null;
  if(view==='messages') mailbox.refresh();
  $('state').value='';
  if(clear) $('search').value='';
  if(state.data) syncOptions();
  setModes();
  hideSide(false);
  applyFilters();
}
function crumbs() {
  const p=state.filters.project;
  const parts=[button(p?spaces(p):'全部项目',()=>resetAll(),'','folder'), icon('right')];
  parts[0].lastChild.replaceWith(marked(p?spaces(p):'全部项目'));
  const group=state.groups.get(p+':'+state.group);
  if(group){
    const a=button('',()=>resetAll(p),'crumb-extra');
    a.append(marked(group.title));
    const sep=icon('right');sep.classList.add('crumb-extra');
    parts.push(a,sep);
  }
  parts.push(el('span','current ell',names[state.view]));
  if(state.detail && !inspector.hidden) {
    const sep=icon('right'); sep.classList.add('crumb-extra');
    parts.push(sep,marked(state.detail.branch||state.detail.subject,'crumb-extra muted'));
  }
  $('crumbs').replaceChildren(...parts);
}
function sideItem({key,title,role,selected,foldable,onClick,symbol,color,extra,children,auto=false}) {
  const row=box('outline-row '+role+(selected?' selected':''));
  const li=group('li','',row);
  if(foldable) {
    const opened=state.open.has(key)||(!state.closed.has(key)&&auto);
    const toggle=iconButton('right',(opened?'收起':'展开')+title,()=>{
      if(opened){state.open.delete(key); state.closed.add(key)}
      else {state.closed.delete(key);state.open.add(key)}
      sidebar();
    });
    toggle.classList.add('chev');
    toggle.setAttribute('aria-expanded',String(opened));
    row.append(keyed(toggle,'toggle:'+key));
    if(opened) li.append(group('ul','outline-children',...children()));
  }else row.append(span('indent'));
  const node=button('',onClick,'node');
  if(symbol) node.append(icon(symbol));
  if(color) node.append(span('pip '+color));
  node.append(marked(title));
  if(extra) node.append(extra);
  if(selected) node.setAttribute('aria-current','true');
  node.title=title;
  keyed(node,'side:'+key);node.dataset.stable='';
  row.append(node);
  return li;
}
function sideTask(t,children,depth=0) {
  const key=taskKey(t),runs=t.runs||[],child=children.get(key)||[];
  const selected=state.selection&&taskKey({...state.selection,origin:state.selection.origin||'local'})===key;
  return sideItem({key,title:t.subject,role:'task',selected,foldable:!!runs.length||!!child.length,
    color:tones[t.risk],auto:!!matchedRound(t)||!!(state.query&&child.length),
    onClick:()=>{hideSide(false);inspectTask(pickRound(t))},
    children:()=>[
      ...child.map(c=>sideTask(c,children,depth+1)),
      ...runs.map((r,i)=>{
        const row={...t,...r},which=roundKey(row),delivered=r.delivery_id||r.snapshot_id;
        return sideItem({key:which,title:'R'+(i+1)+' · '+short(r.run_id),role:'round',
          selected:selected&&r.run_id===state.selection.run_id, extra:el('small','',r.execution),
          foldable:!!delivered,auto:!!state.query&&contains(delivered,state.query),
          onClick:()=>{hideSide(false);inspectTask(row)},
          children:()=>[sideItem({key:which+':delivery',title:(r.delivery_id?'交付 ':'快照 ')+short(delivered),
            role:'delivery',symbol:'box',onClick:()=>{hideSide(false);inspectTask(row,{anchor:'evidence'})}})]});
      }),
    ]});
}
function sidebar(){
  if(!state.data) return;
  const list=el('ul'),pinned=state.filters.project;
  const all=$('all-projects');
  if(!pinned) all.setAttribute('aria-current','true');
  else all.removeAttribute('aria-current');
  const byProject=new Map();
  const matches=state.view==='tasks'?state.data.tasks.map(pickRound).filter(t=>taskMatch(t,{ignoreScope:true})):state.data.tasks;
  for(const t of matches) {
    if(!byProject.has(t.project)) byProject.set(t.project,[]);
    byProject.get(t.project).push(t);
  }
  for(const [idx,p] of state.data.projects.entries()) {
    const rows=byProject.get(p.id)||[],key='project:'+p.id,selected=pinned===p.id;
    const count=el('span','num',rows.length);
    list.append(sideItem({key,title:p.name,role:'project',selected:selected&&!state.group,extra:count,
      symbol:'folder',foldable:!!rows.length,auto:selected||(!pinned&&idx===0)||!!state.query,
      onClick:()=>{
        state.open.add(key);state.closed.delete(key);
        $('project').value=p.id; state.group=null; hideSide(false);applyFilters();
      },
      children:()=>{
        const result=[],kids=new Map(),visible=new Set(rows.map(taskKey)),owner=new Map();
        const take=rows.slice(0,state.expanded);
        const applied=new Set(take.map(taskKey));
        for (const t of take) {
          if(!t.parent) continue;
          const parent=byRef(t.project,t.parent);
          if(!parent||!visible.has(taskKey(parent))||!applied.has(taskKey(parent))||parent.group_id!==t.group_id) continue;
          const id=taskKey(parent);
          if(!kids.has(id)) kids.set(id,[]);
          kids.get(id).push(t);
          owner.set(taskKey(t),id);
        }
        const roots=take.filter(t=>!owner.has(taskKey(t)));
        for(const g of state.data.groups.filter(g=>g.project===p.id)) {
          const grouped=roots.filter(t=>t.group_id===g.id);
          if(!grouped.length) continue;
          const gkey=p.id+':'+g.id;
          result.push(sideItem({key:'group:'+gkey,title:g.title,role:'group',symbol:'layers',foldable:true,
            selected:selected&&state.group===g.id,extra:el('span','num',take.filter(t=>t.group_id===g.id).length),
            auto:true,children:()=>grouped.map(t=>sideTask(t,kids)),
            onClick:()=>{
              hideSide(false);
              if(state.view!=='tasks') switchView('tasks');
              resetAll(p.id,g.id);
            }}));
        }
        result.push(...roots.filter(t=>!t.group_id).map(t=>sideTask(t,kids)));
        if(rows.length>take.length) result.push(group('li','more',button('更多任务',()=>{state.expanded+=70;draw()},'text')));
        return result;
      }}));
  }
  replaceAnchored($('hierarchy'),[list]);
}
function modalRules() {
  const drawer=small.matches&&document.body.classList.contains('side-open');
  const panel=sheet.matches&&!inspector.hidden;
  $('shade').hidden=!(drawer||panel);
  $('workspace').inert=drawer;
  for(const n of [$('head'),$('controls'),content,$('foot'),$('tree-meta')]) n.inert=panel;
  side.inert=panel;
  if(panel) {
    inspector.setAttribute('role','dialog');
    inspector.setAttribute('aria-modal','true');
  }else{
    inspector.removeAttribute('role');
    inspector.removeAttribute('aria-modal');
  }
}
function hideSide(restore=true) {
  if(!small.matches) return;
  document.body.classList.remove('side-open'); modalRules();
  if(restore) $('show-side').focus();
}
$('show-side').onclick=()=>{
  document.body.classList.remove('hide-sidebar');
  if(small.matches) document.body.classList.add('side-open');
  modalRules();$('hide-side').focus();
};
$('hide-side').onclick=()=>{
  if(small.matches) return hideSide();
  document.body.classList.add('hide-sidebar');$('show-side').focus();
};
$('fold-all').onclick=()=>{
  state.open.clear(); state.closed=new Set([...state.projectMap.keys()].map(k=>'project:'+k)); sidebar();
};
$('all-projects').onclick=()=>{hideSide(false);resetAll()};
$('shade').onclick=()=>inspector.hidden?hideSide():closeInspect();
for(const m of [sheet,small]) m.addEventListener('change',()=>{
  document.body.classList.remove('side-open');
  modalRules();
  if(sheet.matches&&!inspector.hidden&&!inspector.contains(document.activeElement)) inspector.focus();
});
$('hierarchy').addEventListener('keydown',e=>{
  const row=e.target.closest('.outline-row');
  if(!row) return;
  const list=[...$('hierarchy').querySelectorAll('.node')],index=list.indexOf(row.querySelector('.node'));
  const toggle=row.querySelector('.chev'),open=toggle?.getAttribute('aria-expanded')==='true';
  let next;
  if(e.key==='ArrowDown') next=list[index+1];
  else if(e.key==='ArrowUp') next=list[index-1];
  else if(e.key==='Home') next=list[0];
  else if(e.key==='End') next=list.at(-1);
  else if(e.key==='ArrowLeft') {
    if(open) toggle.click(); else next=row.parentElement.parentElement.closest('li')?.querySelector('.node');
  }else if(e.key==='ArrowRight') {
    if(toggle&&!open) toggle.click();
    else if(open) next=list[index+1];
  }else return;
  e.preventDefault();next?.focus();
});

function markSelected(){
  content.querySelectorAll('[data-task],[data-tree]').forEach(n=>{
    const s=state.selection;
    const current=s && (n.dataset.tree?s.id&&n.dataset.tree===treeKey(s):n.dataset.task===roundKey({...s,origin:s.origin||'local'}));
    if(current) n.setAttribute('aria-current','true'); else n.removeAttribute('aria-current');
  });
}
function taskButton(t,cls,key='row',fn=null) {
  const n=keyed(button('',fn||(()=>inspectTask(t)),cls),key+':'+roundKey(t));
  n.dataset.task=roundKey(t);n.dataset.stable='';
  n.setAttribute('aria-label',[t.subject,t.agent,nodeName(t.device),t.run_id||'未运行',t.execution,t.delivery,t.review,t.reason].filter(Boolean).join('，'));
  return n;
}
function gridHeader(labels){
  const head=box('tr thead',...labels.map(v=>el('span','',v)),span('tail'));
  head.setAttribute('aria-hidden','true');
  return head;
}
function cell(key,text) {
  return span('state-col '+key,status(text,({execution:'执行',delivery:'交付',review:'验收'})[key]));
}
function senderHit(t) {
  return state.query && contains(t.sender,state.query) && !contains(t.agent,state.query) && !contains(actorName(t.agent),state.query);
}
function taskTitle(t) {
  const sub=span('subline',marked(spaces(t.project)));
  const wt=linkedTree(t);
  if(wt) {
    const hint=span('subline',icon('branch'));
    hint.title=wt.branch||'关联工作树';
    sub.append(hint);
  }
  if(t.kind==='peer'||t.peer) sub.append(icon('device'));
  if(t.run_count>1&&!t.prior) sub.append(span('runmark',icon('repeat'),t.run_count+' 轮'));
  if(t.prior) sub.prepend(marked('R'+(1+t.runs.findIndex(r=>r.run_id===t.run_id))+' · '+short(t.run_id),'wait'),span('sep'));
  else if(senderHit(t)) sub.prepend(marked('由 '+t.sender+' 发起'),span('sep'));
  else if(t.reason){
    const summary=marked(t.execution==='错误'?t.reason.replace(/^执行失败 · /,''):t.reason,tones[t.risk]);
    summary.title=t.reason;
    sub.append(span('sep'),summary);
  }
  return span('stack',marked(t.subject,'task-title'),sub);
}
function listView(rows) {
  const table=box('table tasks-table',gridHeader(['任务名称','执行者 / 设备','执行','交付','验收','派单时间']));
  for(const task of rows) {
    const t=task,n=taskButton(t,'tr');
    if(t.prior) n.title='命中历史轮次 '+t.run_id+'，打开查看该轮详情';
    n.append(taskTitle(t),actor(t),cell('execution',t.execution),cell('delivery',t.delivery),cell('review',t.review),
             span('timecol',clock(t.created)),icon('right'));
    table.append(n);
  }
  return table;
}
function boardView(rows) {
  const board=box('board');
  for(const [id,title] of Object.entries(lanes)){
    const tasks=rows.filter(t=>t.stage===id);
    const head=box('lane-head '+(({approve:'wait',done:'good',develop:'active'})[id]||''));
    head.append(icon(({plan:'circle',develop:'play',verify:'search',approve:'clock',done:'tick'})[id]),
                el('h3','',title),el('span','num',tasks.length));
    const lane=group('section','lane',head);
    lane.setAttribute('aria-label',title);lane.dataset.lane=id;
    if(!tasks.length) lane.append(box('lane-empty','暂无任务'));
    for(const t of tasks) {
      const b=taskButton(t,'ticket');
      if(t.peer) b.classList.add('cross-device');
      const context=span('ticket-context note '+(t.reason?tones[t.risk]:'muted'));
      if(t.peer&&t.device!=='local'){
        context.append(marked(nodeName(t.device),'muted'),marked(t.reason||t.device_status));
      }else context.append(marked(t.reason||nodeName(t.device)));
      b.append(span('bar',marked(t.prior?'旧轮 · '+short(t.run_id):senderHit(t)?'由 '+t.sender+' 发起':spaces(t.project),'note'),clock(t.created)),
        marked(t.subject,'task-title'),span('bar',actor(t,true),status(t.execution)),
        context,
        span('bar',el('span','note',t.delivery+' · '+t.review),span('go','详情',icon('right'))));
      lane.append(b);
    }
    board.append(lane);
  }
  return board;
}
function depsView(rows) {
  const graph=box('dependencies',box('dep-titles',span('','任务'),span('',''),span('','依赖项')));
  // This projection draws only explicit dependency edges. Absent and filtered references stay distinct.
  for(const item of rows) {
    const t=item;
    const b=taskButton(item,'dep-node');
    b.append(taskTitle(t),span('subline',marked(t.agent),marked(t.execution)));
    const line=box('dep-line',b),edge=box('dep-edge'),targets=box('dep-stack');
    if(t.dependencies.length){
      const v=vector('svg',{viewBox:'0 0 60 32','aria-hidden':'true'});
      v.append(vector('path',{d:'M4 16h48m-5-5 5 5-5 5'}));
      edge.append(v);
    }else{
      edge.classList.add('absent');
      targets.append(el('span','muted','未声明'));
    }
    for(const ref of t.dependencies) {
      const dep=byRef(t.project,ref);
      if(!dep) {targets.append(el('p','wait','未找到依赖 · '+short(ref.call_id)));continue}
      const target=taskButton(dep,'dep-node','dependency:'+roundKey(t));
      target.append(marked(dep.subject,'task-title'),span('subline',marked(dep.agent),status(dep.review)));
      targets.append(target);
    }
    line.append(edge,targets);graph.append(line);
  }
  return graph;
}
function amount(value,label='') {
  return value==null?'—':value+label;
}
function delta(a,b) {
  return a==null||b==null?'未测算':'↑'+a+'  ↓'+b;
}
function treeButton(t,cls) {
  const n=keyed(button('',()=>inspectTree(t),cls),'tree:'+treeKey(t));
  n.dataset.tree=treeKey(t);n.dataset.stable='';
  n.setAttribute('aria-label',[t.branch||'未命名分支',t.subject,t.run_id,treeCondition(t),cleanliness(t),'查看差异'].filter(Boolean).join('，'));
  return n;
}
function treeName(t) {
  return span('stack',marked(t.branch||'分离的 HEAD','branch-name'),
      marked(t.subject||spaces(t.project)+' · 外部工作树','note'));
}
function treeTable(rows){
  const table=box('table tree-table',gridHeader(['分支 / 任务','执行者','占用','工作区','目标分支','验收']));
  for(const t of rows){
    const task=exactTask(t),n=treeButton(t,'tr');
    const total=t.status==='active'?span('note file-totals',span('',amount(t.changed_files)+' 项'),
        span(t.untracked_count===0?'zero':'',amount(t.untracked_count)+' 未跟踪')):span('note','扫描受限');
    const stats=span('stack state-col',status(cleanliness(t),'工作区'),total);
    const compare=span('stack tree-stat',marked(t.target_ref||'未指定','mono'),
      el('span','note diff-stat',delta(t.target_ahead,t.target_behind)));
    compare.title='相对目标分支的领先、落后提交数';
    n.append(treeName(t),t.agent?actor(t):span('actor muted','外部登记'),
      span('state-col',status(treeCondition(t),'占用')),stats,compare,
      span('state-col',task?status(task.review,'验收'):span('muted','—')),icon('right'));
    table.append(n);
  }
  return table;
}
function branchMap(rows) {
  const roots=new Map(),map=box('tree-map');
  for(const t of rows) {
    const key=[t.project,t.device,t.base_commit||t.id].join(':');
    if(!roots.has(key)) roots.set(key,[]);
    roots.get(key).push(t);
  }
  for(const members of roots.values()){
    const root=members[0],base=root.base_commit;
    const head=box('base-line',icon('branch'),el('h3','',spaces(root.project)),
      el('span','muted',base?'起始提交':root.kind==='external'?'外部工作树 · 无起始记录':'起始提交未知'));
    if(base) head.append(el('code','',base.slice(0,9)));
    const list=box('routes',head);
    for(const [i,t] of members.entries()) {
      const b=treeButton(t,'branch-route'),task=exactTask(t);
      const edge=vector('svg',{viewBox:'0 0 36 72',preserveAspectRatio:'none',class:'edge','aria-hidden':'true'});
      if(base) edge.append(vector('path',{d:'M9 0V26q0 10 10 10h8'+(i<members.length-1?'M9 25V72':'')}));
      edge.append(vector('circle',{cx:28,cy:36,r:4,class:t.conflict?'bad':t.busy?'active':''}));
      const branch=treeName(t);
      branch.append(span('note',treeCondition(t)+' · '+cleanliness(t)+' · '+amount(t.changed_files,' 项')));
      const cycle=span('stack',marked(t.run_id?short(t.run_id):'无关联运行','mono'),marked(t.agent||'外部','note'));
      const outcome=span('stack',el('span','',task?.delivery||'无交付记录'),task?status(task.review):el('small','','无验收记录'));
      b.append(edge,branch,task?icon('arrow'):span('tail'),cycle,task?icon('arrow'):span('tail'),outcome);
      list.append(b);
    }
    map.append(list);
  }
  return map;
}
const renderers={tasks:{list:listView,board:boardView,graph:depsView},trees:{list:treeTable,map:branchMap}};
function draw({reset=false}={}){
  if(!state.data) return;
  readFilters();crumbs();sidebar();
  const trees=state.view==='trees',messages=state.view==='messages';
  $('tree-meta').hidden=!trees;
  if(trees) {
    const when=state.data.scanned_at?'上次扫描 '+stamp(state.data.scanned_at):'尚未完成扫描';
    const hint=state.mode.trees==='map'?'按起始提交关联分支、运行与验收':'↑ 领先 · ↓ 落后 · 相对目标分支';
    $('tree-meta').replaceChildren(span('',hint),span('',state.data.pending?'正在核对工作树…':when));
  }
  if(messages) return mailbox.render({reset});
  const rows=visibleRows(),all=trees?state.data.trees:state.data.tasks;
  $('count').textContent=rows.length;
  $('count').title=`筛选后 ${rows.length}，共 ${all.length} 项`;
  $('footnote').textContent=trees?'仅查询已登记或受管的工作树。领先提交数不代表已经合入。':
    `${rows.length} 项任务 · ${rows.reduce((n,t)=>n+t.run_count,0)} 次运行 · ${rows.filter(t=>t.risk==='blocked').length} 项阻塞`;
  const view=state.mode[state.view];
  content.setAttribute('aria-label',names[state.view]+modes[state.view].find(m=>m[0]===view)[1]);
  let result;
  if(!rows.length) {
    const isFiltering=!$('clear').hidden;
    if(trees&&state.data.pending) result=box('loading','正在核对工作树，其他视图仍可使用…');
    else if(trees && state.filters.project && !all.some(t=>t.project===state.filters.project))
      result=empty('branch','这个项目暂无工作树','没有查到已登记的 Git 工作树或可用的受管记录。非 Git 项目可以直接查看任务和交付。',
        button('查看项目任务',()=>{const pid=state.filters.project;switchView('tasks');resetAll(pid)},'secondary'));
    else if(isFiltering) result=empty('search','没有匹配的记录',
      trees&&state.filters.device&&state.filters.device!=='local'
      ?'没有授权的远端工作树摘要。请在任务中查看该设备的交付。'
      :'试试较短的关键词，或清除筛选条件。',button('清除筛选',()=>resetAll(),'secondary'));
    else result=empty(trees?'branch':'inbox',trees?'暂无工作树':'暂无任务',
        trees?'项目中有受管工作树或明确登记的 Git 仓库后，会在这里显示。':'已登记项目中的工单会显示在这里。');
  }else{
    result=renderers[state.view][view](rows.slice(0,state.expanded));
  }
  const parts=[result];
  if(!trees && state.query && !state.filters.agent && rows.some(senderHit)) {
    const match=Array.from($('agent').options).find(o=>o.value.toLowerCase()===state.query);
    if(match) parts.unshift(box('more',keyed(button('只看 '+match.value+' 执行的任务',()=>{
      $('agent').value=match.value;$('search').value='';applyFilters();
    },'secondary','filter'),'only-agent')));
  }
  if(rows.length>state.expanded) {
    const more=button('再显示 '+Math.min(70,rows.length-state.expanded)+' 项',()=>{
      state.expanded+=70;draw();
    },'secondary');
    parts.push(box('more',keyed(more,'more')));
  }
  replaceAnchored(content,parts,{reset});
  markSelected();
}

function section(name,...items) {
  return group('section','',el('h3','',name),...items);
}
function facts(rows) {
  const list=el('dl','facts');
  for(const [name,val,cls] of rows){
    if(val==null||val===false) continue;
    list.append(el('dt','',name),group('dd',cls||'',String(val)===''?'—':val));
  }
  return list;
}
function fold(name,content,open=false) {
  const n=group('details','',keyed(el('summary','',name),'summary:'+name),content);
  n.open=open;n.dataset.section=name;
  return n;
}
function unavailable(text) {
  return el('p','muted',text);
}
function focusInspect() {
  if(inspector.hidden) return;
  inspector.querySelector('.close')?.focus({preventScroll:true});
}
function closeInspect(restore=true){
  state.request++;
  const visible=!inspector.hidden;
  state.selection=null;state.detail=null;state.back=null;
  inspector.hidden=true;inspector.replaceChildren();
  if(visible) {
    modalRules(); markSelected(); crumbs(); sidebar();
    if(restore) {
      const prev=activeKey(state.returnKey);
      (prev&&prev.getClientRects().length?prev:content).focus({preventScroll:true});
    }
  }
  state.returnKey=null;
}
function inspectTask(row,opts={}) {
  const {project,origin,call_id,run_id}=row;
  return inspect('task',{project,origin,call_id,run_id},opts);
}
function inspectTree(row,opts={}) {
  const {project,id,origin,call_id,run_id}=row;
  return inspect('tree',{project,id,origin,call_id,run_id},opts);
}
async function inspect(kind,choice,{anchor='',update=false,focus=true,back=null}={}) {
  const seq=++state.request,opening=inspector.hidden;
  if(!update&&choice.call_id) {
    let related=state.taskMap.get(taskKey({...choice,origin:choice.origin||'local'}));
    const reveal=key=>{state.open.add(key);state.closed.delete(key)};
    const visited=new Set();
    while(related&&!visited.has(taskKey(related))){
      visited.add(taskKey(related));
      reveal('project:'+related.project);
      if(related.group_id) reveal('group:'+related.project+':'+related.group_id);
      reveal(taskKey(related));
      related=byRef(related.project,related.parent);
    }
  }
  if(!update){
    if(opening||!inspector.contains(document.activeElement)) state.returnKey=document.activeElement?.dataset.key;
    state.back=back;
    state.selection=choice;state.detail=null;
    inspector.hidden=false;
    inspector.classList.toggle('diff',kind==='tree');
    inspector.setAttribute('aria-busy','true');
    modalRules();markSelected();sidebar();crumbs();
    const heading=el('h2','','正在读取…');
    heading.id='detail-heading';
    inspector.replaceChildren(topLine('详情'),box('detail-body',heading));
    if(focus) focusInspect();
  }
  try{
    const args=kind==='task'?choice:{project:choice.project,tree_id:choice.id,call_id:choice.call_id,run_id:choice.run_id};
    const scan=kind==='tree'&&state.data.trees.find(t=>treeKey(t)===treeKey(choice));
    const blocked=scan&&['missing','removed','blocked'].includes(scan.status);
    const data=blocked?scan:(await api(kind,args))[kind];
    if(seq!==state.request) return;
    if((kind==='task'&&(taskKey(data)!==taskKey(choice)||choice.run_id&&data.run_id!==choice.run_id))||
        (kind==='tree'&&(data.id!==choice.id || data.project!==choice.project))){
      throw new Error('所选记录已经变化，请刷新后重试。');
    }
    if(kind==='task') choice.run_id=data.run_id;
    const current=inspector.querySelector('.detail-body');
    const previousY=update?current?.scrollTop||0:0;
    const active=inspector.contains(document.activeElement)?document.activeElement.dataset.key:null;
    const opened=new Map([...inspector.querySelectorAll('details')].map(n=>[n.dataset.section,n.open]));
    // Related WT scans and dependency updates have their own lifecycle. A task may
    // be unchanged while its branch, status or the existence of a diff has changed.
    const context=kind==='task' ? JSON.stringify([linkedTree(data) || !!state.data.pending,
      data.dependencies.map(ref=>byRef(data.project,ref)?.review),state.groups.get(data.project+':'+data.group_id)]) :
      JSON.stringify(exactTask(data));
    if(update&&context===state.detailContext&&JSON.stringify(state.detail)===JSON.stringify(data)) return;
    state.detail=data;state.detailContext=context;
    const onPage=update&&previousY>0&&[...current.querySelectorAll('h3,summary')].find(
      n=>n.getBoundingClientRect().top>=current.getBoundingClientRect().top);
    const cursor=onPage && [onPage.textContent,onPage.getBoundingClientRect().top];
    if(kind==='tree') treeDetail(data); else taskDetail(data);
    const body=inspector.querySelector('.detail-body');
    if(update) {
      for(const elem of body.querySelectorAll('details')) if(opened.has(elem.dataset.section)) elem.open=opened.get(elem.dataset.section);
      body.scrollTop=previousY;
      if(cursor){
        const next=[...body.querySelectorAll('h3,summary')].find(n=>n.textContent===cursor[0]);
        if(next) body.scrollTop+=next.getBoundingClientRect().top-cursor[1];
      }
    }
    if(active) (activeKey(active,inspector)||inspector).focus({preventScroll:true});
    if(anchor) {
      const n=body.querySelector('#'+CSS.escape(anchor));
      if(n) {n.open=true;n.scrollIntoView({block:'nearest'})}
    }
    crumbs();markSelected();sidebar();
  }catch(e){
    if(seq!==state.request) return;
    const n=empty('error','无法打开记录',e.message,button('重试',()=>inspect(kind,choice,{back:state.back}),'secondary'));
    n.querySelector('h2').id='detail-heading';
    inspector.replaceChildren(topLine('详情'),n);
    if(focus) focusInspect();
  }finally{if(seq===state.request) inspector.setAttribute('aria-busy','false')}
}
function topLine(caption,id=null){
  const prev=state.back;
  const line=box('detail-top');
  if(prev){
    const b=keyed(button(prev.id?'返回工作树':'返回任务',()=>prev.id?inspectTree(prev):inspectTask(prev),'back','left'),'detail:back');
    line.append(b);
  }else line.append(el('span','caption',caption));
  if(id) line.append(keyed(copy(id,'#'+short(id),'run-copy'),'detail:id'));
  const close=keyed(iconButton('close','关闭详情',()=>closeInspect()),'detail:close');
  close.classList.add('close');line.append(close);
  return line;
}
function jumps(t,text) {
  const b=button('',()=>inspectTask(t,{back:state.selection}),'info-link');
  b.append(icon('link'),marked(text||t.subject),icon('right'));
  return keyed(b,'jump:'+roundKey(t));
}
function taskDetail(t){
  const title=el('h2','',t.subject);title.id='detail-heading';
  const body=box('detail-body',title,box('subline',marked(spaces(t.project)),span('sep'),
       marked(t.sender+' 发起'),t.peer?marked('跨设备','active'):null),actor(t));
  const splits=box('splits');
  for(const [k,v] of [['执行',t.execution],['交付',t.delivery],['验收',t.review]])
    splits.append(box('',el('small','',k),status(v)));
  body.append(splits);
  if(t.reason) body.append(box('reason '+tones[t.risk],t.reason));
  if(t.preview_issues?.length) body.append(box('reason wait',t.preview_issues.join(' · ')));
  if(t.description) body.append(section('任务说明',el('p','',t.description)));
  const runList=box('round-list');
  t.runs.forEach((r,i)=>{
    const n=keyed(button('',()=>inspectTask({...t,...r}),'round-link'),'round:'+r.run_id);
    if(r.run_id===t.run_id) n.setAttribute('aria-current','true');
    n.append(el('span','num','R'+(i+1)),marked(short(r.run_id),'mono'),status(r.execution));
    n.title=r.run_id+' · '+stamp(r.created,'full')+' · '+r.delivery+' · '+r.review;
    runList.append(n);
  });
  if(t.runs.length>1) body.append(section('运行记录 · '+t.run_count,runList));
  const wt=linkedTree(t),timing=facts([
    ['派单',stamp(t.created,'full'),'mono'],['开始',stamp(t.started,'full'),'mono'],['结束',stamp(t.finished,'full'),'mono'],
    [t.execution==='运行中'?'已用时':'时长',duration(t)],['运行次数',String(t.run_count)],['运行 ID',t.run_id&&copy(t.run_id),'mono'],
    ['交付 ID',t.delivery_id&&copy(t.delivery_id),'mono'],['快照',t.snapshot_id&&copy(t.snapshot_id),'mono'],
    ['设备',t.device==='local'?nodeName(t.device):nodeName(t.device)+' · '+t.device_status],['协作端',t.peer&&nodeName(t.peer)],['工单',copy(t.call_id),'mono'],
    ['用量',t.usage_tokens==null?'本轮未记录':t.usage_tokens+' tokens'],['用量来源',t.usage_source||'无记录'],
    ['用量更新',t.usage_updated?stamp(t.usage_updated,'full'):'—','mono']]);
  if(wt) {
    const b=button('',()=>inspectTree(wt,{back:t}),'info-link');
    b.append(icon('branch'),marked(wt.branch||'关联工作树','mono'),icon('right'));
    body.append(section('本轮工作树',keyed(b,'detail:tree'),el('small','',treeCondition(wt)+' · '+cleanliness(wt))));
  }else if(state.data.pending&&t.device==='local') {
    body.append(section('本轮工作树',unavailable('正在核对分支和差异…')));
  }
  const linked=[];
  const ownerGroup=state.groups.get(t.project+':'+t.group_id);
  if(ownerGroup) linked.push(facts([['任务组',ownerGroup.title],['目标',ownerGroup.goal||null],['验收条件',ownerGroup.acceptance||null]]));
  const parent=byRef(t.project,t.parent);
  if(parent) linked.push(jumps(parent,'上级 · '+parent.subject));
  if(t.dependencies.length){
    for(const edge of t.dependencies){
      const target=byRef(t.project,edge);
      linked.push(target?jumps(target,'依赖 · '+target.subject+' · '+target.review):unavailable('未知依赖 · '+short(edge.call_id)));
    }
  }else linked.push(el('small','','依赖未声明'));
  body.append(section('任务关系',...linked));
  if(t.feedback.length) {
    const titles={report:'执行回执',review:'评审',reply:'回复',message:'消息'};
    body.append(section('回信与意见',...t.feedback.map(r=>box('review-note',
      box('between',el('strong','',r.sender||'—'),el('small','',titles[r.kind]||r.kind),clock(r.created)),
      el('p','',r.text)))));
  }
  const proof=fold('验收证据 · '+t.evidence_count,t.evidence.length?
      facts(t.evidence.map(x=>[x.label,x.value])):unavailable('本轮尚无可核对的证据。'),t.review==='通过');
  proof.id='evidence';
  const artifact=fold('本轮输出',t.output?el('pre','',t.output):unavailable('没有可安全预览的本轮快照。'));
  artifact.id='output';
  body.append(group('section','',proof,artifact,fold('日志摘要',t.log?el('pre','',t.log):unavailable('没有可安全预览的日志。')),
    fold('运行与用量',timing,true)));
  const actions=box('detail-actions');
  if(wt) actions.append(keyed(button('查看差异',()=>inspectTree(wt,{back:t}),'secondary','branch'),'detail:diff'));
  else if(t.evidence.length) actions.append(keyed(button('查看证据',()=>{proof.open=true;proof.scrollIntoView({block:'nearest'})},'secondary','check'),'detail:proof'));
  if(t.kind==='owner') {
    const entry={source:t.source,project:t.project,request:t.request};
    const open=keyed(button('查看消息',()=>mailbox.go(entry),'secondary','message'),'detail:message');
    if(!wt) actions.replaceChildren(open);else body.append(section('直发消息',open));
  }
  const compose=keyed(button('发消息',()=>openComposer(t),'primary','write'),'detail:compose');
  compose.title='给 '+nodeName(t.device)+' 的 '+t.agent+' 发消息';
  actions.append(compose);
  inspector.replaceChildren(topLine('任务详情',t.call_id),body,actions);
}
function patch(diff) {
  const pre=el('pre','patch');
  for(const line of diff.split('\n')){
    const cls=/^(?:diff |--- |\+\+\+ )/.test(line)?'path':line.startsWith('@@')?'hunk':
       line[0]==='+'?'add':line[0]==='-'?'del':'';
    pre.append(span(cls,line||' '));
  }
  return pre;
}
function treeDetail(t) {
  const summary=state.data.trees.find(r=>treeKey(r)===treeKey(t));
  if(summary?.conflict) t={...t,conflict:true,warnings:[...new Set([...t.warnings,...summary.warnings])]};
  const title=el('h2','mono',t.branch||'分离的 HEAD'); title.id='detail-heading';
  const body=box('detail-body',title,box('subline',marked(spaces(t.project)),span('sep'),marked(nodeName(t.device)),
    span('sep'),marked(t.kind==='managed'?'受管工作树':'外部工作树')));
  const task=exactTask(t);
  if(t.status!=='active') body.append(box('reason wait',treeCondition(t)+'。请核对仓库及目录后刷新。'));
  for(const msg of t.warnings||[]) body.append(box('reason wait',msg));
  if(task) body.append(section('关联运行',jumps(task),box('subline',status(task.execution),status(task.delivery),status(task.review))));
  const stats=facts([['占用',treeCondition(t)],['工作区',cleanliness(t)],['修改文件',amount(t.changed_files)],['未跟踪',amount(t.untracked_count)],
    ['起始引用',t.base_ref||'未登记','mono'],['起始提交',t.base_commit&&copy(t.base_commit,t.base_commit.slice(0,12)),'mono'],
    ['相对起始',delta(t.ahead,t.behind),'mono'],['HEAD',t.head_commit&&copy(t.head_commit,t.head_commit.slice(0,12)),'mono'],
    ['目标分支',t.target_ref||'未指定','mono'],['相对目标',delta(t.target_ahead,t.target_behind),'mono'],
    ['合入状态','暂无合入证据'],['最后扫描',stamp(t.scanned_at,'full'),'mono'],
    ['执行者',t.agent||'未关联'],['运行 ID',t.run_id&&copy(t.run_id),'mono'],['路径',t.path&&copy(t.path),'mono']]);
  const files=box('file-list');
  for(const f of t.files||[]) files.append(box('file-line',el('code','muted',f.status),el('code','',f.path)));
  if(t.files_truncated) files.append(el('small','','文件较多，列表已截断。'));
  if(t.untracked_count){
    files.append(el('small','muted','未跟踪文件仅列名称。'));
    if(task?.kind==='owner'&&task.request)files.append(keyed(button('查看本轮交付',()=>mailbox.go({
      source:task.source,project:task.project,request:task.request
    }),'text','file'),'tree:delivery'));
  }
  if(!t.files?.length) files.append(unavailable('当前没有可列出的文件变更。'));
  const portion=t.scope==='run'?'本轮差异':'工作区差异';
  const source=t.diff?patch(t.diff):unavailable('没有可安全预览的差异。');
  const diffs=section(portion,source);
  diffs.id='diff';
  if(t.truncated) diffs.append(el('small','wait','预览已截断，请在本机核对完整差异。'));
  if(t.status==='active') body.append(section('文件变更',files),diffs);
  body.append(section('分支与占用',stats));
  const actions=box('detail-actions');
  if(t.branch&&t.status==='active') actions.append(keyed(button('复制分支',()=>copyValue(t.branch),'secondary','copy'),'branch:copy'));
  if(t.path) actions.append(keyed(button('复制路径',()=>copyValue(t.path),'secondary','copy'),'path:copy'));
  if(task) actions.append(keyed(button('发消息',()=>openComposer(task),'primary','write'),'tree:compose'));
  actions.hidden=!actions.childElementCount;
  inspector.replaceChildren(topLine('工作树',t.run_id),body,actions);
}

let timer,loading=false,queued=false;
let startArgs=Object.fromEntries(new URLSearchParams(location.search));
function schedule() {
  clearTimeout(timer);
  if(!document.hidden) timer=setTimeout(()=>refresh(),state.data?.pending?600:state.view==='messages'?5000:12000);
}
function setTime() {
  const d=state.data;
  if(!d) return;
  const msg='上次刷新 '+stamp(state.last,'full').slice(11);
  $('refreshed').textContent=msg;
  $('refreshed').title='本机状态读取于 '+stamp(d.as_of,'full');
  $('sync-state').textContent=matchMedia('(max-width:760px)').matches?msg:
    d.pending?'工作树扫描中':'本机 · '+(d.devices.filter(d=>d.status==='在线').length)+' 台协作设备在线';
}
async function collect(force) {
  for(let attempt=0;attempt<3;attempt++){
    const payload=await api('snapshot',{refresh:force&&!attempt?'1':null});
    let retry=false;
    while(payload.next!=null){
      const more=await api('snapshot',{revision:payload.revision,offset:payload.next});
      if(more.restart){retry=true;break}
      if(more.revision!==payload.revision||more.next&&more.next<=payload.next) throw new Error('列表已更新，请重新刷新。');
      payload.tasks.push(...more.tasks);payload.next=more.next;
    }
    if(retry)continue;
    if(payload.tasks.length===payload.total && new Set(payload.tasks.map(taskKey)).size===payload.total) return payload;
  }
  throw new Error('任务正在变化，请稍后刷新。');
}
function updateMaps(data) {
  state.taskMap=new Map(data.tasks.map(t=>[taskKey(t),t]));
  state.treeMap=new Map(data.trees.filter(t=>t.call_id).map(t=>[roundKey(t),t]));
  state.groups=new Map(data.groups.map(g=>[g.project+':'+g.id,g]));
  state.projectMap=new Map(data.projects.map(p=>[p.id,p]));
  state.deviceMap=new Map(data.devices.map(d=>[d.id,d]));
  state.people=new Map(data.agents.map(p=>[p.id,p]));
}
async function refresh(force=false) {
  if(loading){queued=queued||force;return}
  loading=true;clearTimeout(timer);
  if(force) $('refresh').setAttribute('aria-busy','true');
  try{
    const d=await collect(force);
    const hash=[d.revision,d.pending,d.scanned_at,JSON.stringify(d.trees),JSON.stringify(d.issues)].join(':');
    const changed=state.renderVersion!==hash;
    const revisionChange=!!state.data && state.data.revision!==d.revision;
    state.data=d;state.last=Date.now()/1000;setTime();notice(d.issues.join(' · '));
    if(changed||force){
      updateMaps(d);
      // A missing or invalid picture stays quiet during polling. Manual refresh retries it.
      for(const [id,value] of pictures) {
        if(!state.people.has(id) || (force && !value)) pictures.delete(id);
      }
      syncOptions();
      if(!state.loaded) {
        state.loaded=true;applyEntry(startArgs);
      }else{
        draw();
        const side=state.selection;
        if(side && (force||revisionChange||!d.pending||!side.id)) {
          if(side.mail) mailbox.inspect(side,true);
          else if(side.id) inspectTree(side,{update:true,focus:false});
          else inspectTask(side,{update:true,focus:false});
        }
      }
      state.renderVersion=hash;
    }
    if(state.view==='messages') await mailbox.refresh();
  }catch(e) {
    notice((state.loaded?'保留上次数据。':'')+e.message,true);
    if(!state.loaded) content.replaceChildren(empty('error','工作台暂不可用','检查本机服务后再试。',
        button('重新加载',()=>refresh(true),'secondary')));
  }finally{
    loading=false; $('refresh').removeAttribute('aria-busy');
    if(queued){queued=false;refresh(true)}else schedule();
  }
}
function applyEntry(params={}) {
  const view=Object.hasOwn(names,params.view)?params.view:'tasks';
  if(!state.data) {startArgs=params;return}
  if(params.project && state.projectMap.has(params.project)) $('project').value=params.project;
  else $('project').value='';
  switchView(view,true);
  if(view==='messages') openComposer(null,params);
}
window.__collabOpen=applyEntry;
$('refresh').onclick=()=>refresh(true);
$('compose').onclick=()=>openComposer();
$('clear').onclick=()=>resetAll();
$('filter-button').onclick=()=>{
  const open=$('controls').classList.toggle('filtering');
  $('filter-button').setAttribute('aria-expanded',String(open));
};
for (const id of filterKeys) $(id).onchange=()=>{
  if(id==='project') state.group=null;
  applyFilters();
};
$('search').addEventListener('input',applyFilters);
for(const btn of document.querySelectorAll('#sections button')) btn.onclick=()=>switchView(btn.dataset.view,true);
document.addEventListener('keydown',e=>{
  if(document.querySelector('dialog[open]')||e.isComposing) return;
  if (e.key==='Escape') {
    if(!inspector.hidden) closeInspect();
    else if(document.body.classList.contains('side-open')) hideSide();
    else if(document.activeElement===$('search')) {$('search').value='';applyFilters()}
    else if($('controls').classList.contains('filtering')) $('filter-button').click();
    return;
  }
  if(e.key==='/'&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!e.target.closest('textarea,input,select,[contenteditable]')) {
    e.preventDefault();
    if(sheet.matches) closeInspect(false);
    hideSide(false);$('search').focus();
  }
  if(e.key==='Tab'){
    const target=!inspector.hidden&&sheet.matches?inspector:
      small.matches&&document.body.classList.contains('side-open')?side:null;
    if(!target) return;
    const focusable=[...target.querySelectorAll('button:enabled,input,select,summary,[tabindex="0"]')].filter(n=>n.getClientRects().length);
    if(!focusable.length)return;
    // Some WebKit hosts skip buttons when Full Keyboard Access is off.
    // A modal surface must still offer the same ordered loop on both platforms.
    const count=focusable.length,index=focusable.indexOf(document.activeElement);
    e.preventDefault();
    focusable[index<0?(e.shiftKey?count-1:0):(index+(e.shiftKey?-1:1)+count)%count].focus();
  }
});
document.addEventListener('visibilitychange',()=>{
  if(document.hidden) clearTimeout(timer);
  else refresh();
});
window.addEventListener('resize',setTime);
const mailbox=createMailbox({
  $,state,el,group,span,box,icon,button,keyed,iconButton,label,copy,api,actor,avatar,stamp,clock,short,status,marked,
  empty,section,fold,facts,patch,toast,replaceAnchored,activeKey,content,inspector,closeInspect,focusInspect,
  topLine,modalRules,crumbs,sidebar,nodeName,spaces,contains,inspectTask,switchView,resetAll,refresh
});
function openComposer(t,params){return mailbox.compose(t,params)}
setModes();
refresh();
