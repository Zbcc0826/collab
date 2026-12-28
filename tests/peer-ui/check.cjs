const {spawn}=require('child_process');
const pw=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const repo=path.resolve(__dirname,'../..');
const qa=process.env.COLLAB_UI_SCREENSHOTS;
if (qa) fs.mkdirSync(qa,{recursive:true});
const engine=process.argv[2]||'webkit';
const getBy=(p,label)=>p.getByRole('button',{name:label,exact:true}).first();
const snap=(p,name)=>qa && p.screenshot({path:path.join(qa,engine+'-'+name+'.png'),animations:'disabled'});
const click=async(p,sel)=>p.locator(sel).first().click({timeout:9000});
const wait=async(p,text)=>p.getByText(text,{exact:true}).first().waitFor({state:'visible',timeout:13000});
const testSize=async(p)=>{
  const bad=await p.evaluate(()=>[...document.querySelectorAll('#peer-bar,#peer-feed,.peer-item,.peer-sheet,.mcontent,.peer-sub, #peer-file, .peer-check')].filter(n=>n.clientWidth&&n.scrollWidth>n.clientWidth+1).map(n=>[n.className,n.id,n.clientWidth,n.scrollWidth]));
  assert.deepEqual(bad,[]);
};
const setup=async p=>{
  p.setDefaultTimeout(9000);
  p.on('response', async r=>{if(r.status()===400 && r.url().endsWith('/api/peer'))console.log('peer reason',await r.text().catch(()=>''))});
  p.on('pageerror',e=>{console.log('PAGEERR',e.message);errors.push(e.message);});
  p.on('console',m=>{if(m.type()==='error'&& !/404|favicon/.test(m.text()))console.log('BROWSER', m.text().slice(0,140))});
};
const errors=[];
async function modalWait(p,text) {
  await p.locator('#mcontent').getByText(text,{exact:true}).first().waitFor({state:'visible',timeout:15500});
}

