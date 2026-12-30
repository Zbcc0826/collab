// HTML is never parsed from a message, a model response, a path or a server diagnostic.
const modes={
  note:['留言','发送留言','只送到收件箱，等待执行者主动读取。不会启动模型。'],
  question:['提问','提问并请求回复','只读问答。执行一次，仅发送本次文字，不附带历史或文件。'],
  task:['新任务','提交新任务','执行一次。默认只返回文字，可指定文件和固定测试。'],
  append:['追加说明','排队追加说明','等待执行者在安全节点读取。本轮不支持实时接收，原验收目标不变。']
};
const outcomes={accept:'通过',reject:'拒绝',revise:'需修改'};
const operations={pickup:'查收',verify:'独立复验',cancel:'请求中止',apply:'创建工作树',accept:'验收通过',reject:'拒绝交付',revise:'要求修改'};
const tests={passed:'通过',failed:'失败',empty:'未执行',limit:'资源不足',error:'错误',timeout:'超时',unknown:'待核对',running:'验证中'};
const pending=m=>!m.stale&&['queued','sending','running'].includes(m.status);
const attention=m=>m.uncertain||['failed','timeout','unknown','revoked','expired','blocked'].includes(m.status)
      ||m.verification==='failed'||m.material==='unknown';
const id=()=> 'dm_'+Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
const ref=m=>({source:m.source,request:m.request||m.id,project:m.project});
const key=m=>[m.project,m.source,m.request||m.id].join(':');
const values=text=>text.split('\n').map(t=>t.trim()).filter(Boolean);
const identity=t=>({origin:t.origin,call_id:t.call_id,run_id:t.run_id||null});

