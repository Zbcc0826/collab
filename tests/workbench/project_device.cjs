// Explicit local fixture. Simulated consent, actual file manifests, tests and worktree.
const {launch,assert,frames} = require('./browser.cjs');
const {output} = require('./measure.cjs');
const out=output();

async function exercise(data){
  const p=await data.page(900,720);
  p.setDefaultTimeout(18000);
  const inspect=p.locator('#inspector:not([hidden])'), modal=p.locator('#letter[open]');
  const field=name=>modal.getByLabel(name,{exact:true});
  const button=(root,name)=>root.getByRole('button',{name,exact:true});
  const press=async (root,name)=>{await button(root,name).click();await frames(p)};
  const go=name=>press(inspect,name);
  const choose=name=>press(modal,name);
  const wait=name=>inspect.getByText(name,{exact:true}).first().waitFor();
  const shot=async name=>{
    await frames(p);
    await p.screenshot({path:out('macos-'+name+'-900.png'),scale:'css',animations:'disabled'});
  };
  const state=async stage=>JSON.parse(await data.command(stage));
  let record;
  async function checked(stage){
    const r=await state(stage);
    if(!record)record=r;
    for(const k of ['call','run','snapshot'])assert.equal(r[k],record[k]);
    assert.ok(r.unchanged&&r.launches===1);
    console.log(stage,JSON.stringify(r));
  }
  const confirm=async()=>{
    await choose('核对并验证');
    await modal.waitFor({state:'hidden',timeout:45000});
    await inspect.locator('.mail-body').waitFor();
    await frames(p);
  };
  try{
    console.log('Mac',data.version_id,data.engine,data.version,'owner=simulated agent=fake tests=real');
    await p.goto(data.url+'/workbench?view=messages&project=default&agent=codex');
    await modal.locator('[data-mode=task]:enabled').waitFor();
    assert.equal(await field('设备').inputValue(),'local');
    assert.equal(await field('执行者').inputValue(),'codex');
    await choose('新任务');
    await field('标题').fill('修复库存汇总并补齐两端实现');
    await field('正文').fill(data.task);
    await modal.getByRole('checkbox').check();
    await field('允许增删改的文件').fill(data.manifest.writable.join('\n'));
    await field('固定测试').fill(data.manifest.tests.join('\n'));
    await field('验收要求').fill(data.manifest.criteria);
    await choose('提交新任务');
    const preview=await modal.locator('.review-body').innerText();
    for(const value of ['本机','codex',data.task,data.base,...data.manifest.writable,...data.manifest.tests])
      assert.ok(preview.includes(value),'missing manifest field: '+value);
    await shot('scope');
    await confirm();
    await wait('已回复');
    await checked('reply');
    assert.equal(await button(inspect,'验收').count(),0);
    assert.equal(await button(inspect,'创建工作树').count(),0);
    await shot('reply');
    console.log('PASS macos one task, one reply, two real tests');
    await go('查收');await confirm();
    await wait('查收');await checked('pickup');
    await go('验收');
    assert.equal(await field('验收结论').locator('option[value=accept]').count(),0);
    await p.keyboard.press('Escape');
    await modal.waitFor({state:'hidden'});
    console.log('PASS macos pickup cannot pass before independent checks');
    await go('独立复验');await confirm();
    await wait('发单端独立复验');
    await checked('verify');
    const checks=inspect.locator('.check-line');
    assert.equal(await checks.count(),4);
    for(const text of await checks.allTextContents())assert.match(text,/通过 1\/1/);
    await checks.last().scrollIntoViewIfNeeded();
    await shot('checks');
    console.log('PASS macos unittest and node passed again in isolation');
    await go('验收');
    await field('验收结论').selectOption('accept');
    await field('验收意见').fill('两种实现均得到 21，两套测试复验通过。');
    await choose('核对验收意见');await confirm();
    await wait('验收意见 · 通过');await checked('accept');
    await go('创建工作树');
    const scope=await modal.locator('.review-body').innerText();
    for(const [kind,name] of [['删除','obsolete.txt'],['修改','inventory.py'],['新增','inventory.js']]){
      assert.ok(scope.includes(kind+'　'+name));
    }
    await shot('confirm-tree');
    await checked('accept');
    console.log('PASS macos separate tree request, unpublished edits intact');
    await confirm();
    await inspect.getByText(/已写入独立工作树/).first().waitFor();
    await checked('apply');
    console.log('PASS macos one isolated tree, add edit delete, tests and original unchanged');
    await go('查看本轮任务');
    await wait('修复库存汇总并补齐两端实现');
    await go('查看差异');
    const diff=inspect.locator('.patch');
    await diff.waitFor();
    const patch=await diff.innerText();
    for(const value of ['inventory.py','obsolete.txt','return a+b'])assert.ok(patch.includes(value));
    await shot('diff');
    console.log('PASS macos run-linked diff without manual refresh');
    await go('查看本轮交付');
    await wait('验收意见 · 通过');
    await go('查看完整改动');
    await modal.locator('.owner-source').first().waitFor();
    assert.match(await modal.innerText(),/inventory\.js/);
    await shot('delivery');
    console.log('PASS macos untracked file linked to authorized delivery');
  }finally{await p.close()}
}
if(process.platform!=='darwin'||process.env.BASELINE_SRC)throw Error('A clean macOS candidate is required');
launch(exercise,'project_device.py').catch(e=>{console.error(e);process.exitCode=1});