let rpc;
async function send(side,device,subject,remote) {
  const to={'file.inspect':'file-check','cursor.ask':'cursor-cli','cursor.task':'cursor-cli','cursor-grok.project':'cursor-grok',
            'video.render':'video-cpu','video.verify':'video-cpu'}[remote.action];
  const job=await rpc(side,'post_call',{project:'default',device,subject,to,remote});
  const started=await rpc(side,'run',{id:job.id,wait_sec:device===offline?0:30});
  if(device!==offline) assert.equal(started.state,'done',started.reason);
  return started;
}
let offline;
async function review(side,job,verdict='accept') {
  const key={id:job.id,run_id:job.run_id,snapshot_id:job.snapshot_id};
  const page=await rpc(side,'pickup',key);
  assert.ok(page.output);
  await rpc(side,'pickup',{...key,ack:true});
  return rpc(side,'post_review',{to:job.to,target_id:job.id,run_id:key.run_id,
    snapshot_id:key.snapshot_id,subject:'交付核验',comment:'模拟复核',verdict});
}
async function detail(p,title,status) {
  const job=p.locator('.peer-item').filter({hasText:title}).filter({hasText:status}).last();
  await job.click({timeout:20000});await modalWait(p,status);
  assert.equal(await p.locator('.peer-sheet [data-op],.peer-sheet [data-verdict],#peer-post').count(),0);
}
async function work(a,b,s) {
  const title='核算样例库存';
  const task={prompt:'核对数值',criteria:'合计 21',filename:'summary.json',files:{'summary.json':'{}'}};
  const initial=await send('a',s.remote,title,{action:'cursor.task',...task});
  await detail(a,title,'待查收');
  await a.locator('.peer-sheet').getByText('核对文件差异',{exact:true}).waitFor();
  await testSize(a);await snap(a,'diff');
  await review('a',initial,'revise');
  await modalWait(a,'需修改');await click(a,'#mclose');
  const next=await rpc('a','run',{id:initial.id,force:true,expected_run_id:initial.run_id,
    revision:{...task,prompt:'修改意见：请补上总计'},wait_sec:20});
  assert.equal(next.state,'done');
  await review('a',next);
  await detail(a,title,'已通过');
  const text=await a.locator('.peer-sheet').innerText();
  assert.ok(text.includes('total')&&text.includes('21'));
  await testSize(a);await snap(a,'work');await click(a,'#mclose');
  assert.equal(await a.locator('.peer-item').filter({hasText:title}).count(),1);
  console.log(engine,'PASS automatic task + immutable revision + verified diff');
}
async function projects(p,s) {
  for(const passed of [true,false]) {
    const title=passed?'多文件核算':'核算未通过';
    const job=await send('a',s.remote,title,{action:'cursor-grok.project',prompt:passed?'求和':'少算一项',
      criteria:'合计 21',files:{'a.txt':'0','old.txt':'<img alt="test">'},
      writable:['a.txt','old.txt','sum.txt'],tests:{'test_sum.py':'import unittest','sum.test.js':'// demo'}});
    await detail(p,title,'待查收');
    await modalWait(p,passed?'测试通过 · 2 项':'测试未全部通过');
    const sheet=p.locator('.peer-sheet');
    assert.equal(await sheet.locator('img[alt=test]').count(),0);
    for (const text of ['新增  sum.txt','修改  a.txt','删除  old.txt','只读测试 2 个','Cursor Grok']) {
      assert.ok((await sheet.textContent()).includes(text),text);
    }
    assert.ok(!(await sheet.textContent()).includes('undefined'));
    if (passed) await sheet.getByText('查看测试记录 · 2 个文件',{exact:true}).click();
    await sheet.getByText('核对完整差异',{exact:true}).click();
    assert.ok((await sheet.innerText()).includes('diff --git'));
    for (const width of [320,430]) {
      await p.setViewportSize({width,height:640});
      await testSize(p);
      await sheet.locator('strong').filter({hasText:'测试'}).first().scrollIntoViewIfNeeded();
      await snap(p,'project-'+passed+'-'+width);
    }
    if (passed) {
      const download=p.waitForEvent('download');
      await click(p,'.peer-download');
      const file=await download;
      assert.ok(fs.statSync(await file.path()).size>500);
    }
    await review('a',job,passed?'accept':'reject');
    await click(p,'#mclose');
  }
  console.log(engine,'PASS project changes, immutable tests, pass and fail, download at narrow widths');
}
async function video(a,b,s) {
  const title='平移镜头 · 5 秒';
  await a.setViewportSize({width:430,height:660});
  const movie=await send('a',s.remote,title,{action:'video.render',shot:'camera'});
  const {origin,...ref}=movie.ref;
  const replay=await send('b',s.local,'复验 · '+title,{action:'video.verify',source:{...ref,...movie.delivery}});
  await detail(b,'复验 · '+title,'待查收');
  await b.locator('.scene-ok').filter({hasText:'120 帧独立复验通过'}).waitFor();
  await b.locator('.sample-tabs button').nth(3).click();
  await b.locator('.frame-pair').scrollIntoViewIfNeeded();
  await snap(b,'replayed');await testSize(b);
  await review('b',replay);await click(b,'#mclose');
  await detail(a,title,'待查收');
  const playable=await a.locator('.peer-sheet video').evaluate(async v=>{
    v.muted=true;
    try {await v.play();return true;} catch(_) {return false;}
  });
  if(playable) {
    await a.waitForFunction(()=>document.querySelector('.peer-sheet video')?.ended,null,{timeout:12000});
    await snap(a,'played');
  }
  await review('a',movie);
  await click(a,'#mclose');
  console.log(engine,'PASS video render + replay + agent verification. Playback',playable);
}

