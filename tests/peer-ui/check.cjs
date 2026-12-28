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
const snap=(p,name)=>qa && p.screenshot({path:path.join(qa,engine+'-'+name+'.png')});
const click=async(p,sel)=>p.locator(sel).first().click({timeout:9000});
const wait=async(p,text)=>p.getByText(text,{exact:true}).first().waitFor({state:'visible',timeout:13000});
const testSize=async(p)=>{
  const bad=await p.evaluate(()=>[...document.querySelectorAll('#peer-bar,#peer-feed,.peer-item,.peer-sheet,.mcontent,.peer-sub, #peer-file, .peer-check')].filter(n=>n.clientWidth&&n.scrollWidth>n.clientWidth+1).map(n=>[n.className,n.id,n.clientWidth,n.scrollWidth]));
  assert.deepEqual(bad,[]);
};
const setup=async p=>{
  p.setDefaultTimeout(9000);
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
async function main() {
  const env={PATH:process.env.PATH, PYTHONPATH:path.join(repo,'src'), LANG:process.env.LANG||'en_US.UTF-8'};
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
    await a.locator('.peer-item').first().click();
    const select=a.locator('.peer-sheet select').first();
    await select.selectOption({index:1});
    await modalWait(a,'需修改');
    await testSize(a);await click(a,'#mclose');
    for (const width of [320,390,430]) {
      await a.setViewportSize({width,height:560});
      await testSize(a);
      await snap(a,'w'+width);
    }
    await getBy(a,'本机消息').click();assert.equal(await a.locator('#feed').isVisible(),true);
    await getBy(a,'跨设备').click();
    await a.evaluate(()=>window.__collabSetCollapsed(true));
    assert.equal(await a.locator('#peer-feed').isVisible(),false);
    assert.equal(await a.locator('#peer-feed .peer-item').count(),0);
    await a.evaluate(()=>window.__collabSetCollapsed(false));await a.locator('.peer-item').first().waitFor();
    await click(a,'#peer-post');await a.locator('#peer-target').selectOption(settings.third);
    await a.locator('#peer-subject').fill('离线测试');await click(a,'#peer-next');await wait(a,'目标暂不可接单，工单会排队等待。');
    await click(a,'#peer-send');await modalWait(a,'等待同步');
    await getBy(a,'取消本轮').click();await click(a,'[data-op=cancel]');await modalWait(a,'已取消');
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
