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
async function compose(p,remote,subject,action='file.inspect',file) {
  await click(p,'#peer-post');
  await p.locator('#peer-target').selectOption(remote);
  await p.locator('#peer-action').selectOption(action);
  await p.locator('#peer-subject').fill(subject);
  if (file) {
    await getBy(p,'本地文件').click();
    await p.locator('#peer-file').setInputFiles(file);
  }
  await testSize(p);
  await snap(p,action==='file.inspect'?'composer':'ask');
  await click(p,'#peer-next');
  await testSize(p);
  await click(p,'#peer-send');
  await wait(p,subject);
}
async function modalWait(p,text) {
  await p.locator('#mcontent').getByText(text,{exact:true}).first().waitFor({state:'visible',timeout:15500});
}
async function approve(p,title,label) {
  await p.locator('.peer-item').filter({hasText:title}).filter({hasText:'待我确认'}).first().click({timeout:18000});
  await modalWait(p,'待我确认');
  await testSize(p);
  await getBy(p,label).click();
  await click(p,'[data-op=allow]');
  await modalWait(p,'已交付');
  await testSize(p);
}
async function review(p,decision,comment) {
  await modalWait(p,'待查收');
  await click(p,'[data-op=pickup]');
  await modalWait(p,'待验收');
  await p.locator('#peer-comment').fill(comment);
  await click(p,'[data-verdict='+decision+']');
  await click(p,'[data-op=review]');
  await modalWait(p,decision==='accept'?'已通过':'需修改');
}
async function work(a,b,settings) {
  const title='核对库存变动';
  await a.setViewportSize({width:390,height:650});
  await click(a,'#peer-post');
  await a.locator('#peer-target').selectOption(settings.remote);
  await a.locator('#peer-action').selectOption('cursor.task');
  await a.locator('#peer-subject').fill(title);
  await a.locator('#peer-next').click();
  await modalWait(a,'请写明任务、验收条件和交付文件名。');
  await a.locator('#peer-prompt').fill('按 SKU 更新库存量，修正 summary.json');
  await a.locator('#peer-criteria').fill('逐项余额和合计准确。\n保留键名。');
  await a.locator('#peer-filename').fill('summary.json');
  await a.locator('#peer-attachments').setInputFiles([
    {name:'stock.csv',mimeType:'text/csv',buffer:Buffer.from('sku,in,out\nA,18,7\nB,14,4\n')},
    {name:'summary.json',mimeType:'application/json',buffer:Buffer.from('{"A":0,"B":0,"total":0}\n')}
  ]);
  await a.locator('.peer-inputs details').nth(1).waitFor();
  await a.locator('#mcontent').evaluate(n=>n.scrollTop=0);
  await testSize(a);await snap(a,'order');
  await click(a,'#peer-next'); await testSize(a); await snap(a,'order-check');
  await click(a,'#peer-send'); await modalWait(a,'待对方确认');
  await approve(b,title,'允许本次任务');
  await modalWait(a,'待查收');
  await a.locator('#mcontent .peer-block[open] pre').filter({hasText:'+++ b/summary.json'}).waitFor();
  await testSize(a);await snap(a,'changes');
  await review(a,'revise','请补充合计字段 total');
  await getBy(a,'修改后重发').click();
  assert.match(await a.locator('#peer-prompt').inputValue(),/请补充合计字段 total/);
  await a.locator('.peer-inputs details').filter({hasText:'summary.json'}).locator('summary').click();
  await modalWait(a,'{"A":11,"B":10}');
  await click(b,'#mclose');
  await click(a,'#peer-next');await click(a,'#peer-send');await modalWait(a,'待对方确认');
  await approve(b,title,'允许本次任务');
  await review(a,'accept','合计 21，符合要求');
  await testSize(a);await snap(a,'accepted');
  await click(a,'#mclose');await click(b,'#mclose');
  await a.locator('.peer-item').filter({hasText:title}).filter({hasText:'2 轮'}).waitFor();
  assert.equal(await a.locator('.peer-item').filter({hasText:title}).count(),1);
  console.log(engine,'PASS custom editor, inputs, changes, revision, re-approval, acceptance');
}
async function video(a,b,settings) {
  const title='平移镜头 · 5 秒';
  await a.setViewportSize({width:430,height:660});
  await click(a,'#peer-post');
  await a.locator('#peer-target').selectOption(settings.remote);
  await a.locator('#peer-action').selectOption('video.render');
  await a.locator('#peer-subject').fill(title);
  await a.locator('#peer-shot').selectOption('camera');
  await a.locator('#peer-start').fill('259');
  await click(a,'#peer-next');await modalWait(a,'起点和终点应是 256 到 1024 之间递增的偶数。');
  await a.locator('#peer-start').fill('256');
  await testSize(a);await snap(a,'movie-order');
  await click(a,'#peer-next');await click(a,'#peer-send');await modalWait(a,'待对方确认');
  await approve(b,title,'允许本次合成');await modalWait(a,'待查收');
  await click(a,'[data-op=pickup]');await modalWait(a,'待验收');
  await click(a,'[data-verdict=accept]');await modalWait(a,'请先完整播放本轮样片并勾选确认。');
  await getBy(b,'派回原机复验').click();
  await click(b,'[data-op=verify]');await modalWait(b,'待对方确认');
  await click(a,'#mclose');
  await approve(a,'复验 · '+title,'允许本次复验');
  await a.locator('.scene-ok').filter({hasText:'120 帧独立复验通过'}).waitFor();
  await a.locator('.sample-tabs button').nth(3).click();
  await a.locator('.frame-pair').scrollIntoViewIfNeeded();
  await snap(a,'replayed'); await testSize(a);
  await review(b,'accept','120 帧一致');
  await click(b,'#mclose'); await click(a,'#mclose');
  await a.locator('.peer-item').filter({hasText:'待验收'}).filter({hasText:title}).click();
  const movie=a.locator('.peer-sheet video');
  const playable=await movie.evaluate(async v=>{
    v.muted=true;
    try { await v.play(); return true; } catch(_) { return false; }
  });
  if(playable) {
    await a.waitForFunction(()=>document.querySelector('.peer-sheet video')?.ended,null,{timeout:12000});
    await movie.scrollIntoViewIfNeeded();
    await snap(a,'played');
    await a.locator('#peer-played').check();
    await click(a,'[data-verdict=accept]');await click(a,'[data-op=review]');await modalWait(a,'已通过');
  }
  await click(a,'#mclose');
  console.log(engine,'PASS video render + replay + independent decisions. Playback',playable);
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
    const settings=JSON.parse(await new Promise((resolve,reject)=>{
      require('node:readline').createInterface({input:helper.stdout}).once('line',resolve);
      helper.once('error',reject);
      helper.once('exit',()=>reject(Error('server exit')));
    }));
    browser=await pw[engine].launch({headless:true});
    a=await browser.newPage({viewport:{width:430,height:620},locale:'zh-CN'});
    b=await browser.newPage({viewport:{width:320,height:560},locale:'zh-CN'});
    for(const p of [a,b]) await setup(p);
    await Promise.all([a.goto(settings.a),b.goto(settings.b)]);
    await wait(a,'还没有跨设备工单');await snap(a,'empty');
    await compose(a,settings.remote,'双向联调 · 设备校验','file.inspect',{name:'演示.txt',mimeType:'text/plain',buffer:Buffer.from('演示数据\nsecond line\n')});
    await modalWait(a,'待查收');await snap(a,'detail');await testSize(a);
    const archivePromise=a.waitForEvent('download');
    await click(a,'.peer-download');
    const archive=await archivePromise;
    assert.match(archive.suggestedFilename(),/^dlv_[0-9a-f]{32}\.zip$/);
    const bytes=fs.readFileSync(await archive.path());
    assert.equal(bytes.subarray(0,2).toString(),'PK');
    for(const name of ['manifest.json','report.txt','report.json']) assert.ok(bytes.includes(Buffer.from(name)));
    await modalWait(a,'待查收');
    await click(a,'[data-op="pickup"]');
    await modalWait(a,'待验收');await a.locator('#peer-comment').fill('逐项核对无误');
    await click(a,'[data-verdict=accept]');await click(a,'[data-op=review]');
    await modalWait(a,'已通过');
    await click(a,'#mclose');
    await b.locator('.peer-item').filter({hasText:'已通过'}).waitFor();
    await click(b,'.peer-item');
    assert.equal(await b.locator('[data-op=pickup],[data-op=review],[data-verdict]').count(),0);
    await testSize(b);
    await click(b,'#mclose');
    await compose(a,settings.remote,'只读协作 · 合成样题','cursor.ask');
    await modalWait(a,'待对方确认');
    await b.locator('.peer-item').filter({hasText:'待我确认'}).waitFor();
    await b.evaluate(()=>window.__collabSetCollapsed(true));
    await b.locator('#mini-summary').filter({hasText:'跨机 1'}).waitFor({timeout:5000});
    assert.equal(await b.locator('#peer-feed .peer-item').count(),0);
    await snap(b,'pill');
    await b.evaluate(()=>window.__collabSetCollapsed(false));
    await b.locator('.peer-item').filter({hasText:'待我确认'}).click();
    await modalWait(b,'待我确认');await testSize(b);await b.waitForTimeout(200);await snap(b,'allow');
    await getBy(b,'本次允许 Cursor').click();
    await click(b,'[data-op=allow]');await modalWait(b,'已交付');
    await modalWait(a,'待查收'); await click(a,'[data-op=pickup]');
    await modalWait(a,'待验收');await click(a,'[data-verdict=revise]');
    await modalWait(a,'请先填写验收意见。');
    await a.locator('#peer-comment').fill('再测一轮');
    await click(a,'[data-verdict=revise]');await click(a,'[data-op=review]');
    await modalWait(a,'需修改');await getBy(a,'重发新一轮').click();await click(a,'[data-op=retry]');
    await modalWait(a,'待对方确认');await testSize(a);
    await getBy(a,'取消本轮').click();await click(a,'[data-op=cancel]');await modalWait(a,'已取消');
    await click(a,'#mclose');await click(b,'#mclose');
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
    await compose(b,settings.local,incoming,'file.inspect',{name:'note.txt',mimeType:'text/plain',buffer:Buffer.from('ok')});
    await modalWait(b,'待查收');
    const added=a.locator('#feed .peer-mixed').filter({hasText:incoming});
    await added.filter({hasText:'已交付'}).waitFor({timeout:16000});
    const dispatch=await added.getAttribute('data-sent');
    await review(b,'accept',''); await click(b,'#mclose');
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
    if(process.env.COLLAB_TEST_VIDEO==='1') await video(a,b,settings);
    await click(a,'#peer-post');await a.locator('#peer-target').selectOption(settings.third);
    await a.locator('#peer-action').selectOption('file.inspect');
    await a.locator('#peer-subject').fill('离线测试');await click(a,'#peer-next');await wait(a,'目标暂不可接单，工单会排队等待。');
    await click(a,'#peer-send');await modalWait(a,'等待同步');
    await getBy(a,'取消本轮').click();await click(a,'[data-op=cancel]');await modalWait(a,'已取消');
    await click(a,'#mclose');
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
    console.log(engine,'PASS forms, file, pickup/review, ask, reject empty comment, retry, cancel, group, narrow widths, collapse, offline third node');
  } catch(e) {
    for (const [i,p] of [a,b].entries()) if(p) {
      console.log(i,await p.locator('body').innerText().catch(()=>'')); await snap(p,'error'+i).catch(()=>{});
    }
    throw e;
  } finally {if(browser)await browser.close();helper.stdin.end();}
}
main().catch(e=>{console.error(e);process.exitCode=1});
