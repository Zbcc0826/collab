// End-to-end pagination on the real local HTTP handlers; no network peer, personal data or model.
const {spawn}=require('node:child_process');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const pw=require('playwright');
const engine=process.argv[2] || 'webkit';
const repo=path.resolve(__dirname,'../..');
const shots=process.env.COLLAB_UI_SCREENSHOTS;
if(shots) fs.mkdirSync(shots,{recursive:true});
const cards='#feed > .msg, #feed > .peer-mixed';
const remote='.peer-list > .peer-item';

async function main() {
  const env={PATH:process.env.PATH,LANG:process.env.LANG||'en_US.UTF-8',PYTHONPATH:path.join(repo,'src')};
  const fixture=spawn(process.env.PYTHON||'python3',['-B',path.join(__dirname,'history_fixture.py')],
                      {cwd:repo,env,stdio:['pipe','pipe','inherit']});
  const lines=require('node:readline').createInterface({input:fixture.stdout})[Symbol.asyncIterator]();
  let browser,p;
  const snap=async name=>shots && p.screenshot({path:path.join(shots,name+'.png')});
  try {
    const {url,old}=JSON.parse((await lines.next()).value);
    browser=await pw[engine].launch({headless:true});
    p=await browser.newPage({viewport:{width:390,height:620},locale:'zh-CN'});
    const errors=[], pages=[];
    p.setDefaultTimeout(8500);
    p.on('pageerror',err=>{errors.push(err.message);console.log('PAGEERR',err.message)});
    p.on('request',r=>{if(r.url().includes('history=older')) pages.push(r.url())});
    const frames=()=>p.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done()))));
    async function count(sel,n) {
      await p.waitForFunction(([sel,n])=>document.querySelectorAll(sel).length===n,[sel,n]);
      await frames();
      assert.equal(await p.locator(sel).count(),n);
    }
    const box=sel=>p.locator(sel);
    const bottom=async sel=>p.waitForFunction(s=>{
      const n=document.querySelector(s);
      return n && n.clientHeight && n.scrollHeight-n.clientHeight-n.scrollTop<2;
    },sel);
    async function older(scroll,selector,n) {
      const requests=pages.length;
      const point=await box(scroll).evaluate((target,selector)=>{
        target.scrollTop=0;
        const first=document.querySelector(selector);
        window.anchorCard=first;
        const y=first.getBoundingClientRect().top-target.getBoundingClientRect().top;
        // Multiple inputs while the page is in flight must produce a single request.
        for(let i=0;i<4;i++) target.dispatchEvent(new WheelEvent('wheel',{deltaY:-70}));
        return {key:first.dataset.historyKey||first.dataset.message,y};
      },selector);
      await count(selector,n);
      const after=await p.evaluate(([sel,root,key])=>{
        const node=[...document.querySelectorAll(sel)].find(n=>(n.dataset.historyKey||n.dataset.message)===key);
        if(window.anchorCard!==node) throw new Error("recreated the anchor card");
        return node.getBoundingClientRect().top-document.querySelector(root).getBoundingClientRect().top;
      },[selector,scroll,point.key]);
      assert.ok(Math.abs(after-point.y)<2,'anchor '+point.y+' -> '+after);
      assert.equal(pages.length,requests+1);
    }
    async function reset(sel,n,scroll) {
      await p.evaluate(()=>window.__collabSetCollapsed(true));
      assert.equal(await box(sel).count(),0);
      await p.evaluate(()=>window.__collabSetCollapsed(false));
      await count(sel,n);
      await bottom(scroll);
    }
    await p.goto(url);
    await count(remote,8);
    await bottom('.peer-scroll');
    assert.equal(pages.length,0);
    await older('.peer-scroll',remote,18);
    await snap('peer-older');
    await older('.peer-scroll',remote,28);
    await older('.peer-scroll',remote,31);
    assert.equal(await box('.peer-scroll .history-more').count(),0);
    await reset(remote,8,'.peer-scroll');
    await older('.peer-scroll',remote,18);
    await box('#btn-refresh').click();
    await count(remote,8);
    await bottom('.peer-scroll');
    await box('#peer-find').click();
    await box('#peer-query').fill('上周');
    await box('#peer-query').press('Enter');
    await p.getByText('近 7 天没有符合条件的工单',{exact:true}).waitFor();
    await box('.peer-scroll .history-more').click();
    await count(remote,10);
    await box('.peer-filters-active button').click();
    await count(remote,8);
    console.log(engine,'PASS cross-device 8+10+10+3, anchors, filters, collapse, refresh');
    await p.getByRole('button',{name:'本机消息',exact:true}).click();
    await count(cards,8);
    await bottom('#feed');
    const stats=await box('#stats').innerText();
    assert.ok(stats.includes('完成 31'));
    await box('#feed').evaluate(s=>s.scrollTop=0);
    await count(cards,18);
    await box('[data-message="card-22"] .call-toggle').click();
    await box('[data-message="report-22"]').waitFor();
    await older('#feed',cards,28);
    await box('[data-message="report-22"]').waitFor({state:'attached'});
    assert.equal(await box('[data-message="card-22"] .call-toggle').getAttribute('aria-expanded'),'true');
    assert.equal(await box('#stats').innerText(),stats);
    await older('#feed',cards,31);
    await reset(cards,8,'#feed');
    await p.setViewportSize({width:320,height:550});
    await box('#feed').evaluate(n=>n.scrollTop=42);
    const area=await box('#feed').boundingBox();
    await p.mouse.move(area.x+40,area.y+60);
    await p.mouse.wheel(0,-100);
    await count(cards,18);
    await snap('local-older');
    await box('#btn-refresh').click();
    await count(cards,8);
    await bottom('#feed');
    await box('#project').selectOption(old);
    await p.getByText('近 7 天暂无消息',{exact:true}).waitFor();
    await snap('empty-week');
    await box('#recent-bar .rbar-hd').click();
    const one=p.waitForResponse(/\/api\/messages\?.*history=item/);
    await box('#recent-bar .rbar-item button').first().click();
    assert.equal((await (await one).json()).messages.length,1);
    await box('#mclose').click();
    await count(cards,0);
    await box('#feed .history-more').focus();
    await p.keyboard.press('Enter');
    await count(cards,4);
    assert.equal(await box('#feed .history-more').count(),0);
    await p.reload();
    await p.getByText('近 7 天暂无消息',{exact:true}).waitFor();
    await count(cards,0);
    console.log(engine,'PASS local history, complete threads, full counts, wheel, keyboard, empty week, reload');
    await p.setViewportSize({width:430,height:610});
    await box('#project').selectOption('*');
    await count(cards,16);
    await bottom('#feed');
    await older('#feed',cards,26);
    assert.equal(await box('#feed > .peer-mixed').count(),13);
    assert.equal(await box('#feed > .msg').count(),13);
    await snap('mixed-older');
    const before=await box('#feed').evaluate(n=>n.scrollTop);
    fixture.stdin.write('arrive\n');
    assert.equal((await lines.next()).value,'arrived');
    await count(cards,27);
    assert.ok(Math.abs(await box('#feed').evaluate(n=>n.scrollTop)-before)<2);
    await box('[data-message="arrival"]').waitFor({state:'attached'});
    await older('#feed',cards,37);
    await reset(cards,17,'#feed');
    await older('#feed',cards,27);
    await box('#btn-refresh').click();
    await count(cards,17);
    await bottom('#feed');
    console.log(engine,'PASS mixed single 10-card budget, live arrivals, reload, pin latest');
    const pageURL=/\/api\/messages\?.*history=older/;
    await p.route(pageURL,r=>r.fulfill({status:503,body:'unavailable'}),{times:1});
    await box('#feed').evaluate(n=>n.scrollTop=0);
    await p.getByText('加载失败，点击重试',{exact:true}).waitFor();
    await count(cards,17);
    await box('#feed .history-more').click();
    await count(cards,27);
    let reply;
    const blocked=new Promise(resolve=>{reply=resolve});
    await p.route(pageURL,async route=>{
      const response=await route.fetch();
      await blocked;
      await route.fulfill({response});
    },{times:1});
    const request=p.waitForRequest(pageURL);
    await box('#feed').evaluate(n=>n.scrollTop=0);
    await request;
    await reset(cards,17,'#feed');
    const stale=p.waitForResponse(pageURL);
    reply();
    await stale;
    await frames();
    assert.equal(await box(cards).count(),17);
    assert.equal(await box('#feed').evaluate(el=>el.scrollWidth>el.clientWidth+1),false);
    assert.deepEqual(errors,[]);
    console.log(engine,'PASS failure + retry, stale response after reset discarded');
  } catch(err) {
    if(p) {
      console.log('count',await p.locator(cards).count(),'remote',await p.locator(remote).count());
      console.log((await p.locator('body').innerText()).slice(0,280));
      await snap('error').catch(()=>{});
    }
    throw err;
  } finally {
    fixture.stdin.end();
    if(browser) await browser.close();
  }
}
main().catch(err=>{console.error(err);process.exitCode=1});
