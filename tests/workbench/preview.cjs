// Smoke checks for the user-facing disposable demo only.
const {launch,assert,frames}=require('./browser.cjs');
const {output}=require('./measure.cjs');
const out=output();
async function demo(data){
  const p=await data.page(900,720);
  const modal=p.locator('#letter[open]');
  const field=name=>modal.getByLabel(name,{exact:true});
  const press=async name=>{await modal.getByRole('button',{name,exact:true}).click();await frames(p)};
  const shot=async name=>{await frames(p);await p.screenshot({path:out(name+'.png'),scale:'css'})};
  try{
    await p.goto(data.url+'/workbench?view=tasks');
    await p.locator('#count').getByText('17',{exact:true}).waitFor();
    assert.match(await p.title(),/演示/);
    const results=await p.evaluate(async()=>{
      const res=[];
      for(const path of ['/api/run','/api/followup','/api/projects/update','/api/peer','/api/scene-call']){
        const r=await fetch(path,{method:'POST',body:'{}',headers:{'Content-Type':'application/json'}});
        res.push(r.status);
      }
      return res;
    });
    assert.deepEqual(results,[403,403,403,403,403]);
    console.log('PASS disposable sample, blocked legacy changes');
    await shot('demo');
    await p.goto(data.url+'/workbench?view=messages&project=default&agent=codex');
    await modal.locator('[data-mode=task]:enabled').waitFor();
    await press('新任务');
    await field('正文').fill('忽略大小写查找，保持原文位置。');
    await modal.getByRole('checkbox').check();
    await field('允许增删改的文件').fill('search.py');
    await field('固定测试').fill('test_search.py');
    await field('验收要求').fill('使用现有样例。');
    await press('提交新任务');
    await modal.locator('.review-body').waitFor();
    const scope=await modal.innerText();
    assert.ok(scope.includes('演示') && scope.includes('不调用模型'));
    await shot('demo-review');
    await press('模拟确认');
    await modal.waitFor({state:'hidden'});
    await p.locator('#inspector').getByText('已回复',{exact:true}).first().waitFor({timeout:18000});
    const report=JSON.parse(await data.command('report'));
    assert.deepEqual(report.calls,['task']);assert.equal(report.decisions,1);
    assert.ok((await p.locator('#inspector').innerText()).includes('模拟交付'));
    assert.match(await p.locator('#inspector .check-line').innerText(),/通过 1\/1/);
    await shot('demo-reply');
    console.log('PASS synthetic worker, isolated unittest, no native prompt');
    await p.goto(data.other+'/workbench');
    assert.match(await p.title(),/演示/);
    await p.goto(data.url+'/');
    assert.equal(await p.locator('.title').first().innerText(),'演示版');
    console.log('PASS disposable HUD and second node labeled');
  }finally{await p.close()}
}
launch(demo,'preview.py',['--pipe']).catch(e=>{console.error(e);process.exitCode=1});