async function main() {
  const env={PATH:process.env.PATH, PYTHONPATH:path.join(repo,'src'), LANG:process.env.LANG||'en_US.UTF-8'};
  if (process.env.COLLAB_TEST_VIDEO==='1') {
    for (const k of ['COLLAB_MEDIA_BIN','TMPDIR','TMP','TEMP','XDG_CACHE_HOME','RENDER_WORKDIR'])
      if (process.env[k]) env[k]=process.env[k];
  }
  const helper=spawn(process.env.PYTHON||'python3',['-B',path.join(__dirname,'fixture.py')],
                     {cwd:repo,env,stdio:['pipe','pipe','inherit']});
  let browser, a, b;
  try {
    const lines=require('node:readline').createInterface({input:helper.stdout})[Symbol.asyncIterator]();
    const settings=JSON.parse((await lines.next()).value);
    offline=settings.third;
    rpc=async(side,op,args)=>{
      helper.stdin.write(JSON.stringify({side,op,args})+'\n');
      const answer=JSON.parse((await lines.next()).value);
      assert.equal(answer.isError,false,answer.content[0].text.slice(0,260));
      return answer.structuredContent;
    };
    browser=await pw[engine].launch({headless:true});
    a=await browser.newPage({viewport:{width:430,height:620},locale:'zh-CN'});
    b=await browser.newPage({viewport:{width:320,height:560},locale:'zh-CN'});
    for(const p of [a,b]) await setup(p);
    await Promise.all([a.goto(settings.a),b.goto(settings.b)]);
    await wait(a,'还没有跨设备工单');await snap(a,'empty');
    for(const p of [a,b]){
      assert.equal(await p.locator('#peer-post').count(),0);
      assert.equal(await p.getByRole('button',{name:/派单|查收|验收|允许本次/}).count(),0);
    }
    const first=await send('a',settings.remote,'双向联调 · 设备校验',{action:'file.inspect',text:'演示数据\nsecond line\n'});
    await detail(a,first.subject,'待查收');
    await snap(a,'detail');await testSize(a);
    const download=a.waitForEvent('download');
    await click(a,'.peer-download');
    const file=await download;assert.ok(fs.statSync(await file.path()).size>100);
    await review('a',first);
    await modalWait(a,'已通过');await click(a,'#mclose');
    const ask=await send('a',settings.remote,'只读协作 · 合成样题',{action:'cursor.ask'});
    await detail(a,ask.subject,'待查收');
    await testSize(a);await snap(a,'ask');await click(a,'#mclose');
    await review('a',ask,'revise');
    const retry=await rpc('a','run',{id:ask.id,force:true,expected_run_id:ask.run_id,wait_sec:12});
    assert.equal(retry.state,'done');await review('a',retry);
    await a.locator('.peer-item').filter({hasText:'2 轮'}).waitFor();
    assert.equal(await a.locator('.peer-item').count(),2);
    await snap(a,'list'); await testSize(a);
    const subjects=await a.locator('.peer-list .peer-row-title').allTextContents();
    assert.deepEqual(subjects,['双向联调 · 设备校验','只读协作 · 合成样题']);
    await a.locator('.peer-item').last().click();
    const select=a.locator('.peer-sheet select').first();
    await select.selectOption({index:1});
    await modalWait(a,'需修改');
    await testSize(a);await click(a,'#mclose');
    for (const width of [320,390,430]) {
      await a.setViewportSize({width,height:560});
      await testSize(a);
      await snap(a,'w'+width);
    }
    await click(a,'.peer-devices summary');
    await a.locator('.peer-device-item').nth(2).waitFor();
    await testSize(a);await snap(a,'devices');
    await click(a,'.peer-devices summary');await click(a,'#peer-find');
    await a.locator('#peer-query').fill('不在列表');
    await a.locator('#peer-query').press('Enter');
    await wait(a,'没有符合条件的工单');
    await click(a,'#peer-find');
    await a.locator('#peer-query').fill('双向联调');
    await a.locator('#peer-direction').selectOption('out');
    await a.locator('#peer-device-filter').selectOption(settings.remote);
    await testSize(a);await snap(a,'find');
    await getBy(a,'查看结果').click();
    await a.locator('.peer-item').filter({hasText:'双向联调'}).waitFor();
    assert.equal(await a.locator('.peer-item').count(),1);
    await click(a,'.peer-filters-active button');
    await a.locator('.peer-item').nth(1).waitFor();
    await getBy(a,'本机消息').click();assert.equal(await a.locator('#feed').isVisible(),true);
    await getBy(a,'跨设备').click();
    await a.evaluate(()=>window.__collabSetCollapsed(true));
    assert.equal(await a.locator('#peer-feed').isVisible(),false);
    assert.equal(await a.locator('#peer-feed .peer-item').count(),0);
    await a.evaluate(()=>window.__collabSetCollapsed(false));await a.locator('.peer-item').first().waitFor();
    await a.locator('#project').selectOption('*');
    await a.locator('#feed .peer-mixed').nth(1).waitFor();
    await a.locator('#feed .msg').first().waitFor();
    await testSize(a);await snap(a,'mixed');
    assert.deepEqual(await a.locator('#feed > .peer-mixed, #feed > .msg').evaluateAll(nodes=>
      nodes.map(n=>n.classList.contains('peer-mixed') ? n.querySelector('strong').textContent : 'local')),
      ['双向联调 · 设备校验','local','只读协作 · 合成样题']);
    assert.equal(await a.locator('#feed .peer-kind').first().innerText(),'跨设备');
    assert.ok((await a.locator('#feed .peer-project').first().innerText()).length>0);
    await a.locator('#feed .peer-mixed').first().click();
    await modalWait(a,'已通过'); await click(a,'#mclose');
    await getBy(a,'跨设备').click();
    await a.locator('#peer-feed .peer-item').last().waitFor();
    assert.equal(await a.locator('#feed').isVisible(),false);
    await getBy(a,'全部消息').click();await a.locator('#feed .peer-mixed').nth(1).waitFor();
    // A watches all projects while only the remote queue changes. Local /messages may return 304.
    const incoming='混排 · 远端新单';
    const arrived=await send('b',settings.local,incoming,{action:'file.inspect',text:'ok'});
    const added=a.locator('#feed .peer-mixed').filter({hasText:incoming});
    await added.filter({hasText:'已交付'}).waitFor({timeout:16000});
    const dispatch=await added.getAttribute('data-sent');
    await review('b',arrived);
    await added.filter({hasText:'已通过'}).waitFor({timeout:16000});
    assert.equal(await added.getAttribute('data-sent'),dispatch);
    assert.equal(await a.locator('#feed > .peer-mixed').last().getAttribute('data-sent'),dispatch);
    assert.equal(await a.locator('#feed .msg').count(),1);
    await a.evaluate(()=>window.__collabSetCollapsed(true));
    assert.equal(await a.locator('#feed .peer-mixed').count(),0);
    await a.evaluate(()=>window.__collabSetCollapsed(false));
    await added.waitFor();
    console.log(engine,'PASS mixed timeline, live arrivals, review position, fold and restore');
    await work(a,b,settings);
    await projects(a,settings);
    if(process.env.COLLAB_TEST_VIDEO==='1') await video(a,b,settings);
    const offlineJob=await send('a',offline,'离线测试',{action:'file.inspect',text:'queued'});
    await detail(a,'离线测试','等待同步');
    await rpc('a','cancel',{id:offlineJob.id,run_id:offlineJob.run_id});
    await modalWait(a,'已取消');await click(a,'#mclose');
    await getBy(a,'全部消息').click();
    await a.locator('#feed .peer-mixed').filter({hasText:'离线测试'}).waitFor();
    const times=await a.locator('#feed .peer-mixed').evaluateAll(ns=>ns.map(n=>Number(n.dataset.sent)));
    assert.deepEqual(times,times.slice().sort((a,b)=>a-b));
    await getBy(a,'跨设备').click();
    await a.locator('.peer-scroll .peer-item').last().waitFor();
    const bottom=await a.locator('.peer-scroll').evaluate(s=>s.scrollHeight-s.clientHeight-s.scrollTop);
    assert.ok(bottom<=2,'bottom offset '+bottom);
    await testSize(a);await snap(a,'bottom');
    assert.equal(errors.length,0);
    console.log(engine,'PASS view-only HUD, file, pickup/review, ask, retry, cancel, group, narrow widths, collapse, offline third node');
  } catch(e) {
    for (const [i,p] of [a,b].entries()) if(p) {
      console.log(i,await p.locator('body').innerText().catch(()=>'')); await snap(p,'error'+i).catch(()=>{});
    }
    throw e;
  } finally {if(browser)await browser.close();helper.stdin.end();}
}
main().catch(e=>{console.error(e);process.exitCode=1});
