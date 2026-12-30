// Interaction and visual evidence from a real browser. Native identity and model are fake in this fixture.
const {launch,frames,sizes,assert,fs}=require('./browser.cjs');
const {audit}=require('./audit.cjs');
const {measure,output}=require('./measure.cjs');
const out=output();
async function check(data){
  const report={engine:data.engine,dataset:data.dataset,version:data.version,checks:[],audit:[],form:[]};
  const page=await data.page(1440,900), peer=await data.page(900,720);
  let p=page;
  const persist=()=>fs.writeFileSync(out('messages.json'),JSON.stringify(report,null,2));
  const pass=(name)=>{report.checks.push(name);persist();console.log('PASS',name)};
  const command=async op=>{
    const answer=JSON.parse(await data.command(op));
    assert.deepEqual(answer.errors,[]);
    return answer;
  };
  const sel=s=>p.locator(s);
  const btn=(name,base=p)=>base.getByRole('button',{name,exact:true});
  const letter=()=>sel('#letter[open]');
  const field=name=>letter().getByLabel(name,{exact:true});
  const press=async s=>{await btn(s,letter()).click();await frames(p)};
  const detail=()=>sel('#inspector:not([hidden])');
  const action=async s=>{await btn(s,detail()).click();await frames(p)};
  const shown=async (locator,text,timeout=10000)=>locator.getByText(text,{exact:true}).first().waitFor({timeout});
  const leave=async()=>{await p.keyboard.press('Escape');await frames(p)};
  const visit=async (view='tasks',url=data.url)=>{
    await p.goto(url+'/workbench?view='+view+'&project=default');
    await sel('#refreshed').getByText(/上次刷新/).waitFor({state:'attached'});
  };
  const submit=async name=>{
    await press(name);
    await btn('核对并验证',letter()).waitFor();
  };
  const auth=async()=>{
    await press('核对并验证');
    await letter().waitFor({state:'hidden',timeout:15000});
    await sel('#inspector .mail-body').waitFor();
    await frames(p);
  };
  const snap=async(name,group=true)=>{
    const orig=p.viewportSize();
    for(const [width,height] of group?sizes:[[orig.width,orig.height]]){
      await p.setViewportSize({width,height});
      await frames(p);
      if(name!=='reopened')await p.evaluate(()=>{for(const e of document.querySelectorAll('.letter-body,.detail-body'))e.scrollTop=0});
      await frames(p);
      if(name==='message'){
        const result=await measure(p,{frame:'#letter',title:'#letter-title',row:'.mail-modes',main:'.mail-field input',
          action:'.letter-foot .primary',body:'.compose-body>label textarea',first:'.destinations select'},
          out(name+'-'+width),{guides:['frame','first','main','title','action']});
        report.form.push(result);
      }else await p.screenshot({path:out(name+'-'+width+'.png'),scale:'css',animations:'disabled'});
      await audit(p,name,{persist:m=>{report.audit.push(m);persist()}});
    }
    await p.setViewportSize(orig);
    await frames(p);
  };
  const waitForAgent=async()=>letter().locator('[data-mode=note]:enabled').waitFor();
  try{
    const hud=await data.page(260,620);
    try{
      await hud.goto(data.url+'/?desktop=1');
      const panel=hud.locator('.peer-devices');
      await panel.locator('summary').waitFor();
      if(!await panel.evaluate(e=>e.open))await panel.locator('summary').click();
      await shown(panel,'1/2 在线');
      assert.match(await panel.innerText(),/可留言 1 人/);
      assert.match(await panel.innerText(),/工单执行器未启动/);
      await hud.screenshot({path:out('connections-260.png'),scale:'css'});
      await hud.locator('#channels [data-channel=codex]').click();
      const action=btn('给本机 codex 发消息',hud);
      await action.waitFor();
      assert.ok(await action.evaluate(e=>{
        const r=document.createRange();r.selectNodeContents(e);
        return r.getClientRects().length===1&&e.getBoundingClientRect().right<=innerWidth;
      }));
      await hud.screenshot({path:out('contact-260.png'),scale:'css'});
      pass('在线和执行器分开显示，头像入口不折行');
    }finally{await hud.close()}
    await visit();
    await sel('[data-task*="editor-call-0011:"]').first().click();
    await action('发消息');
    await waitForAgent();
    assert.equal(await field('执行者').inputValue(),'codex');
    assert.equal(await field('设备').inputValue(),'local');
    assert.ok(await field('项目').isDisabled());
    const body='请记录复验条件。用中英文混排样例核对每处高亮，保持当前位置。';
    await field('正文').fill(body);
    await p.evaluate(()=>document.getElementById('refresh').click());
    await p.waitForFunction(()=>!document.getElementById('refresh').hasAttribute('aria-busy'));
    assert.equal(await field('正文').inputValue(),body);
    assert.ok(await field('正文').evaluate(x=>document.activeElement===x));
    await snap('message');
    await leave();await action('发消息');await waitForAgent();
    assert.equal(await field('正文').inputValue(),body);
    await submit('发送留言');
    assert.ok((await letter().innerText()).includes(body));
    assert.ok((await letter().innerText()).includes('run_00001101'));
    await snap('approval');

    await command('hold-auth');
    await press('核对并验证');
    await shown(letter(),'等待系统验证');
    assert.equal((await command('report')).states[0].length,0);
    await snap('waiting');
    await press('撤回申请');
    await shown(letter(),'已撤回确认请求。');
    await command('release-auth');
    assert.equal(await field('正文').inputValue(),body);
    assert.equal((await command('report')).states[0].length,0);
    pass('撤回确认');
    await snap('withdrawn',false);
    await p.waitForTimeout(600);
    await command('deny');
    await submit('发送留言');
    await press('核对并验证');
    await shown(letter(),'已拒绝本次操作。草稿已保留。');
    await snap('denied',false);
    assert.equal((await command('report')).states[0].length,0);
    await submit('发送留言');
    await auth();
    await shown(detail(),'待明确读取');
    const result=await command('report');
    assert.equal(result.decisions,3);
    assert.equal(result.states[0].length,1);
    assert.equal(result.calls.length,0);
    pass('核对并验证');
    await snap('note-received');
    await command('read');
    await shown(detail(),'已读取',14000);
    assert.equal((await command('report')).calls.length,0);
    pass('发送留言');
    await leave();

    const openNew=async(agent='codex',dest='local')=>{
      await sel('#compose').click();
      if(await field('设备').inputValue()!==dest)await field('设备').selectOption(dest);
      await field('执行者').selectOption(agent);
      await waitForAgent();
    };
    const fill=async(title,body)=>{
      await field('标题').fill(title);await field('正文').fill(body);
    };
    await p.setViewportSize({width:260,height:620});
    await openNew();
    const tooLong='合'.repeat(3010);
    await field('正文').fill(tooLong);
    assert.equal(await field('正文').inputValue(),tooLong);
    await shown(letter(),'多出 10 个字符，请缩短后再提交。');await frames(p);
    assert.ok(await letter().locator('.field-limit:not([hidden])').evaluate(e=>{
      const b=e.getBoundingClientRect();
      return e.contains(document.elementFromPoint(b.left+b.width/2,b.top+b.height/2));
    }));
    assert.ok(await btn('发送留言',letter()).isDisabled());
    await field('正文').fill('保留这行草稿');
    await leave();await sel('#compose').click();await waitForAgent();await frames(p);
    assert.equal(await field('正文').inputValue(),'保留这行草稿');
    assert.ok(await field('正文').evaluate(e=>{
      const r=e.getBoundingClientRect(), box=e.closest('.letter-body').getBoundingClientRect();
      return e===document.activeElement&&r.top>=box.top&&r.bottom<=box.bottom;
    }));
    await snap('reopened',false);
    pass('窄屏草稿聚焦可见且超长正文不截断');
    await p.setViewportSize({width:1440,height:900});
    await press('提问');
    await fill('核对搜索位置','在 ABC 中查找小写 a，忽略大小写时的起始位置是多少？');
    await command('hold');
    await submit('提问并请求回复');
    await auth();
    await shown(detail(),'执行中');
    await snap('execution');
    assert.equal((await command('report')).calls.length,1);
    await action('发消息');
    await waitForAgent();await press('追加说明');
    await fill('补充搜索条件','同时记录空关键词的边界，留到下一次核对。');
    await submit('排队追加说明');
    assert.ok((await letter().innerText()).includes('不支持实时接收'));
    await auth();
    await shown(detail(),'等待执行者读取');
    assert.equal((await command('report')).calls.length,1);
    pass('排队追加说明');
    await snap('append',false);
    await command('release');
    await leave();
    await sel('#refresh').click();
    await sel('button.mail-row').filter({hasText:'核对搜索位置'}).click();
    await shown(detail(),'已回复');
    assert.match(await detail().innerText(),/索引为 0/);
    assert.equal((await command('report')).calls.length,1);
    pass('提问并请求回复');
    await snap('reply');
    await leave();
    await openNew();
    await press('新任务');await fill('调整查找规则','修改 search.py，使位置查找忽略英文字母大小写。');
    await letter().getByRole('checkbox').check();
    await field('允许增删改的文件').fill('search.py');
    await field('固定测试').fill('test_search.py');
    await field('验收要求').fill('保持原始文本中的索引，已有测试须通过。');
    await submit('提交新任务');
    const task=await letter().innerText();
    assert.match(task,/可增删改\s+search.py/);
    assert.match(task,/固定测试\s+test_search.py/);
    await auth();
    await shown(detail(),'已回复');
    assert.equal((await command('report')).calls.length,2);
    await action('查看完整改动');
    await letter().locator('.owner-source').first().waitFor();
    assert.match(await letter().locator('.owner-source').first().innerText(),/text.lower\(\)/);
    await leave();
    pass('提交新任务');


    const op=async name=>{
      await action(name);
      await btn('核对并验证',letter()).waitFor();
      await auth();
      await p.waitForTimeout(550);
    };
    await op('查收');
    await shown(detail(),'查收');
    assert.equal(await btn('创建工作树',detail()).count(),0);
    pass('查收');
    await action('验收');
    assert.equal(await field('验收结论').locator('option[value=accept]').count(),0);
    await leave();
    await op('独立复验');
    await shown(detail(),'发单端独立复验');
    assert.equal(await detail().locator('.check-line').count(),2);
    pass('独立复验');
    await action('验收');
    await field('验收结论').selectOption('accept');
    await field('验收意见').fill('原始位置与测试结果一致。');
    await submit('核对验收意见');
    await auth();await shown(detail(),'验收意见 · 通过');
    pass('验收通过');
    await p.waitForTimeout(550);
    await op('创建工作树');
    await detail().getByText(/已写入独立工作树/).waitFor();
    assert.equal((await command('report')).calls.length,2);
    pass('创建工作树');
    await snap('project');
    await action('查看本轮任务');
    await shown(detail(),'调整查找规则');
    // The freshly authorized tree must be available without a manual refresh.
    await action('查看差异');
    await detail().locator('.patch').waitFor();
    assert.match(await detail().locator('.patch').innerText(),/text.lower/);
    pass('创建后直接查看本轮差异');
    await leave();


    await command('timeout');
    await openNew();
    await press('提问');await fill('超时示例','验证错误提示');
    await submit('提问并请求回复');
    await auth();await shown(detail(),'执行超时');
    assert.match(await detail().innerText(),/未自动重试/);
    await snap('failure-response');
    await leave();await command('idle');
    await command('busy');
    await openNew();
    await shown(letter(),'执行者忙碌中，可先留言。');
    assert.ok(await btn('提问',letter()).isDisabled());
    assert.ok(await btn('留言',letter()).isEnabled());
    await snap('busy',false);
    await field('执行者').selectOption('cursor-grok');
    await shown(letter(),'此执行者没有独立收件箱，且正在处理任务。');
    assert.ok(await btn('发送留言',letter()).isDisabled());
    await command('idle');
    await btn('重新核对设备和执行者',letter()).click();
    await shown(letter(),'此执行者没有独立收件箱，可选择提问或新任务。');
    assert.ok(await btn('留言',letter()).isDisabled());
    assert.ok(await btn('发送留言',letter()).isDisabled());
    assert.ok(await btn('提问',letter()).isEnabled());
    assert.equal(await btn('提问',letter()).getAttribute('aria-pressed'),'false');
    pass('模型别名无独立收件箱，不自动转为执行');
    await field('设备').selectOption(data.offline);
    await letter().getByText(/设备离线/).waitFor();
    assert.ok(await btn('发送留言',letter()).isDisabled());
    await snap('offline-compose');
    await field('设备').selectOption(data.remote);
    await field('执行者').selectOption('cursor-cli');
    await press('提问');
    await fill('从开发机核对','在 ABC 中查找 a，忽略大小写时位置是多少？');
    await submit('提问并请求回复');
    assert.match(await letter().innerText(),/node_22222222/);
    await auth();await shown(detail(),'已回复');
    await snap('outgoing');
    p=peer;
    await visit('messages',data.other);
    await field('设备').selectOption(data.local);
    await field('执行者').selectOption('codex');
    await press('新任务');
    await fill('从验证机复核','复核 ABC 的查找位置并记录索引。');
    await submit('提交新任务');await auth();await shown(detail(),'已回复');
    const routed=await command('report');
    assert.equal(routed.calls.length,5);
    assert.deepEqual(routed.calls.slice(-2),[{origin:false,agent:'cursor-cli',mode:'question'},{origin:true,agent:'codex',mode:'task'}]);
    assert.ok(routed.states.every(a=>a.some(m=>m[2]==='in'&&m[1]==='已回复')));
    await snap('return',false);
    p=page;await leave();
    await sel('[data-view=messages]').click();await sel('#refresh').click();
    await sel('button.mail-row').filter({hasText:'从验证机复核'}).click();
    await shown(detail(),'已回复');
    assert.match(await detail().innerText(),/来自 验证机/);
    pass('双向直发');
    await snap('inbound');
    await leave();await command('legacy');
    await sel('#compose').click();
    await field('设备').selectOption(data.remote);
    await letter().getByText(/对端为 1.0/).waitFor();
    assert.ok(await btn('发送留言',letter()).isDisabled());
    await snap('routing');
    assert.equal((await command('report')).calls.length,5);
    pass('旧端不支持直发');
    await leave();await command('direct');await command('revoke');
    await sel('#refresh').click();
    await sel('button.mail-row').filter({hasText:'已撤权的消息'}).first().waitFor();
    assert.equal(await sel('button.mail-row').filter({hasText:'从验证机复核'}).count(),0);
    await snap('revoked',false);
    pass('撤权阻断与内容隐藏');
    await launch(require('./pagination.cjs').pagination,'owner_fixture.py');
    pass('旧消息分页与回执更新');

  }catch(e){
    await p.screenshot({path:out('failure.png'),scale:'css'}).catch(()=>{});
    console.error('UI',await p.locator('body').innerText().then(t=>t.slice(-480)).catch(()=>'?'));
    console.error('fixture',JSON.stringify(await command('report')).slice(0,450));
    throw e;
  }finally{
    persist();await peer.close();await page.close();
  }
}
launch(check,'owner_fixture.py').catch(e=>{console.error(e);process.exitCode=1});
