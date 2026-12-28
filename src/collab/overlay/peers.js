// Loaded only when the active project is bound to a local peer node.
import {workUI} from './peer_work.js';

export function createPeers({$, el, svgEl, sceneButton: button, field, choices, sceneRequest: request,
                             sizeLabel, fileList, openModal, closeModal, state, frameViewer, frameTable, watchedDeliveries, refreshMixed}) {
  const bar = $('peer-bar'), feed = $('peer-feed');
  const actions = {'cursor.task':'Cursor 任务','video.render':'合成样片','video.verify':'独立复验',
                   'file.inspect':'文件检查','cursor.ask':'Cursor 只读测试'};
  const canCompose=p=>p.enabled && p.actions.some(a=>a!=='video.verify');
  const verdicts = {accept:'已通过', revise:'需修改', reject:'已拒绝'};
  const stages = {sending:'等待同步', waiting:'待接单', queued:'已排队', running:'执行中',
                  done:'已交付', failed:'执行失败', cancelled:'已取消', uncertain:'需核对', revoked:'已撤权'};
  const events = {...stages, sending:'已派单', review:'已验收', pickup:'已查收',
                  cancel_requested:'请求取消', revoked:'已撤权'};
  const tail = id => id.slice(-8);
  const stamp = t => new Date(t*1000).toLocaleString('zh-CN', {
    month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false
  });
  const shortTime = t => new Date(t*1000).toLocaleTimeString('zh-CN', {hour12:false});
  function listTime(seconds) {
    const date=new Date(seconds*1000), today=new Date();
    const pair=n=>String(n).padStart(2,'0');
    const clock=[date.getHours(),date.getMinutes(),date.getSeconds()].map(pair).join(':');
    if (today.toDateString()===date.toDateString()) return clock;
    const year=today.getFullYear()===date.getFullYear()?'':date.getFullYear()+'-';
    return year+pair(date.getMonth()+1)+'-'+pair(date.getDate())+' '+clock;
  }
  const nodeLabel = p => p.label + ' · ' + tail(p.id);
  const status = p => !p.enabled ? '已撤权' : !p.online ? '离线' : p.worker ? '在线' : '执行器未启动';
  const sheet = () => el('div','scene-sheet peer-sheet');
  const note = s => el('p','peer-caption',s);
  const row = (...items) => {const r=el('div','m-acts'); r.append(...items); return r;};
  const work=workUI({el,button,field,choices,note,row,sizeLabel,frameTable,frameViewer,watchedDeliveries});
  const getPeer = id => snapshot?.peers.find(p=>p.id===id);
  const local = button('本机消息', ()=>switchTo(false), 'peer-tab');
  const cross = button('跨设备', ()=>switchTo(true), 'peer-tab');
  const post = button('＋ 派单', ()=>composer(), 'run-primary');
  post.id='peer-post';
  post.setAttribute('aria-label','跨设备派单');
  local.setAttribute('aria-controls','feed');
  cross.setAttribute('aria-controls','peer-feed');
  let project=null, snapshot=null, crossTab=true, todo=false, pages=[null], signature='', requestNo=0;
  let detailView=null, serial=0, filters={}, context=null, pinLatest=true;
  const combined=()=>context==='*';
  const activeScope=()=>context===state.project && (project===context || (combined()&&state.peerHome===project));
  const projectTitle=()=>state.projects.find(p=>p.id===project)?.name || project;
  const newest=()=>{pinLatest=true;};

  function icon(type) {
    const big = type === 'nodes';
    const paths = {
      nodes:'M3 4h13v10H3zM6 18h6M9 14v4M16 9h5v11h-6v-6',
      out:'M4 12h15M13 5l7 7-7 7',
      in:'M20 12H5m6-7-7 7 7 7'
    };
    const size=big?19:14;
    const svg=svgEl('svg',{viewBox:'0 0 24 24',width:size,height:size,fill:'none',stroke:'currentColor',
      'stroke-linejoin':'round','stroke-linecap':'round','stroke-width':big?1.7:2,'aria-hidden':'true'});
    svg.append(svgEl('path',{d:paths[type]}));
    return svg;
  }
  function switchTo(flag) {
    crossTab=flag;
    signature=''; newest();
    if(project&&!combined()) try {localStorage.setItem('collab-peer-tab-'+project,flag?'cross':'local');} catch {}
    local.setAttribute('aria-pressed',String(!flag));
    cross.setAttribute('aria-pressed',String(flag));
    $('hud').classList.toggle('peer-view',flag && !!project);
    feed.hidden=!flag || !project;
    if (project) sync(project);
  }
  function collapse(flag) {
    if (flag) {
      requestNo++; serial++; signature=''; snapshot=null; detailView=null;state.peerMix=null;newest();
      feed.replaceChildren();
    } else if (project) sync(project);
  }
  function api(op, data, active=project) {
    if (!active || active!==project || !activeScope()) throw new Error('项目已切换，请重新核对');
    return request('/api/peer',{op, project:active, ...data});
  }
  function changePage(before, back=false) {
    if (back) pages.pop();
    else if (before) pages.push(before);
    else pages=[null];
    newest();
    sync(project);
  }
  async function sync(next) {
    const n=++requestNo;
    if (next!==project || context!==state.project) {
      const hadMix=state.peerMix;
      context=state.project; state.peerMix=null; newest();
      local.textContent=combined()?'全部消息':'本机消息';
      if(hadMix && combined() && !next) refreshMixed();
      if ($('mcontent').querySelector('.peer-sheet')) closeModal();
      project=next; pages=[null]; todo=false; filters={}; signature=''; snapshot=null; serial++; detailView=null;
      feed.replaceChildren();
      if (project) {
        if(combined()) crossTab=false;
        else try {crossTab=state.showPeers || localStorage.getItem('collab-peer-tab-'+project)!=='local';} catch {crossTab=true;}
        if(state.showPeers) try {localStorage.setItem('collab-peer-tab-'+project,'cross');} catch {}
        state.showPeers=false;
      }
      bar.replaceChildren(local,cross,post);
      bar.hidden=!project;
      $('hud').classList.toggle('peer-view',!!project && crossTab);
      local.setAttribute('aria-pressed',String(!crossTab));
      cross.setAttribute('aria-pressed',String(crossTab));
      feed.hidden=!project || !crossTab;
      post.disabled=true;
    }
    if (!project || state.deferFeed) return;
    const mixed=combined()&&!crossTab;
    const qs=new URLSearchParams({project, grouped:'1', ...(mixed?{}:filters)});
    if (!mixed && todo) qs.set('todo','1');
    if (!mixed && pages.length>1) qs.set('before',pages[pages.length-1]);
    try {
      const data=await request('/api/peer?'+qs);
      if (n!==requestNo || state.deferFeed || !activeScope()) return;
      snapshot=data;
      state.peerAttention=data.attention;
      cross.textContent='跨设备'+(data.attention?' · '+data.attention:'');
      post.disabled=!data.peers.some(canCompose);
      const sig=JSON.stringify([mixed,projectTitle(),new Date().toDateString(),qs.toString(), data.node, data.worker, data.jobs, data.more, data.attention,
        data.peers.map(({last_seen,...p})=>p)]);
      if (sig!==signature) {
        signature=sig;
        if(mixed) {
          feed.replaceChildren();
          state.peerMix={jobs:data.jobs.slice().reverse(),card:jobCard,more:data.more,open:()=>{
            pages=[null,data.more]; filters={}; todo=false;
            switchTo(true);
          }};
          refreshMixed();
        } else render(data);
      }
      if (detailView?.root.isConnected && !detailView.busy) {
        const view=detailView;
        const job=data.jobs.find(j=>j.ref.origin===view.ref.origin && j.ref.run_id===view.ref.run_id);
        const online=getPeer(view.peer)?.online;
        if ((job && job.updated!==view.updated) || online!==view.online || (!job && view.pending)) {
          if (view.dirty) {
            if (!view.update.textContent) view.update.textContent='设备或工单状态已变化，请重新核对此轮。';
            view.refresh.hidden=false;
          } else showDetail(view.ref,view.root);
        }
      } else if (!detailView?.root.isConnected) detailView=null;
    } catch (err) {
      if (n!==requestNo) return;
      signature=''; snapshot=null; post.disabled=true;
      feed.replaceChildren(el('p','scene-warn', '设备队列暂不可用，正在重试。'));
    }
  }
  function devicePanel(data) {
    const panel=el('details','peer-devices');
    panel.open=!!feed.querySelector('.peer-devices[open]');
    const summary=el('summary'), image=el('span','peer-device-icon'), info=el('span','peer-device-text');
    image.append(icon('nodes'));
    const enabled=data.peers.filter(p=>p.enabled);
    const live=enabled.filter(p=>p.online && p.worker);
    const one=enabled.length===1 && enabled[0];
    const caption=!data.peers.length?'未配对':!enabled.length?'已撤权':one?status(one):live.length+'/'+enabled.length+' 在线';
    const pending=enabled.reduce((n,p)=>n+p.pending,0);
    info.append(el('strong','',one?one.label:'设备与连接'),
      el('small','', '本机 · '+data.node.label+(pending?'　'+pending+' 条待同步':'')));
    summary.append(image,info,el('span',live.length?'peer-online':'peer-away',caption));
    panel.append(summary);
    const head=(prefix,p,text,ok)=>{
      const line=el('div','peer-device-head');
      const label=el('span','peer-device-title');
      label.append(el('strong','',prefix+p.label),el('code','peer-short-id',tail(p.id)));
      line.append(label,el('span',ok?'peer-online':'peer-away',text));
      return line;
    };
    const here=el('div','peer-device-item');
    here.append(head('本机 · ',data.node,data.worker?'接单中':'执行器未启动',data.worker));
    if (!data.worker) here.append(el('p','peer-advice','请启动本机执行器。等待期间仍可收发工单。'));
    panel.append(here);
    if (!data.peers.length) panel.append(note('尚未配对。在两端初始化节点后，从能连接另一端的电脑添加设备。'));
    for (const p of data.peers) {
      const item=el('div','peer-device-item');
      item.append(head('',p,status(p),p.online&&p.worker));
      if (p.enabled) {
        const meta=el('div','peer-device-meta');
        meta.append(el('span',p.pending?'is-pending':'','待同步 '+p.pending+' 条'),
          el('span','',p.last_seen?'上次通信 '+stamp(p.last_seen):'尚未连接'));
        item.append(meta);
        for (const [label,list] of [['可派单',p.actions],['可接单',p.inbound]]) {
          const caps=el('div','peer-cap-row');
          caps.append(el('span','',label),el('span','',list.map(a=>actions[a]||a).join('、')||'无'));
          item.append(caps);
        }
      }
      let advice='';
      if (!p.enabled) advice='历史工单仍可查看。要恢复协作，请使用新节点重新配对。';
      else if (!p.online) advice=(p.error?p.error+'。':'')+'检查两端网络和 SSH 连接。'+
        (p.actions.length?'此时可先派单，恢复后自动投递。':'');
      else if (!p.worker) advice='请在对端启动执行器。已投递的工单会排队等待。';
      else if (!p.actions.length) advice='对方未开放可派任务，请在接单设备核对授权。';
      if (advice) item.append(el('p','peer-advice',advice));
      panel.append(item);
    }
    return panel;
  }
  function route(job) {
    const dir=job.direction, p=getPeer(job.peer);
    const sameName=p && snapshot.peers.filter(q=>q.label===p.label).length>1;
    const name=p ? (sameName ? nodeLabel(p) : p.label) : tail(job.peer);
    const tag=el('span','peer-route '+dir);
    tag.append(icon(dir), el('span','peer-route-name',(dir==='out'?'发往 ':'来自 ')+name));
    return tag;
  }
  function badge(j) {
    let label=stages[j.state], cls='';
    if (!getPeer(j.peer)?.enabled && !j.review) {label='已撤权';}
    else if (j.cancelling) {label='取消待确认'; cls='wait';}
    else if (j.review) {label=verdicts[j.review.verdict]; cls=j.review.verdict==='accept'?'ok':'issue';}
    else if (j.state==='done') {
      label=j.direction==='out'?(j.acked?'待验收':'待查收'):(j.acked?'对方已查收':'已交付');
      cls=j.direction==='out'?'wait':'ok';
    } else if (j.state==='waiting') {label=j.direction==='in'?'待我确认':'待对方确认';cls='wait';}
    else if (['failed','uncertain'].includes(j.state)) cls='issue';
    else if (['queued','running'].includes(j.state)) cls='work';
    return el('span','peer-state '+cls,label);
  }
  function applyFilters(values) {
    filters=Object.fromEntries(Object.entries(values).filter(([,v])=>v));
    pages=[null]; newest();
    sync(project);
  }
  function findJobs(data) {
    const root=sheet(), bound=project;
    const search=field(root,'工单名称或编号',el('input'));
    search.type='search'; search.maxLength=80; search.id='peer-query';
    search.placeholder='名称关键词，或工单、轮次编号后四位以上';
    search.value=filters.query||'';
    const device=field(root,'设备',choices([['','全部设备'],
      ...data.peers.map(p=>[p.id,nodeLabel(p)+(p.enabled?'':' · 已撤权')])],filters.device||''));
    device.id='peer-device-filter';
    const direction=field(root,'收发方向',choices([['','全部方向'],['out','我发出的'],['in','我收到的']],filters.direction||''));
    direction.id='peer-direction';
    const submit=()=>{
      if (bound!==project || !root.isConnected) return;
      closeModal();
      applyFilters({device:device.value,direction:direction.value,query:search.value.trim()});
    };
    search.addEventListener('keydown',e=>{
      if (e.key==='Enter' && !e.isComposing) {e.preventDefault();submit();}
    });
    root.append(row(button('查看结果',submit,'run-primary'),button('清除条件',()=>{
      closeModal(); applyFilters({});
    })));
    openModal('查找跨设备工单',root);
    search.focus();
  }
  function jobCard(j,mixed=false) {
    const b=el('button','peer-item'+(mixed?' peer-mixed':'')), a=el('span','peer-row'), desc=el('span','peer-sub');
    b.type='button'; b.dataset.run=j.ref.run_id;
    b.dataset.call=j.ref.call_id; b.dataset.sent=String(j.created); b.dataset.project=project;
    const time=el('time','peer-time',listTime(j.created));
    time.dateTime=new Date(j.created*1000).toISOString();
    if(mixed) {
      const scope=el('span','peer-context');
      scope.append(el('span','peer-kind','跨设备'),el('span','peer-project',projectTitle()),time);
      b.append(scope);
    }
    a.append(el('strong','peer-row-title',j.subject),badge(j));
    desc.append(route(j),el('span','peer-action',actions[j.action]));
    if(!mixed) desc.append(time);
    b.append(a,desc);
    if (j.round_count>1) b.append(note(j.round_count+' 轮 · 点击切换并核对各轮交付'));
    b.title=j.subject;
    b.onclick=()=>showDetail(j.ref);
    return b;
  }
  function render(data) {
    const top=devicePanel(data), filter=el('div','peer-filter'), tabs=el('div');
    const focused=feed.contains(document.activeElement) ? document.activeElement : null;
    const old=feed.querySelector('.peer-scroll');
    const scroll=old?.scrollTop||0;
    const stay=pinLatest || !old || old.scrollHeight-old.clientHeight-scroll<28;
    const anchor=!stay && [...old.querySelectorAll('.peer-item')].find(n=>n.offsetTop+n.offsetHeight>scroll);
    const offset=anchor ? anchor.offsetTop-scroll : 0;
    pinLatest=false;
    for (const [flag,name] of [[false,'全部工单'],[true,'待我处理 '+data.attention]]) {
      const b=el('button','',name);
      b.setAttribute('aria-pressed',String(todo===flag));
      b.onclick=()=>{todo=flag;changePage(null);};
      b.id=flag?'peer-todo':'peer-all';
      tabs.append(b);
    }
    const find=el('button','peer-find','查找');
    find.id='peer-find'; find.type='button';
    find.setAttribute('aria-haspopup','dialog');
    find.setAttribute('aria-label','查找跨设备工单');
    find.onclick=()=>findJobs(data);
    const lens=svgEl('svg',{viewBox:'0 0 24 24',width:14,height:14,fill:'none',stroke:'currentColor',
      'stroke-width':2,'stroke-linecap':'round','aria-hidden':'true'});
    lens.append(svgEl('circle',{cx:10,cy:10,r:6.5}),svgEl('path',{d:'m15 15 6 6'}));
    find.prepend(lens);
    filter.append(tabs, find);
    const tags=el('div','peer-filters-active');
    const device=filters.device&&getPeer(filters.device);
    const criteria=[filters.query && '“'+filters.query+'”',device&&nodeLabel(device),
      filters.direction && (filters.direction==='in'?'我收到的':'我发出的')].filter(Boolean);
    if (criteria.length) {
      const reset=el('button','','清除');
      reset.type='button'; reset.onclick=()=>applyFilters({});
      reset.setAttribute('aria-label','清除查找条件');
      tags.append(el('span','',criteria.join(' · ')),reset);
    }
    const list=el('div','peer-list');
    for (const job of data.jobs.slice().reverse()) list.append(jobCard(job));
    if (!data.jobs.length) {
      const empty=el('div','peer-empty');
      empty.setAttribute('role','status');
      if (criteria.length) empty.append(el('h3','','没有符合条件的工单'),
        el('p','',todo?'试试切换到「全部工单」，或清除查找条件。':'换个关键词或清除查找条件。'));
      else empty.append(el('h3','',todo?'已处理完毕':'还没有跨设备工单'),
                        el('p','',todo?'新待办会自动出现在这里。':post.disabled?'请先配对设备。':'点击右上角「派单」，选择设备和任务。'));
      list.append(empty);
    }
    const header=el('div','peer-head'), clip=el('div','peer-scroll');
    header.append(top,filter,tags);
    if (data.more) clip.append(button('查看更早的工单',()=>changePage(data.more),'peer-pager'));
    clip.append(list);
    if (pages.length>1) clip.append(button('查看更新的工单',()=>changePage(null,true),'peer-pager'));
    feed.replaceChildren(header,clip);
    const match=anchor && [...list.children].find(n=>n.dataset.run===anchor.dataset.run);
    clip.scrollTop=stay ? clip.scrollHeight : match ? match.offsetTop-offset : scroll;
    if (focused) {
      const same=focused.dataset.run ? [...list.children].find(n=>n.dataset.run===focused.dataset.run)
        : focused.tagName==='SUMMARY' ? top.querySelector('summary') : focused.id ? $(focused.id) : null;
      (same||find).focus({preventScroll:true});
    }
  }

  function bytesToBase64(bytes) {
    let binary='';
    for (let i=0; i<bytes.length; i+=4096)
      binary+=String.fromCharCode(...bytes.subarray(i,i+4096));
    return btoa(binary);
  }
  function makeID() {
    return 'call_'+Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');
  }
  function composer(prior=null) {
    const peers=snapshot?.peers.filter(p=>canCompose(p) && (!prior||p.id===prior.peer));
    if (!peers?.length) return;
    serial++; detailView=null;
    const bound=project, root=sheet(), edit=sheet(), check=el('div','peer-check'), warning=el('p','scene-warn');
    warning.setAttribute('role','alert');
    if(combined()) edit.append(note('派单项目 · '+projectTitle()));
    const peer=field(edit,'目标设备',choices(peers.map(p=>[p.id,nodeLabel(p)+' · '+status(p)])));
    peer.id='peer-target';
    if (peers.length>1) {
      peer.insertBefore(new Option('请选择目标设备',''),peer.firstChild);
      peer.value='';
    }
    const editor=work.editor(prior);
    const action=field(edit,'任务',el('select')), subject=field(edit,'工单名称',el('input'));
    action.id='peer-action'; subject.id='peer-subject'; subject.maxLength=80;
    const payload=el('div','scene-sheet'), tabs=el('div','peer-tabs');
    const input=el('textarea'), file=el('input'), size=note('');
    file.type='file'; file.id='peer-file'; input.rows=3; input.id='peer-text';
    input.value='Collab 跨设备检查\n这是一条 UTF-8 测试消息。';
    const textTab=button('文本',()=>useFile(false)), fileTab=button('本地文件',()=>useFile(true));
    tabs.append(textTab,fileTab);
    const textBox=el('div'), fileBox=el('div');
    field(textBox,'检查内容',input);
    field(fileBox,'检查文件',file);
    let isFile=false, lastDefault='', pending=false;
    const selected=()=>getPeer(peer.value);
    function measure() {
      const f=file.files[0], length=isFile ? f?.size : new TextEncoder().encode(input.value).length;
      size.textContent=(length!=null?sizeLabel(length)+' / 512 KiB · ':'')+'只发送内容，不发送文件路径。';
      return length;
    }
    function useFile(flag) {
      isFile=flag;
      textTab.setAttribute('aria-pressed',String(!flag));
      fileTab.setAttribute('aria-pressed',String(flag));
      textBox.hidden=flag; fileBox.hidden=!flag;
      warning.textContent=''; measure();
    }
    function changeAction() {
      const ask=action.value==='cursor.ask';
      const name=action.value==='cursor.task'?'':action.value==='video.render'?'5 秒样片':
        ask?'Cursor 只读连通测试':action.value==='file.inspect'?'校验文件':'';
      subject.placeholder='填写便于查找的任务名称';
      if (!subject.value.trim() || subject.value===lastDefault) subject.value=name;
      lastDefault=name;
      if (action.value==='cursor.task') payload.replaceChildren(editor.task);
      else if (action.value==='video.render') payload.replaceChildren(editor.video);
      else if (!action.value) payload.replaceChildren(note('先选择设备，查看它可以接收的任务。'));
      else if (ask) payload.replaceChildren(el('div','peer-info','由接单端生成三数求和题。Cursor 只收到样题，不会收到工单名称、文件或自定义指令。'),
        note('对方逐单确认后才会调用已登录的 Cursor，可能消耗模型额度。'));
      else payload.replaceChildren(tabs,textBox,fileBox,size);
      warning.textContent='';measure();
    }
    function changePeer() {
      const p=selected();
      action.replaceChildren();
      for (const a of Object.keys(actions)) if(a!=='video.verify' && p?.actions.includes(a)) action.add(new Option(actions[a],a));
      action.disabled=!p;
      changeAction();
    }
    input.oninput=measure; file.onchange=measure; action.onchange=changeAction; peer.onchange=changePeer;
    changePeer();
    if (prior) {
      action.value='cursor.task'; changeAction(); subject.value=prior.subject;
      peer.disabled=action.disabled=subject.disabled=true;
    }
    const next=button('核对派单',async()=>{
      if (pending) return;
      warning.textContent='';
      try {
        const p=selected(), a=action.value, title=subject.value.trim(), f=file.files[0];
        if (!p?.enabled || !p.actions.includes(a)) throw new Error('当前设备不可用，请重新选择。');
        if (!title || Array.from(title).length>80) throw new Error('请填写 1 至 80 字的工单名称。');
        const custom=a==='cursor.task'||a==='video.render';
        const spec=custom?editor.values(a):null;
        const ask=a==='cursor.ask', n=(ask||custom) ? 0 : measure();
        if (n==null || (!isFile && !ask && !custom && !n)) throw new Error('请填写文本或选择文件。');
        if (n>524288) throw new Error('内容超过 512 KiB，请选择较小的文件。');
        pending=true; next.disabled=true;
        const mode=isFile ? '文件 · '+f?.name : '文本';
        const compiled=custom ? await api('compile',{action:a,spec},bound) : null;
        const bytes=ask||custom ? new Uint8Array() : isFile ? new Uint8Array(await f.arrayBuffer()) : new TextEncoder().encode(input.value);
        if (!root.isConnected || n!==bytes.length || selected()?.id!==p.id || a!==action.value || subject.value.trim()!==title ||
            (custom && JSON.stringify(spec)!==JSON.stringify(editor.values(a))) ||
            (!custom && !ask && (mode!==(isFile?'文件 · '+file.files[0]?.name:'文本') || (isFile && f!==file.files[0]))))
          throw new Error('输入已变化，请重新核对。');
        const order={request_id:makeID(),peer:p.id,action:a,subject:title,data:compiled?.data||bytesToBase64(bytes)};
        const summary=el('div','peer-info');
        if(combined()) summary.append(note('所属项目 · '+projectTitle()));
        summary.append(el('strong','peer-title',title),el('div','',nodeLabel(p)+' · '+status(p)),
          el('div','',actions[a]+(ask?' · 需对方确认':' · '+sizeLabel(compiled?.size||bytes.length))));
        if (custom) {
          summary.append(a==='cursor.task'?work.describeTask(spec):work.describeVideo(spec));
          summary.append(note(a==='cursor.task'?'对方确认后将以上文本送入 Cursor 并保存独立副本。原项目保持不变。':
            '对方确认后合成。跨机复验另行授权。'));
        } else summary.append(note(ask?'将发送内置样题请求，确认后接单端才可选择是否运行。':mode+'。文件检查会把以上内容传到所选设备并保存在两端。'));
        if (!p.online || !p.worker) summary.append(el('p','scene-warn','目标暂不可接单，工单会排队等待。'));
        const back=button('返回编辑',()=>{edit.hidden=false;check.replaceChildren();warning.textContent='';});
        const send=button('确认派单',async()=>{
          if (pending) return;
          pending=true; send.disabled=back.disabled=true; warning.textContent='';
          try {
            let result;
            if (prior) {
              const {token}=await api('detail',{ref:prior.ref},bound);
              result=await api('revise',{ref:prior.ref,token,data:order.data},bound);
            } else result=await api('send',order,bound);
            if (bound!==project) return;
            if (root.isConnected) {
              todo=false; filters={}; pages=[null]; newest();
              switchTo(true);
              showDetail(result.ref);
            }
            await sync(bound);
          } catch(e) {
            warning.textContent=e.message+'。如未收到确认，可重试同一单。';
            send.disabled=back.disabled=false;
          } finally {pending=false;}
        },'run-primary');
        send.id='peer-send';
        edit.hidden=true; check.replaceChildren(summary,row(send,back));
        $('mcontent').scrollTop=0;
      } catch(e) {
        warning.textContent=e.message||'文件读取失败，请重选。';
      } finally {pending=false;next.disabled=false;}
    },'run-primary');
    next.id='peer-next';
    edit.append(payload,row(next,button('取消',closeModal)));
    root.append(edit,check,warning);
    openModal(prior?'修改后重发':'跨设备派单',root); $('mcontent').scrollTop=0;
  }
  function evidence(j) {
    const d=el('details'), box=el('div','peer-data');
    d.append(el('summary','peer-summary','轮次、校验记录与时间线'),box);
    const ids=[['项目',j.plan.project_uid],['派单设备',j.ref.origin],['执行设备',j.plan.target],
      ['工单',j.ref.call_id],['轮次',j.ref.run_id],['计划 SHA-256',j.ref.plan_id]];
    if (j.size) ids.push(['输入 SHA-256',j.plan.sha256]);
    if (j.delivery) ids.push(['交付',j.delivery.delivery_id],['清单 SHA-256',j.delivery.manifest_digest]);
    for (const [label,id] of ids) box.append(note(label),el('code','scene-hash',id));
    for (const h of j.history) {
      const entry=el('div','peer-stamp');
      entry.append(el('time','',stamp(h.stamp).split(' ')[0]+' '+shortTime(h.stamp)),el('span','',events[h.event]||h.event));
      box.append(entry);
    }
    return d;
  }

  async function showDetail(ref, previous=null) {
    const seq=++serial, bound=project;
    let root=previous;
    if (!root) {
      root=sheet(); root.append(note('正在核对此轮…'));
      openModal('跨设备工单',root); $('mcontent').scrollTop=0;
    }
    if (detailView) detailView.busy=true;
    const valid=()=>seq===serial && bound===project && root.isConnected;
    const reload=()=>showDetail(ref,root);
    let details;
    try {details=await api('detail',{ref},bound);}
    catch (e) {
      if (valid()) root.replaceChildren(el('p','scene-warn',e.message),button('重新核对',reload));
      return;
    }
    if (!valid()) return;
    const {job:j,token}=details, remote=getPeer(j.peer), origin=j.direction==='out';
    const update=el('p','scene-warn'), refresh=button('刷新此轮',reload);
    update.setAttribute('role','alert');
    const active=!['done','failed','cancelled','uncertain','revoked'].includes(j.state);
    const view=detailView={root,ref,update,refresh,peer:j.peer,online:remote?.online,updated:j.updated,
      pending:active,dirty:false,busy:false};
    const title=el('div','peer-info'), head=el('div','peer-row');
    head.append(route(j),badge(j));
    if(combined()) title.append(note('跨设备 · '+projectTitle()));
    title.append(head,el('div','peer-title',j.subject),
      note(actions[j.action]+' · '+(j.action==='cursor.ask'?'Ask':'输入 '+sizeLabel(j.size))+' · '+stamp(j.created)),
      note('轮次 '+tail(ref.run_id)+(j.delivery?'　交付 '+tail(j.delivery.delivery_id):'')));
    root.replaceChildren(title);
    if (j.rounds.length>1) {
      const select=choices(j.rounds.map(r=>[r.ref.run_id,stamp(r.created)+' · '+tail(r.ref.run_id)+' · '+(verdicts[r.verdict]||stages[r.state])]),ref.run_id);
      if (!j.rounds.some(r=>r.ref.run_id===ref.run_id)) select.add(new Option(tail(ref.run_id),ref.run_id,true,true));
      select.onchange=()=>showDetail(j.rounds.find(r=>r.ref.run_id===select.value).ref);
      field(root,'查看同一工单的其他轮次',select);
    }
    if (!remote?.enabled) root.append(el('p','scene-warn','设备已撤权，仅供查看。'));
    else if (!remote.online) root.append(el('p','scene-warn','设备离线，显示上次同步状态。连接恢复后会自动同步。'));
    else if (active && !remote.worker && origin) root.append(note('设备可收信，执行器尚未启动。'));
    if (j.reason) root.append(el('p','scene-warn',j.reason));
    if (origin && j.state==='uncertain') root.append(note('等待执行设备核对当前进程是否已退出。'));
    if (j.task) {
      root.append(work.describeTask(j.task));
      if (j.state==='waiting') root.append(el('p','peer-advice',origin?'等待对方核对并批准本轮。':
        '仅本次使用已登录的 Cursor。任务、条件和输入文件将送到模型服务，可能消耗额度。确认后 5 分钟未开工则失效。'));
    }
    if (j.video) {
      root.append(work.describeVideo(j.video));
      if (j.video.ref) root.append(row(button('查看原片 · '+tail(j.video.ref.run_id),()=>showDetail(j.video.ref))),
        note('两端核对同一份原片。复验重新解码全部 120 帧，再独立合成对照。原片仍需另行验收。'));
      if (j.checks?.length) for (const check of j.checks) root.append(row(
        button('复验单 · '+tail(check.ref.run_id)+' · '+(verdicts[check.review?.verdict]||stages[check.state]),
          ()=>showDetail(check.ref))));
    }
    if (j.question) {
      const question = el('details');
      question.append(el('summary','peer-summary','查看发给 Cursor 的完整样题'), el('p','peer-answer',j.question));
      const counts = j.question.match(/\d+/g) || [];
      root.append(note('只读求和 · '+counts.join(' + ')),question);
      if (j.state==='waiting') root.append(note(origin?'对方确认后才会调用 Cursor。':
        '仅本次使用当前设备的 Cursor，可能消耗额度。五分钟内未开工则许可失效。'));
    }
    if (j.delivery) {
      const report=el('div','peer-info');
      if (j.task||j.video) {
        work.result(j,report,view,{project:bound,...ref,...j.delivery});
      } else if (j.action==='cursor.ask') {
        report.append(el('strong','', 'Cursor 答案 · 已复核'), el('pre','peer-answer peer-number',j.files['answer.txt'].trim()));
      } else {
        const result=JSON.parse(j.files['report.json']);
        const desc=[result.binary?'二进制文件':'文本文件',sizeLabel(result.bytes)];
        if (result.utf8 && !result.binary) desc.push('UTF-8');
        if (result.lines!=null) desc.push(result.lines+' 行');
        const reportText=el('details');
        reportText.append(el('summary','peer-summary','查看文本报告'),el('pre','peer-answer',j.files['report.txt'].trim()));
        report.append(el('strong','','文件检查 · 已复核'),el('div','',desc.join(' · ')),
                      note('输入 SHA-256'),el('code','scene-hash',result.sha256),reportText);
      }
      const raw=el('details');
      const json=j.files['proof.json']||j.files['report.json']||j.files['task-receipt.json']||JSON.stringify(j.manifest,null,2);
      raw.append(el('summary','peer-summary',j.video?'查看交付清单':'查看 JSON 记录'),el('pre','peer-answer',json));
      const archive=el('a','cbtn peer-download','保存交付包');
      const params=new URLSearchParams({project:bound, ...ref, ...j.delivery, slot:'bundle'});
      archive.href='/api/peer-file?'+params; archive.download=j.delivery.delivery_id+'.zip';
      archive.title='下载本轮已校验的交付文件与清单，不改变查收状态';
      report.append(raw,fileList(j.manifest.files),row(archive));
      root.append(report);
    }
    if (j.review) {
      const verdict=el('div','peer-info');
      verdict.append(el('strong','',verdicts[j.review.verdict]),note(j.review.comment||'无补充意见'));
      root.append(verdict);
    }
    const controls=el('div','peer-verdict'), confirm=el('div','peer-check');
    function opButton(label,op,cls='',extra={}) {
      const b=button(label,async()=>{
        if (view.busy) return;
        view.busy=true; update.textContent='';
        const items=Array.from(root.querySelectorAll('button,input,select,textarea'));
        items.forEach(n=>n.disabled=true);
        try {
          const res=await api(op,{ref,token,...extra},bound);
          if (valid()) showDetail(res.ref);
          if (bound===project) sync(bound);
        } catch(e) {
          if (!valid()) return;
          view.busy=false; view.dirty=true;
          update.textContent=e.message;
          refresh.disabled=false;refresh.hidden=false;
          refresh.scrollIntoView({block:'nearest'});
        }
      },cls);
      b.dataset.op=op;
      return b;
    }
    function prepare(label,op,explain,extra={},danger=false) {
      view.dirty=true; controls.hidden=true;
      const back=button('返回',()=>{controls.hidden=false;confirm.replaceChildren();reload();});
      confirm.replaceChildren(el('strong','',label+' · '+tail(ref.run_id)),el('div','',explain),
        row(opButton('确认'+label,op,danger?'confirm':'run-primary',extra),back));
      confirm.scrollIntoView({block:'nearest'});
    }
    if (remote?.enabled) {
      if (!origin && j.state==='uncertain') {
        const settle=button('已核实进程退出',()=>prepare('结束本轮','reconcile',
          '只在核实执行已结束且没有可交付结果后确认。本轮记为失败，不会自动再调用模型，已用额度不退回。',{},true));
        settle.disabled=!remote.online;
        controls.append(note('若无法确认进程是否仍在执行，请保留当前状态。'),row(settle));
      }
      if (!origin && j.state==='waiting') {
        const label=j.task?'允许本次任务':j.video?(j.video.ref?'允许本次复验':'允许本次合成'):'本次允许 Cursor';
        const explain=j.task?'任务和所选文本交给 Cursor，仅写入本轮副本。不会执行或合入。':
          j.video?'本次只用 CPU 和本机媒体工具，交付将发回 '+nodeLabel(remote)+'。':
          '只运行上面这道题，结果将发回 '+nodeLabel(remote)+'。';
        const allow=button(label,()=>prepare('运行','allow',explain),'run-primary');
        allow.disabled=!remote.online || !snapshot?.worker;
        controls.append(row(allow,button('拒绝接单',()=>prepare('拒绝接单','decline','本次不会调用模型。',{},true))));
      }
      if (!origin && j.movie && remote.actions.includes('video.verify')) {
        const verify=button('派回原机复验',()=>prepare('派回复验','verify',
          '向 '+nodeLabel(remote)+' 发送这一轮的原片引用。对方需另行确认，原片的验收状态不变。',
          {delivery:j.delivery,request_id:makeID()}),'run-primary');
        verify.disabled=j.checks?.some(c=>!['done','failed','cancelled'].includes(c.state));
        controls.append(row(verify));
      }
      if (origin && active && !j.cancelling) {
        controls.append(row(button('取消本轮',()=>prepare('取消本轮','cancel','已发送的工单需要对端确认停止，已发生的模型调用不一定能撤回。',{},true))));
      } else if (j.cancelling) controls.append(note('正在等待执行端确认，完成与取消以执行端的实际结果为准。'));
      if (origin && j.delivery && !j.acked) {
        controls.append(row(opButton('标记已查收','pickup','run-primary',{delivery:j.delivery})),note('查收后，可以对本次交付作出验收决定。'));
      }
      if (origin && j.delivery && j.acked && !j.review) {
        if (j.movie) {
          const label=el('label','scene-check');
          label.append(view.played,document.createTextNode('已完整播放本轮成片，画面和运动符合要求'));
          controls.append(label);
        }
        const comment=field(controls,'验收意见',el('input'));
        comment.id='peer-comment'; comment.placeholder='要求修改或拒绝时请写明原因'; comment.maxLength=500;
        comment.oninput=()=>{view.dirty=true;};
        const decisions=row();
        for (const [verdict,label] of [['accept','通过本轮'],['revise','要求修改'],['reject','拒绝']]) {
          const b=button(label,()=>{
            const text=comment.value.trim();
            if (j.movie && verdict==='accept' && !view.played.checked) {
              update.textContent='请先完整播放本轮样片并勾选确认。';return;
            }
            if (!text && verdict!=='accept') {update.textContent='请先填写验收意见。';comment.focus();return;}
            update.textContent='';
            prepare(label,'review','只对交付 '+tail(j.delivery.delivery_id)+' 作出决定。'+
              (text?'意见为「'+text+'」。':'')+(verdict==='revise'?'不会自动重跑。':'提交后不可更改。'),
              {delivery:j.delivery,review:{verdict,comment:text,...(j.movie&&verdict==='accept'?{played:true}:{})}},verdict==='reject');
          },verdict==='accept'?'run-primary':verdict==='reject'?'danger':'');
          b.disabled=!remote.online; b.dataset.verdict=verdict; decisions.append(b);
        }
        controls.append(decisions);
        if (!remote.online) controls.append(note('请等待连接恢复后验收。'));
      }
      if (origin && ['done','failed','cancelled'].includes(j.state) && ref.run_id===j.rounds[0].ref.run_id
          && (!j.delivery || j.review)) {
        if(j.task && j.review?.verdict==='revise') {
          controls.append(row(button('修改后重发',()=>composer(j),'run-primary')),
            note('沿用这张工单，修改输入后另开一轮。接单端将重新确认。'));
        } else controls.append(row(button('重发新一轮',()=>prepare('重发','retry','保留原工单和交付，使用同一输入另开一轮。'+
          (j.action==='cursor.ask'?'对方需重新确认新的只读样题。':'')))));
      }
    }
    refresh.hidden=!active && !j.video;
    root.append(controls,confirm,update,evidence(j),row(refresh,button('返回列表',closeModal)));
  }
  return {sync, collapse};
}
