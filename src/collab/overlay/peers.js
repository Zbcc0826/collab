// Loaded only when the active project is bound to a local peer node.
import {workUI} from './peer_work.js';

export function createPeers({$, el, svgEl, sceneButton: button, field, choices, sceneRequest: request,
                             sizeLabel, fileList, openModal, closeModal, state, frameViewer, frameTable, historyPager, refreshLocal}) {
  const bar = $('peer-bar'), feed = $('peer-feed');
  const actions = {'cursor.task':'Cursor 任务','cursor.project':'Cursor 多文件','codex.project':'Codex','agy.project':'agy',
                   'cursor-grok.project':'Cursor Grok','cursor-claude.project':'Cursor Claude',
                   'video.render':'合成样片','video.verify':'独立复验',
                   'file.inspect':'文件检查','cursor.ask':'Cursor 只读测试'};
  const verdicts = {accept:'已通过', revise:'需修改', reject:'已拒绝'};
  const stages = {prepared:'待启动', sending:'等待同步', waiting:'待接单', queued:'已排队', running:'执行中',
                  done:'已交付', failed:'执行失败', cancelled:'已取消', uncertain:'需核对', revoked:'已撤权'};
  const events = {...stages, sending:'已派单', review:'已验收', pickup:'已查收',
                  export_requested:'申请导出', export_approved:'已允许导出', exported:'已导出本轮交付',
                  export_denied:'拒绝导出', export_expired:'申请已过期', export_invalid:'申请已失效',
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
  const status = p => !p.enabled ? '已撤权' : p.online ? '在线' : '离线';
  const sheet = () => el('div','scene-sheet peer-sheet');
  const note = s => el('p','peer-caption',s);
  const row = (...items) => {const r=el('div','m-acts'); r.append(...items); return r;};
  const work=workUI({el,note,sizeLabel,frameTable,frameViewer});
  const getPeer = id => snapshot?.peers.find(p=>p.id===id);
  const local = button('本机消息', ()=>switchTo(false), 'peer-tab');
  const cross = button('跨设备', ()=>switchTo(true), 'peer-tab');
  local.setAttribute('aria-controls','feed');
  cross.setAttribute('aria-controls','peer-feed');
  let project=null, snapshot=null, crossTab=true, todo=false, signature='', requestNo=0;
  let detailView=null, serial=0, filters={}, context=null, pinLatest=true;
  const combined=()=>context==='*';
  const activeScope=()=>context===state.project && (project===context || (combined()&&state.peerHome===project));
  const projectTitle=()=>state.projects.find(p=>p.id===project)?.name || project;
  const past = historyPager(()=>sync(project,true));
  function reset() {
    requestNo++; past.reset();
    signature=''; pinLatest=true; snapshot=null;
  }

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
    reset();
    if(project&&!combined()) try {localStorage.setItem('collab-peer-tab-'+project,flag?'cross':'local');} catch {}
    local.setAttribute('aria-pressed',String(!flag));
    cross.setAttribute('aria-pressed',String(flag));
    $('hud').classList.toggle('peer-view',flag && !!project);
    feed.hidden=!flag || !project;
    state.peerTab=!feed.hidden;
    state.msgSeq++;
    if (flag && project) sync(project);
    else { feed.replaceChildren(); state.pinBottom=true; refreshLocal(); }
  }
  function collapse(flag) {
    if (flag) {
      reset(); serial++; detailView=null;state.peerMix=null;
      feed.replaceChildren();
    } else if (project) sync(project);
  }
  function api(op, data, active=project) {
    if (!active || active!==project || !activeScope()) throw new Error('项目已切换，请重新核对');
    return request('/api/peer',{op, project:active, ...data});
  }
  function mixed(data, older) {
    const old=older ? state.peerMix?.jobs || [] : [];
    const jobs=[...new Map([...old,...data.jobs].map(job=>[job.ref.origin+'/'+job.ref.call_id,job])).values()];
    snapshot={...data,jobs};
    checkDetail(snapshot);
    return {jobs,card:jobCard};
  }
  async function sync(next, older=false) {
    const changed=next!==project || context!==state.project;
    if (changed) {
      reset();
      context=state.project; state.peerMix=null;
      local.textContent=combined()?'全部消息':'本机消息';
      if ($('mcontent').querySelector('.peer-sheet')) closeModal();
      project=next; todo=false; filters={}; serial++; detailView=null;
      feed.replaceChildren();
      if (project) {
        if(combined()) crossTab=false;
        else try {crossTab=state.showPeers || localStorage.getItem('collab-peer-tab-'+project)!=='local';} catch {crossTab=true;}
        if(state.showPeers) try {localStorage.setItem('collab-peer-tab-'+project,'cross');} catch {}
        state.showPeers=false;
      }
      bar.replaceChildren(local,cross);
      bar.hidden=!project;
      $('hud').classList.toggle('peer-view',!!project && crossTab);
      local.setAttribute('aria-pressed',String(!crossTab));
      cross.setAttribute('aria-pressed',String(crossTab));
      feed.hidden=!project || !crossTab;
      state.peerTab=!feed.hidden;
    }
    cross.textContent='跨设备'+(state.peerAttention?' · '+state.peerAttention:'');
    if (!project || !crossTab || state.deferFeed || (past.busy && !older)) return;
    const n=++requestNo;
    const qs=new URLSearchParams({project,grouped:'1',...filters});
    if (todo) qs.set('todo','1');
    past.params(qs,older);
    try {
      const data=await request('/api/peer?'+qs);
      if (n!==requestNo || state.deferFeed || !activeScope()) return;
      if (older) {
        data.jobs=[...new Map([...(snapshot?.jobs||[]),...data.jobs].map(j=>[j.ref.origin+'/'+j.ref.call_id,j])).values()];
      }
      past.accept(data.history,older);
      snapshot=data;
      state.peerAttention=data.attention;
      cross.textContent='跨设备'+(data.attention?' · '+data.attention:'');
      const sig=JSON.stringify([projectTitle(),new Date().toDateString(),data.node,data.worker,data.jobs,
        data.history.next,data.history.count,data.attention,data.approvals,data.peers.map(({last_seen,...p})=>p)]);
      if (sig!==signature || older) {
        signature=sig;
        render(data);
      }
      checkDetail(data);
    } catch (err) {
      if (n!==requestNo) return;
      if (older) throw err;
      signature='';
      if (!feed.querySelector('.peer-scroll')) feed.replaceChildren(el('p','scene-warn','设备队列暂不可用，正在重试。'));
      else if (!feed.querySelector('.scene-warn')) feed.prepend(el('p','scene-warn','设备队列暂不可用，正在重试。'));
    }
  }
  function checkDetail(data) {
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
  }
  function devicePanel(data) {
    const panel=el('details','peer-devices');
    panel.open=!!feed.querySelector('.peer-devices[open]');
    const summary=el('summary'), image=el('span','peer-device-icon'), info=el('span','peer-device-text');
    image.append(icon('nodes'));
    const enabled=data.peers.filter(p=>p.enabled);
    const live=enabled.filter(p=>p.online);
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
    here.append(head('本机 · ',data.node,data.worker?'接单中':'工单执行器未启动',data.worker));
    if (!data.worker) here.append(el('p','peer-advice','本机可收发消息。要自动接单，请启动工单执行器。'));
    panel.append(here);
    if (!data.peers.length) panel.append(note('尚未配对。在两端初始化节点后，从能连接另一端的电脑添加设备。'));
    for (const p of data.peers) {
      const item=el('div','peer-device-item');
      item.append(head('',p,status(p),p.enabled&&p.online));
      for (const permit of (data.approvals||[]).filter(item=>item.peer===p.id)) {
        const kind={pair:'添加设备',expand:'扩大权限',export:'导出交付'}[permit.kind];
        item.append(note(kind+' · '+(permit.state==='submitted'?'已确认，正在同步':'等待任一端通过系统验证')));
      }
      if (p.enabled) {
        const meta=el('div','peer-device-meta');
        meta.append(el('span',p.pending?'is-pending':'','待同步 '+p.pending+' 条'),
          el('span','',p.last_seen?'上次通信 '+stamp(p.last_seen):'尚未连接'));
        item.append(meta);
        if(p.online) {
          const lane=p.direct;
          const desc=!lane||!lane.online?'状态待核对':!lane.supported?'1.0 或未协商直发':
            lane.notes?('可留言 '+lane.notes+' 人 · 可接新任务 '+lane.ready+' 人'):
            lane.ready?'可接新任务 '+lane.ready+' 人':lane.busy?'执行者忙碌中':'暂无已授权的执行者';
          const direct=el('div','peer-cap-row');
          direct.append(el('span','','直发'),el('span','',desc));
          item.append(direct);
        }
        for (const [label,list] of [['可派单',p.actions],['可接单',p.inbound]]) {
          const caps=el('div','peer-cap-row');
          caps.append(el('span','',label),el('span','',list.map(a=>actions[a]||a).join('、')||'无'));
          item.append(caps);
        }
      }
      let advice='';
      if (!p.enabled) advice='历史工单仍可查看。要恢复协作，请使用新节点重新配对。';
      else if (!p.online) advice=(p.error?p.error+'。':'')+'检查两端网络和 SSH 连接。'+
        (p.actions.length?'Agent 发出的工单会在恢复后自动投递。':'');
      else if (!p.actions.length&&!p.inbound.length) advice='尚未授权协作能力。';
      else if (!p.worker) advice='工单执行器未启动，Agent 工单将排队等待。';
      else if (!p.actions.length && p.inbound.length) advice='这台设备目前仅可向本机派单。';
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
    } else if (j.state==='waiting') {label='旧版待处理';cls='wait';}
    else if (['failed','uncertain'].includes(j.state)) cls='issue';
    else if (['queued','running'].includes(j.state)) cls='work';
    return el('span','peer-state '+cls,label);
  }
  function applyFilters(values) {
    filters=Object.fromEntries(Object.entries(values).filter(([,v])=>v));
    reset();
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
    b.dataset.historyKey=j.ref.origin+'/'+j.ref.call_id;
    const time=el('time','peer-time',listTime(j.created));
    time.dateTime=new Date(j.created*1000).toISOString();
    if(mixed) {
      const scope=el('span','peer-context');
      scope.append(el('span','peer-kind','跨设备'),el('span','peer-project',projectTitle()),time);
      b.append(scope);
    }
    a.append(el('strong','peer-row-title',j.subject),badge(j));
    desc.append(route(j),el('span','peer-action',(j.sender?j.sender+' · ':'')+actions[j.action]));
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
    const stay=pinLatest || !old || (!past.busy && old.scrollHeight-old.clientHeight-old.scrollTop<28);
    const anchor=!stay && past.capture(old);
    pinLatest=false;
    for (const [flag,name] of [[false,'全部工单'],[true,'待跟进 '+data.attention]]) {
      const b=el('button','',name);
      b.setAttribute('aria-pressed',String(todo===flag));
      b.onclick=()=>{todo=flag;reset();sync(project);};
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
    const jobs=data.jobs.slice().reverse();
    const prefix=past.prefix(old,jobs,j=>j.ref.origin+'/'+j.ref.call_id);
    const list=prefix ? old.querySelector('.peer-list') : el('div','peer-list');
    const entries=document.createDocumentFragment();
    for (const job of prefix||jobs) entries.append(jobCard(job));
    list.prepend(entries);
    if (!data.jobs.length) {
      const empty=el('div','peer-empty');
      empty.setAttribute('role','status');
      if (past.more) empty.append(el('h3','',criteria.length?'近 7 天没有符合条件的工单':'近 7 天暂无工单'));
      else if (criteria.length) empty.append(el('h3','','没有符合条件的工单'),
        el('p','',todo?'试试切换到「全部工单」，或清除查找条件。':'换个关键词或清除查找条件。'));
      else empty.append(el('h3','',todo?'已处理完毕':'还没有跨设备工单'),
                        el('p','',todo?'新待办会自动出现在这里。':data.peers.length?'Agent 发出的跨设备工单会显示在这里。':'还没有配对设备。'));
      list.append(empty);
    }
    const header=el('div','peer-head'), clip=prefix ? old : el('div','peer-scroll');
    header.append(top,filter,tags);
    if (prefix) {
      old.querySelector('.history-more')?.remove();
      feed.querySelector('.peer-head').replaceWith(header);
    } else {
      clip.append(list);
      feed.replaceChildren(header,clip);
    }
    past.insert(clip);
    if (anchor) anchor(clip);
    else clip.scrollTop=clip.scrollHeight;
    past.listen(clip);
    if (focused) {
      const same=focused.classList.contains('history-more') ? list.firstElementChild
        : focused.dataset.run ? [...list.children].find(n=>n.dataset.run===focused.dataset.run)
        : focused.tagName==='SUMMARY' ? top.querySelector('summary') : focused.id ? $(focused.id) : null;
      (same||find).focus({preventScroll:true});
    }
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
    const {job:j}=details, remote=getPeer(j.peer), origin=j.direction==='out';
    const update=el('p','scene-warn'), refresh=button('刷新此轮',reload);
    update.setAttribute('role','alert');
    const active=!['done','failed','cancelled','uncertain','revoked'].includes(j.state);
    const view=detailView={root,ref,update,refresh,peer:j.peer,online:remote?.online,updated:j.updated,
      pending:active,dirty:false,busy:false};
    const title=el('div','peer-info'), head=el('div','peer-row');
    head.append(route(j),badge(j));
    if(combined()) title.append(note('跨设备 · '+projectTitle()));
    title.append(head,el('div','peer-title',j.subject),
      note((j.sender?j.sender+' → '+j.agent+' · ':'')+actions[j.action]+' · '+(j.action==='cursor.ask'?'Ask':'输入 '+sizeLabel(j.size))+' · '+stamp(j.created)),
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
      const json=j.files['project-report.json']||j.files['proof.json']||j.files['report.json']||j.files['task-receipt.json']||JSON.stringify(j.manifest,null,2);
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
    if (j.sender && !j.review && j.state==='done')
      root.append(note('查收与验收由 '+j.sender+' 负责。'));
    if (j.export) {
      const labels={pending:'等待系统授权',submitted:'确认同步中',approved:'已允许导出',expired:'授权已过期',
        revoked:'已撤权',invalid:'申请已失效',denied:'已拒绝导出'};
      root.append(note(j.export.exported?'已导出至发单设备的交付目录':labels[j.export.state]||''));
    }
    refresh.hidden=!active && !j.video;
    root.append(update,evidence(j),row(refresh,button('返回列表',closeModal)));
  }
  return {sync, collapse, mixed, reset};
}
