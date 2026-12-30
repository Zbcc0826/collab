const {launch,frames,sizes,hud,assert,path,fs}=require('./browser.cjs');
const {measure,output}=require('./measure.cjs');
const selectors={frame:'#content',toolbar:'#controls',project:'#project',row:'.tasks-table button.tr',
  main:'.tr .stack',title:'.tr .task-title',meta:'.tr .actor-name',time:'.tr time',action:'#compose',footer:'#foot',
  heading:'h1',colTitle:'.tr.thead > span:nth-child(1)',colActor:'.tr.thead > span:nth-child(2)',
  colState:'.tr.thead > span:nth-child(3)',colTime:'.tr.thead > span:nth-child(6)',run:'.tr .execution',
  detail:'#inspector',sidebar:'#sidebar',tree:'.outline-row',filter:'#filters label',mark:'#sections button'};
async function capture(data) {
  const out=output();
  const shots={dataset:data.dataset,now:data.now,count:data.count,engine:data.engine,version:data.version,views:[]};
  for(const [width,height] of sizes){
    const p=await data.page(width,height);
    const save=async name=>{await frames(p);await p.screenshot({path:out(name+'-'+width+'.png'),scale:'css',animations:'disabled'})};
    const click=async s=>p.locator(s).first().click();
    const ready=async()=>{await p.waitForFunction(()=>!document.querySelector('#inspector').hidden &&
      document.querySelector('#inspector').getAttribute('aria-busy')==='false');await frames(p)};
    const close=async()=>click('#inspector .close');
    try{
      await p.goto(data.url+'/workbench');
      await p.locator('.tasks-table button.tr').first().waitFor();
      await p.waitForFunction(()=>!document.querySelector('#sync-state').textContent.includes('扫描中'));
      await p.waitForTimeout(950);
      await p.mouse.move(1,1);
      assert.equal(await p.locator('.tasks-table button.tr').count(),data.count);
      const view=await measure(p,selectors,out('list-'+width),{columns:['colActor','colState']});
      assert.equal(view.dpr,1);
      assert.equal(view.scrollTop,0);
      shots.views.push(view);
      await click('button.tr[data-task*="editor-call-0011"]');
      await ready();
      await save('detail');
      await click('[data-key="detail:diff"]');
      await ready();
      await save('diff');
      await close();
      await click('[data-key="mode:board"]');await save('board');
      await click('[data-key="mode:graph"]');await save('deps');
      if(width<=1000) await click('#show-side');
      await click('[data-view="trees"]');
      await p.locator('.tree-table button.tr').first().waitFor();
      await save('trees');
      await click('[data-key="mode:map"]');await save('map');
      await p.locator('#search').fill('feature/document-search');
      await save('long');
      await p.locator('#search').fill('不存在的分支');await save('empty');
      console.log(width,view.values.row[0].h,view.rootWidth);
    }catch(e){
      console.error(await p.locator('body').innerText().then(s=>s.slice(-600)));
      await save('failure');
      throw e;
    }finally{await p.close()}
  }
  fs.writeFileSync(out('list.json'),JSON.stringify(shots,null,2));
}
launch(capture).catch(e=>{console.error(e);process.exitCode=1});