export function createMailbox(ui){
  const {$,state,el,group,span,box,icon,button,keyed,iconButton,label,copy,api,actor,avatar,stamp,clock,short,status,marked,
    empty,section,fold,facts,patch,toast,replaceAnchored,activeKey,content,inspector,closeInspect,focusInspect,
    topLine,modalRules,crumbs,sidebar,nodeName,spaces,contains,inspectTask,switchView,resetAll}=ui;
  const dialog=$('letter'),drafts=new Map();
  let session=null,cache=null,failure='',inFlight=null,revision=0,detailRevision=0,again=null,flow=null;
  const sessionToken=()=>session??=(api('session',{},{
    method:'POST',headers:{'Content-Type':'application/json'},body:'{}'
  }).then(d=>d.session).catch(e=>{session=null;throw e}));
  async function post(name,data,retry=true){
    const token=await sessionToken();
    try{
      return await api(name,{},{
        method:'POST',headers:{'Content-Type':'application/json','X-Collab-Session':token},
        body:JSON.stringify(data)
      });
    }catch(e){
      if(e.status===401){
        session=null;
        if(retry&&['targets','messages','message','prepare','package'].includes(name)) return post(name,data,false);
      }
      throw e;
    }
  }
  const matches=m=>{
    const f=state.filters,q=state.query;
    if(f.agent&&f.agent!==m.agent||f.device&&![m.device,m.peer].includes(f.device))return false;
    if(f.period&&m.created<Date.now()/1000-86400*Number(f.period))return false;
    if(f.state&&!({open:pending(m),attention:attention(m),received:m.delivered,reply:m.snapshot_id,
                   picked:m.picked,accepted:m.verdict==='accept'})[f.state])return false;
    return !q||[m.subject,m.agent,spaces(m.project),m.id,m.call_id,m.run_id,m.snapshot_id,nodeName(m.device),
      modes[m.mode][0],m.label].some(v=>contains(v,q));
  };
  function signal(m){
    const kind=attention(m)?'bad':pending(m)||(m.status==='received'&&!m.seen)?'wait':m.status==='cancelled'?'muted':'good';
    const sym=kind==='bad'?'error':kind==='wait'?'clock':kind==='muted'?'circle':'check';
    return span('badge '+kind,icon(sym),m.label);
  }

  function render({reset=false}={}){
    if(state.view!=='messages')return;
    const project=$('project').value;
    content.setAttribute('aria-label','最近消息');
    $('footnote').textContent='仅参与者可见 · 已读以执行者回执为准';
    if(!cache||cache.project!==project){
      if(!inFlight&&!failure) refresh();
      $('count').textContent='';
      content.replaceChildren(failure?
        empty('error','无法读取消息',failure,button('重新读取',()=>{failure='';refresh()},'secondary')):
        box('loading','正在读取最近消息…'));
      return;
    }
    const rows=cache.rows.filter(matches);
    const order=state.filters.sort;
    rows.sort((a,b)=>(order==='priority'?Number(attention(b))-Number(attention(a)):0)||
       (b.created-a.created)*(order==='oldest'?-1:1)||b.cursor-a.cursor);
    $('count').textContent=rows.length;
    $('count').title='已载入 '+cache.rows.length+' 条';
    const parts=[];
    if(failure) parts.push(box('mail-error',failure,button('重试',()=>refresh(),'text')));
    if(!rows.length){
      const filtered=cache.rows.length>0;
      parts.push(empty(filtered?'search':'message',filtered?'没有匹配的消息':'还没有直发消息',
        filtered?'请检查筛选条件，或载入更早的记录。':'选择已登记的执行者，发送留言、问题或任务。',
        filtered?button('清除筛选',()=>resetAll(),'secondary'):button('选择执行者',()=>compose(),'secondary','person')));
    }else{
      const head=box('mail-row mail-head',...['消息 / 项目','执行者 / 设备','进展','发送时间',''].map(t=>span('',t)));
      head.setAttribute('aria-hidden','true');
      const list=box('mail-list',head);
      for(const m of rows.slice(0,state.expanded)){
        const b=keyed(button('',()=>inspect(m),'mail-row'),'mail:'+key(m));
        b.dataset.mail=key(m); b.dataset.stable='';
        const hint=m.flow==='in'?'来自 '+nodeName(m.peer):spaces(m.project);
        const name=span('stack',marked(m.subject,'task-title'),
          span('subline',marked(modes[m.mode][0]),span('sep'),marked(hint)));
        const text=m.material==='ready'?'已写入工作树':m.verdict?outcomes[m.verdict]:m.picked?'已查收':
          m.snapshot_id?'待查收':m.seen?(m.status==='received'?'未启动执行':'已读'):m.delivered?'已送达':'尚未确认送达';
        b.append(name,actor(m),span('stack mail-state',signal(m),el('small','',text)),
                 span('timecol',clock(m.created)),icon('right'));
        if(state.selection?.mail&&key(state.selection)===key(m))b.setAttribute('aria-current','true');
        b.setAttribute('aria-label',[m.subject,spaces(m.project),m.agent,nodeName(m.device),modes[m.mode][0],m.label,text].join('，'));
        list.append(b);
      }
      parts.push(list);
    }
    if(rows.length>state.expanded) parts.push(box('more',button('显示更多消息',()=>{state.expanded+=70;render()},'secondary')));
    else if(cache.before) parts.push(box('more',button('载入更早的消息',()=>refresh(true),'secondary')));
    // Keep real focus, selection and pointer capture on unchanged polls.
    // These controls address rows by their immutable project/source/id key.
    if(!reset&&content.children.length===parts.length&&
       parts.every((part,i)=>part.isEqualNode?.(content.children[i])))return;
    replaceAnchored(content,parts,{reset});
  }
  async function refresh(older=false){
    if(state.view!=='messages')return;
    const project=$('project').value;
    if(inFlight?.project===project){
      const current=inFlight;
      if(!older||current.older)return current.promise;
      // A poll can race a click. Queue one expansion, never lose the click
      // or open two pages because the button was pressed twice.
      return current.next??=current.promise.then(()=>{
        if(project===$('project').value&&cache?.project===project&&cache.before&&!failure)return refresh(true);
      });
    }
    const seq=++revision;
    const active=()=>seq===revision&&project===$('project').value&&state.view==='messages';
    const promise=(async()=>{
      try{
        const previous=cache?.project===project?cache:null;
        // Cursors are immutable insertion ids. Re-read the entire visible
        // interval: an old row may now be read, cancelled or access-revoked.
        // New arrivals can span several pages between two refreshes.
        const floor=(older||previous?.expanded)?previous?.rows.at(-1)?.cursor:null;
        let extend=older&&previous?.before!=null;
        let before=null;
        const rows=[];
        for(;;){
          const page=await post('messages',{project,before});
          if(!active())return;
          if(page.before!=null&&(!Number.isSafeInteger(page.before)||page.before<=0||
                (before!=null&&page.before>=before)))throw new Error('消息页位置无效，请刷新。');
          if(!floor||before===floor){
            rows.push(...page.rows);
            before=page.before;
            break;
          }
          rows.push(...page.rows.filter(m=>m.cursor>=floor));
          if(page.before!=null&&page.before>floor){before=page.before;continue}
          before=page.before!=null||page.rows.some(m=>m.cursor<floor)?floor:null;
          if(!before||!extend)break;
          extend=false;
        }
        cache={project,rows,before,expanded:older||!!previous?.expanded};failure='';
        if(older)state.expanded+=50;
        if(state.selection?.mail)await inspect(state.selection,true);
      }catch(e){
        if(active()){
          failure=e.message;
          if([401,403,404].includes(e.status)){
            cache=null;
            if(state.selection?.mail)closeInspect(false);
          }
        }
      }finally{
        if(seq===revision){
          inFlight=null;
          if(state.view==='messages')render();
        }
      }
    })();
    inFlight={project,promise,older};
    return promise;
  }

  function evidence(m){
    const space=box('mail-report');
    for(const [title,rows] of [['执行端测试',m.results],['发单端独立复验',m.checks]]){
      if(!rows?.length)continue;
      space.append(el('h4','',title));
      for(const r of rows){
        const text=tests[r.state]||'待核对';
        space.append(box('check-line',el('code','',r.file),span(text==='通过'?'good':'bad',text+' '+r.passed+'/'+r.total)));
      }
    }
    if(m.verification==='failed')space.append(el('p','bad','测试失败或执行数量不一致，请核对两端报告。'));
    if(m.verification==='unknown')space.append(el('p','wait','未完成本机复验，请检查隔离环境后重试。'));
    return space;
  }
  function details(m){
    const heading=el('h2','',m.subject);
    heading.id='detail-heading';
    const body=box('detail-body mail-body',heading,
      box('subline',marked(spaces(m.project)),span('sep'),marked(modes[m.mode][0]),span('sep'),span('','仅参与者可见')),
      actor(m),box('mail-phase',signal(m),clock(m.updated)));
    body.querySelector('.mail-phase').setAttribute('role','status');
    if(m.flow==='in')body.append(el('small','','来自 '+nodeName(m.peer)+' 的所有者'));
    if(m.material==='ready')body.append(box('reason good','已写入独立工作树，未合入。可从本轮任务查看差异。'));
    if(m.reason)body.append(box('reason '+(attention(m)?'bad':'wait'),m.reason));
    body.append(section(m.flow==='in'?'收到的消息':'发送内容',el('p','mail-text',m.body)));
    const executes=['question','task'].includes(m.mode);
    if(m.answer) body.append(section('执行者回信',el('p','mail-text',m.answer)));
    if(m.files?.length){
      const manifest=m.files.map(([scope,path,sha])=>box('scope-file',el('small','',scope),el('code','',path),el('small','mono',sha)));
      const input=box('manifest',el('p','',m.criteria),...manifest);
      body.append(section('任务文件',fold('核对清单 · '+m.files.length,input)));
    }
    if(m.diff){
      const changed=fold('查看差异',patch(m.diff),false);
      body.append(section('交付与测试',evidence(m),changed,
        button('查看完整改动',()=>showFiles(m),'text','file')));
    }
    if(m.feedback)body.append(section('验收意见 · '+outcomes[m.verdict],el('p','',m.feedback)));
    if(m.material_error)body.append(box('reason wait',m.material_error));
    const timeline=box('receipt-log');
    for(const [name,ts] of [['已送达',m.delivered],['明确读取',m.seen],['接受执行',m.started],['回复',m.snapshot_id&&m.ended],
                           ['查收',m.picked],['复验',m.verified],['验收',m.decided]]){
      if(ts)timeline.append(box('between',span('',name),el('time','',stamp(ts,'full'))));
    }
    if(!m.seen)timeline.append(el('small','','尚未收到读取回执。'));
    body.append(section('回执',timeline));
    const openTask=r=>{switchView('tasks',true);resetAll(m.project);inspectTask({...r,project:m.project})};
    const links=[];
    if(executes)links.push(button('查看本轮任务',()=>openTask(m),'text','link'));
    if(m.link)links.push(button('关联任务 · '+short(m.link.run_id||m.link.call_id),()=>openTask(m.link),'text','link'));
    if(links.length)body.append(section('关联记录',...links));

    body.append(fold('消息标识与策略',facts([
      ['消息',copy(m.id),'mono'],['设备',nodeName(m.device)],['模型',executes?m.model:'未启动'],
      ['运行',executes?copy(m.run_id):null,'mono'],['快照',m.snapshot_id?copy(m.snapshot_id):null,'mono'],
      ['修订',copy(m.revision),'mono'],['策略',copy(m.policy),'mono']
    ])));
    const log=box('receipt-log',...m.events.map(e=>box('between',span('',e.event),el('time','',stamp(e.stamp,'full')))));
    body.append(fold('事件记录',log));
    const actions=box('detail-actions');
    const action=(op,theme='primary')=>keyed(button(operations[op],()=>operate(m,op),theme),'op:'+op);
    if(m.flow!=='in'){
      if(m.can_cancel)actions.append(action('cancel','secondary'));
      if(m.snapshot_id&&!m.picked)actions.append(action('pickup'));
      else if(m.picked&&!m.verdict){
        if(m.diff&&!m.confirmed&&m.verification!=='running')actions.append(action('verify','secondary'));
        if(m.verification!=='running')actions.append(button('验收',()=>review(m),'primary','check'));
      }else if(m.verdict==='accept'&&m.diff&&m.flow==='local'&&m.confirmed&&!m.material){
        actions.append(action('apply'));
      }
    }
    if(!actions.childElementCount||m.can_cancel){
      const link=executes?m:null;
      actions.append(keyed(button('发消息',()=>compose(link,{project:m.project,device:m.device,agent:m.agent}),
         'primary','write'),'op:send'));
    }
    return [topLine('消息详情',m.id),body,actions];
  }
  async function inspect(selection,update=false){
    const m=ref(selection),s={...m,mail:true};
    if(update&&(!state.selection?.mail||key(state.selection)!==key(s)))return;
    const n=++detailRevision;
    if(!update){
      state.request++;state.back=null;
      state.returnKey=activeKey('mail:'+key(s),content)?.dataset.key||document.activeElement?.dataset.key;
      state.selection=s;state.detail=null;
      inspector.hidden=false;inspector.classList.remove('diff');
      inspector.setAttribute('aria-busy','true');
      const title=el('h2','','正在读取…');title.id='detail-heading';
      inspector.replaceChildren(topLine('消息详情'),box('detail-body',title));
      modalRules();render();focusInspect();
    }
    const active=()=>n===detailRevision&&state.selection?.mail&&key(state.selection)===key(m);
    try{
      const {message}=await post('message',m);
      if(!active())return;
      if(update&&JSON.stringify(state.detail)===JSON.stringify(message))return;
      const old=inspector.querySelector('.detail-body'),scroll=old?.scrollTop||0;
      const opened=Array.from(inspector.querySelectorAll('details[open]'),d=>d.dataset.section);
      const previous=inspector.contains(document.activeElement)?document.activeElement.dataset.key:null;
      state.detail=message;
      inspector.replaceChildren(...details(message));
      for(const d of inspector.querySelectorAll('details'))if(opened.includes(d.dataset.section))d.open=true;
      inspector.querySelector('.detail-body').scrollTop=scroll;
      if(previous)(activeKey(previous,inspector)||inspector.querySelector('.close')).focus({preventScroll:true});
      crumbs();sidebar();
      clearTimeout(again);
      if(pending(message)&&!document.hidden)again=setTimeout(()=>{if(active())refresh()},1600);
    }catch(e){
      if(!active())return;
      state.detail=null;
      const no=empty('error','无法查看这条消息',e.message,button('重试',()=>inspect(s),'secondary'));
      no.querySelector('h2').id='detail-heading';
      inspector.replaceChildren(topLine('消息详情'),no);if(!update)focusInspect();
    }finally{if(active())inspector.setAttribute('aria-busy','false')}
  }
  function go(r){
    switchView('messages',true);
    resetAll(r.project);
    $('sort').value='latest';
    ui.refresh(true);
    inspect(r);
  }

  // A draft lives only in this window. Refreshes may replace the list, never this subtree.
  function begin(){
    if(dialog.open){dialog.querySelector('h2')?.focus();return false}
    flow={locked:false,closing:false};
    return true;
  }
  function close(){
    if(!flow||flow.locked||flow.closing)return;
    flow.closing=true;
    dialog.close();
    dialog.replaceChildren();
    flow=null;
  }
  dialog.addEventListener('cancel',e=>{e.preventDefault();close()});
  dialog.addEventListener('keydown',e=>{
    if(e.key!=='Tab'||e.isComposing)return;
    const all=Array.from(dialog.querySelectorAll('button:enabled,input:enabled,textarea:enabled,select:enabled,summary,[tabindex="0"]'))
      .filter(n=>n.getClientRects().length);
    if(!all.length)return;
    const i=all.indexOf(document.activeElement);
    e.preventDefault();all[i<0?(e.shiftKey?all.length-1:0):(i+(e.shiftKey?-1:1)+all.length)%all.length].focus();
  });
  function frame(title,body,controls,focus=null){
    const heading=el('h2','',title);
    heading.id='letter-title';heading.tabIndex=-1;
    const top=box('letter-top',heading);
    if(!flow.locked)top.append(iconButton('close','关闭窗口',close));
    body.classList.add('letter-body');
    const issue=box('letter-error');issue.setAttribute('role','alert');issue.hidden=true;
    dialog.replaceChildren(top,body,issue,box('letter-foot',...controls));
    if(!dialog.open)dialog.showModal();
    (focus||heading).focus({preventScroll:true});
    if(focus)revealFocus(focus);
  }
  function revealFocus(node){
    // Only move the editor, never the underlying task list or the page.
    requestAnimationFrame(()=>{
      if(!(node.isConnected&&document.activeElement===node))return;
      const area=node.closest('.letter-body');
      if(!area)return;
      const box=node.getBoundingClientRect(),clip=area.getBoundingClientRect();
      const hint=node.closest('.mail-field')?.querySelector('.field-limit:not([hidden])');
      const field=hint ? {top:box.top,bottom:hint.getBoundingClientRect().bottom} : box;
      if(field.bottom>clip.bottom-8)area.scrollTop+=field.bottom-clip.bottom+8;
      else if(field.top<clip.top+8)area.scrollTop-=clip.top+8-field.top;
    });
  }
  function fail(text){
    const area=dialog.querySelector('.letter-error');
    if(area){area.hidden=!text;area.textContent=text}
  }
  function field(name,node){
    const line=group('label','mail-field',span('',name),node);
    node.setAttribute('aria-label',name);
    if(node.dataset.limit){
      const hint=el('small','field-limit');
      hint.setAttribute('role','status');
      hint.id='limit-'+Array.from(name,c=>c.codePointAt(0)).join('-');
      node.setAttribute('aria-describedby',hint.id);
      line.append(hint);
      const check=()=>{
        const extra=Array.from(node.value).length-Number(node.dataset.limit);
        node.setAttribute('aria-invalid',String(extra>0));
        hint.textContent=extra>0?'多出 '+extra+' 个字符，请缩短后再提交。':'';
        hint.hidden=extra<=0;
        if(extra>0)revealFocus(node);
      };
      node.addEventListener('input',check);
      check();
    }
    return line;
  }
  function choice(node,list,value){
    node.replaceChildren(...list.map(([v,label])=>new Option(label,v)));
    node.value=value;
    if(node.selectedIndex===-1)node.selectedIndex=0;
    node.title=node.selectedOptions[0]?.textContent||'';
  }
  function textArea(value,placeholder,limit,rows=4){
    const el=document.createElement('textarea');
    Object.assign(el,{value,placeholder,rows,spellcheck:false,autocomplete:'off'});
    el.dataset.limit=limit;
    return el;
  }
  async function showFiles(m){
    if(!begin())return;
    const now=flow;
    const body=box('',el('p','muted','正在核对本轮交付…'));
    frame('完整改动',body,[button('关闭',close,'secondary')]);
    try{
      const result=await post('package',{...ref(m),snapshot_id:m.snapshot_id,run_id:m.run_id});
      if(now!==flow)return;
      const decode=name=>new TextDecoder('utf-8',{fatal:true}).decode(
        Uint8Array.from(atob(result.files[name]),c=>c.charCodeAt(0)));
      const data=JSON.parse(decode('project-changes.json'));
      body.replaceChildren(el('p','muted','隔离副本 · '+short(m.run_id)+' · '+short(m.snapshot_id)));
      for(const [name,text] of Object.entries(data.changes)){
        body.append(box('file-name',el('code','',name),text===null?el('small','bad','删除'):copy(text,'复制内容')));
        if(text!==null)body.append(el('pre','owner-source',text));
      }
      body.append(fold('查看测试报告',el('pre','owner-source',JSON.stringify(JSON.parse(decode('project-report.json')),null,2))));
    }catch(e){if(now===flow)fail(e.status?e.message:'交付无法核对，请退出后刷新重试。')}
  }

  async function prepare(draft,back,save){
    const current=flow;
    if(!current||current.locked)return;
    current.locked=true;
    const issue=msg=>{
      if(flow!==current)return;
      current.locked=false;
      if(back){back();fail(msg)}
      else{close();toast(msg)}
    };
    function done(item){
      if(flow!==current)return;
      clearTimeout(current.timer);
      if(item.state!=='recorded'){issue(item.reason||'操作没有完成，请重新核对。');return}
      current.locked=false;
      save?.();
      close();
      if(draft.op==='send'){
        go(item.ref);
        // The selected row and live receipt give persistent feedback, including at 260 px.
      }else{
        inspect(item.ref);
        refresh();
        ui.refresh(true);
      }
    }
    const controls=Array.from(dialog.querySelectorAll('button:enabled,select:enabled,input:enabled,textarea:enabled'));
    controls.forEach(n=>n.disabled=true);
    let prompt;
    try{
      fail('');
      prompt=await post('prepare',draft);
    }catch(e){issue(e.message);return}
    finally{controls.forEach(n=>n.disabled=false)}
    if(flow!==current)return;
    if(prompt.state==='recorded')return done(prompt);
    const ticket=prompt.ticket;
    async function update(op='progress'){
      if(flow!==current||current.closing)return;
      clearTimeout(current.timer);
      const n=current.request=(current.request||0)+1;
      const valid=()=>flow===current&&n===current.request;
      const stop=button('撤回申请',()=>update('withdraw'),'secondary');
      const report=box('auth-wait',icon('clock'),el('h3','','等待系统验证'),
        el('p','muted','请在系统窗口核对内容并验证身份。完成前不会提交。'));
      const preview=el('pre','review-body',prompt.text);
      current.locked=true;
      if(op==='confirm'||!dialog.querySelector('.auth-wait')){
        frame('核对并验证',box('',report,preview),[stop]);
      }
      try{
        const status=await post(op,op==='confirm'?{ticket,digest:prompt.digest}:{ticket});
        if(!valid())return;
        if(!['waiting','recording','review'].includes(status.state))return done(status);
        if(status.state==='review'){
          if(prompt.digest){confirmPage();return}
          return issue('尚未启动系统核对，请重新预览。');
        }
        if(status.state==='recording'){
          const line=dialog.querySelector('.auth-wait');
          line.querySelector('h3').textContent='正在记录本次操作';
          line.querySelector('p').textContent='系统验证已完成，正在核对目标与结果。请不要重复提交。';
          dialog.querySelector('.letter-foot button').disabled=true;
        }
        current.timer=setTimeout(()=>update(),700);
      }catch(e){
        if(!valid())return;
        if(op==='confirm'&&e.status===400){confirmPage();fail(e.message);return}
        if([401,403,404].includes(e.status))return issue('确认已失效。请刷新消息，如有需要再重新核对。');
        fail('无法确认操作是否结束。请检查连接，再查询原申请。');
        dialog.querySelector('.letter-foot').replaceChildren(button('查询进度',()=>update(),'secondary'),
          button('返回草稿',()=>issue('请先核对原申请状态，勿重复提交。'),'text'));
      }
    }
    function confirmPage(){
      current.locked=false;
      const edit=button(back?'返回修改':'返回',async()=>{
        if(current.locked)return;
        current.locked=true;
        try{await post('withdraw',{ticket})}catch{}
        if(flow===current){current.locked=false;if(back)back();else close()}
      },'secondary');
      const submit=button('核对并验证',()=>update('confirm'),'primary','check');
      const lines=el('pre','review-body',prompt.text);
      lines.tabIndex=0;
      const help=el('p','review-hint','请核对本次操作的全部内容。下一步由系统验证身份。');
      frame(prompt.title,box('',help,lines),[edit,submit]);
    }
    if(prompt.state==='review')confirmPage();
    else await update();
  }

  function operate(m,op,feedback='',back=null){
    if(!back){
      if(!begin())return;
      frame(operations[op],box('',el('p','muted','正在核对消息和本轮交付…')),[]);
    }
    return prepare({...ref(m),id:id(),op,feedback,run_id:m.run_id,snapshot_id:m.snapshot_id},back);
  }
  function review(m){
    if(!begin())return;
    const select=el('select'),comment=textArea('','说明验收依据或所需修改',1000,5);
    const ok=m.passed&&m.confirmed;
    const list=[['','请选择验收结论'],['revise','要求修改'],['reject','拒绝交付']];
    if(ok)list.splice(1,0,['accept','验收通过']);
    choice(select,list,'');
    const note=ok?'查收和验收分别记录，不会自动合入。':'测试未通过或缺少独立复验，本轮不能通过验收。';
    const body=box('review-form',el('h3','',m.subject),el('p','muted',short(m.run_id)+' · '+short(m.snapshot_id)),
      el('p',ok?'muted':'wait',note),field('验收结论',select),field('验收意见',comment));
    const next=button('核对验收意见',()=>{
      if(!select.value||!comment.value.trim())return fail('请选择结论并填写验收意见。');
      operate(m,select.value,comment.value,back);
    },'primary');
    comment.oninput=()=>{next.disabled=comment.getAttribute('aria-invalid')==='true'};
    const back=()=>frame('验收交付',body,[button('取消',close,'secondary'),next],select);
    back();
  }

  function compose(t=null,params={}){
    if(!state.data||!begin())return;
    const current=flow;
    const project=t?.project||params.project||$('project').value||state.projectMap.keys().next().value||'';
    const agent=t?.agent||params.agent||$('agent').value||'';
    const device=t?.device||params.device||(params.agent?'local':$('device').value)||'local';
    const slot=t?JSON.stringify([project,identity(t)]):params.agent?JSON.stringify([project,device,agent]):'untitled';
    const cached=drafts.get(slot);
    const d=cached||{id:id(),project,agent,device,mode:'note',body:'',subject:Array.from(t?.subject||'').slice(0,100).join(''),
                    bundle:false,readonly:'',writable:'',tests:'',criteria:''};
    const active=()=>flow===current;
    let devices=[],loading=false,request=0,problem='';
    const space=el('select'),machine=el('select'),executor=el('select');
    const subject=el('input');
    subject.dataset.limit=100;
    Object.assign(subject,{type:'text',value:d.subject,placeholder:'留空时用正文首行',autocomplete:'off'});
    const text=textArea(d.body,'写下准备发送的内容',3000,5);
    const counter=el('small','num'),input=field('正文',text);
    input.firstChild.append(counter);
    const context=box('mail-context');
    if(t){
      context.append(icon('link'),span('',t.subject),el('code','',short(t.run_id||t.call_id)));
      context.title=[t.call_id,t.run_id].filter(Boolean).join(' / ');
    }else context.hidden=true;
    const fields=box('destinations',field('项目',space),field('设备',machine),field('执行者',executor));
    const trouble=box('capability');
    trouble.setAttribute('role','status');
    const cost=el('span','mailer-cost');
    const description=el('p','mode-help');
    description.id='mode-help';
    const tabs=box('mail-modes');
    tabs.setAttribute('role','group');
    tabs.setAttribute('aria-label','消息方式');
    const buttons={};
    for(const [mode,labels]of Object.entries(modes)){
      const b=buttons[mode]=button(labels[0],()=>{set('mode',mode);paint()},'');
      b.setAttribute('aria-describedby','mode-help');b.dataset.mode=mode;tabs.append(b);
    }

    const toggle=el('input');toggle.type='checkbox';toggle.checked=d.bundle;
    const include=group('label','include',toggle,span('','附带项目文件并运行隔离测试'));
    const files=box('file-form',el('p','muted','从项目 HEAD 读取已提交内容。每行一个相对路径，测试文件始终只读。'));
    const line=(k,node)=>{
      node.oninput=()=>{set(k,node.value);count()};
      return node;
    };
    for(const [k,name,placeholder] of [
      ['readonly','只读文件（可选）','src/constants.py'],['writable','允许增删改的文件','src/parser.py'],
      ['tests','固定测试','tests/test_parser.py 或 tests/parser.test.js'],['criteria','验收要求','说明预期结果与测试条件']
    ]){
      const node=line(k,textArea(d[k],placeholder,2000,2));
      if(k!=='criteria')node.classList.add('mono');
      files.append(field(name,node));
    }
    const body=box(t?'compose-body pinned':'compose-body',fields,context,trouble,tabs,description,field('标题',subject),input,include,files);
    const next=button('发送留言',submit,'primary');
    const cancel=button('取消',close,'secondary');
    const readout=el('small','mail-cost');
    readout.append(cost);
    function back(){
      frame(t?'给执行者发消息':cached?'继续编辑消息':'发消息',body,[readout,cancel,next],text);
      paint();
    }
    function set(k,value){
      if(d[k]===value)return;
      d[k]=value;
      d.id=id();
      drafts.set(slot,d);
      fail('');
    }
    const chosen=()=>devices.find(o=>o.device===d.device);
    const actor=()=>chosen()?.targets.find(o=>o.agent===d.agent);
    const runnable=mode=>['task','question'].includes(mode);
    function why(mode){
      if(loading)return '正在读取设备…';
      if(problem)return problem;
      const dest=chosen();
      if(!dest)return '请选择已配对设备。';
      if(!dest.online||!dest.supported||!dest.targets.length)return dest.reason||'设备离线，暂时不能直发。';
      const target=actor();
      if(!target)return d.agent?'该执行者未登记或未获授权。':'请选择执行者。';
      if(!target.modes.includes(mode)){
        if(!runnable(mode)&&!target.modes.includes('note')&&target.modes.includes('question')&&target.modes.includes('task')){
          return target.busy?'此执行者没有独立收件箱，且正在处理任务。':'此执行者没有独立收件箱，可选择提问或新任务。';
        }
        return '当前执行者不支持这种消息方式。';
      }
      if(mode==='append'&&(!t||!t.run_id||!(t.execution==='运行中'||t.status==='running')))
        return '请从正在执行的任务详情追加说明。';
      if(runnable(mode)&&target.busy)return target.modes.includes('note')?'执行者忙碌中，可先留言。':'执行者忙碌中，请稍后再试。';
      return '';
    }
    function count(){
      counter.textContent=Array.from(d.body).length+' / 3000';
      next.disabled=!!why(d.mode)||!d.body.trim()||current.locked||
        !!body.querySelector('[aria-invalid=true]:not(.file-form *)')||
        (!files.hidden&&!!files.querySelector('[aria-invalid=true]'));
    }
    function paint(){
      if(!active())return;
      const mode=d.mode,dest=chosen(),target=actor(),allowed=!why(mode);
      for(const [k,btn]of Object.entries(buttons)){
        const reason=why(k);
        btn.disabled=!!reason;
        btn.setAttribute('aria-pressed',String(k===mode));
        btn.title=reason||modes[k][2];
      }
      next.replaceChildren(modes[mode][1]);
      description.textContent=modes[mode][2];
      include.hidden=mode!=='task';
      files.hidden=include.hidden||!d.bundle;
      if(!files.hidden)description.textContent+=d.device==='local'?'写入独立工作树需另行确认。':'远端仅交付隔离副本。';
      cost.textContent=runnable(mode)?'CLI · 可能消耗订阅额度':'不消耗模型额度';
      const issue=why(mode);
      const busy=target?.busy;
      const title=target?target.model:'';
      const blurb=!allowed?issue:busy?'执行者忙碌中，可先留言。':title;
      trouble.replaceChildren();
      if(allowed){
        trouble.append(avatar(d.agent),span('selected-actor',d.agent),span('sep'));
      }
      trouble.append(span('recipient-state '+(issue&&d.agent&&!loading||busy?'wait':'muted'),blurb));
      const reload=iconButton('refresh','重新核对设备和执行者',catalog);
      reload.disabled=loading;
      trouble.append(reload);
      count();
    }

    function actors(){
      const options=(chosen()?.targets||[]).map(t=>[t.agent,t.agent+(t.busy?' · 忙碌':
        !t.modes.includes('note')?' · 仅执行':t.modes.includes('task')?'':' · 仅留言')]);
      options.unshift(['','选择执行者']);
      if(d.agent&&!options.some(([v])=>v===d.agent))options.push([d.agent,d.agent+(loading?'':' · 不可用')]);
      choice(executor,options,d.agent);
      executor.disabled=!!t||loading||!chosen()?.targets.length;
      paint();
    }
    async function catalog(){
      const index=++request;
      loading=true;problem='';
      machine.disabled=executor.disabled=true;
      paint();
      try{
        const response=await post('targets',{project:d.project});
        if(!active()||index!==request)return;
        devices=response.devices;
        const options=devices.map(dev=>[dev.device,dev.device==='local'?'本机':
          dev.label+' · '+dev.device.slice(-8)+' · '+(!dev.online?'离线':!dev.supported?'未协商':'在线')]);
        if(!chosen())options.push([d.device,'未配对 · '+d.device.slice(-8)]);
        choice(machine,options,d.device);
      }catch(e){
        if(index===request){problem=e.message;devices=[]}
      }finally{
        if(active()&&index===request){
          loading=false;
          machine.disabled=!!t||!devices.length;
          actors();
          if(cached)revealFocus(text);
        }
      }
    }
    function submit(){
      if(why(d.mode)||!d.body.trim())return;
      const bundle=d.mode==='task'&&d.bundle;
      if(bundle&&(!d.writable.trim()||!d.tests.trim()||!d.criteria.trim())){
        fail('请列出允许改动的相对路径、测试文件和验收要求。');return;
      }
      const firstLine=Array.from(d.body.trim().split('\n')[0].replace(/\s+/g,' ')).slice(0,80).join('');
      const draft={id:d.id,op:'send',mode:d.mode,project:d.project,agent:d.agent,device:d.device,
          subject:d.subject.trim()||firstLine,body:d.body,link:t?identity(t):null,
          files:bundle?{files:values(d.readonly),writable:values(d.writable),tests:values(d.tests),criteria:d.criteria}:null};
      prepare(draft,back,()=>drafts.delete(slot));
    }
    line('subject',subject);line('body',text);
    const projects=state.data.projects.map(p=>[p.id,p.name]);
    if(!state.projectMap.has(d.project))projects.push([d.project,'未登记的项目']);
    choice(space,projects,d.project);space.disabled=!!t;
    choice(machine,[[d.device,nodeName(d.device)]],d.device);
    choice(executor,[[d.agent,d.agent||'选择执行者']],d.agent);
    space.onchange=()=>{set('project',space.value);set('agent','');set('device','local');set('mode','note');catalog()};
    machine.onchange=()=>{set('device',machine.value);set('agent','');set('mode','note');machine.title=machine.selectedOptions[0].text;actors()};
    executor.onchange=()=>{set('agent',executor.value);set('mode','note');executor.title=executor.selectedOptions[0].text;paint()};
    toggle.onchange=()=>{set('bundle',toggle.checked);paint();if(d.bundle)files.scrollIntoView({block:'nearest'})};
    back();catalog();
    if(!d.agent&&!t)space.focus({preventScroll:true});
  }
  return {render,compose,refresh,inspect,go};
}
