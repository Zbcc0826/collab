// Actual 50-row cursor API, including out-of-view transitions during polling.
const {launch,frames,assert,fs}=require('./browser.cjs');
const {output}=require('./measure.cjs');
const out=output();
async function pagination(data){
  const page=await data.page(1440,900);
  const checks=[];
  const pass=name=>{checks.push(name);if(require.main===module)console.log('PASS',name)};
  const command=async op=>{
    const report=JSON.parse(await data.command(op));
    assert.deepEqual(report.errors,[]);
    return report;
  };
  const rows=page.locator('button.mail-row');
  const old=rows.filter({hasText:'待中止的旧任务'});
  const note=rows.filter({hasText:'待读的旧留言'});
  const refresh=()=>page.locator('#refresh').click();
  const count=n=>page.waitForFunction(n=>document.querySelectorAll('button.mail-row').length===n,n);
  async function position(){
    // Read the live row and its box in one browser turn, after the last
    // response. An earlier handle can be detached by a real status change.
    await page.locator('#refresh[aria-busy=true]').waitFor({state:'detached'});
    await frames(page);
    const bounds=await page.evaluate(()=>{
      const row=Array.from(document.querySelectorAll('button.mail-row'))
        .find(n=>n.querySelector('.task-title')?.textContent==='待中止的旧任务');
      return row?.getBoundingClientRect().toJSON();
    });
    assert.ok(bounds&&bounds.height>0&&bounds.width>0&&bounds.bottom>0&&bounds.y<900);
    return bounds.y;
  }
  const more=()=>page.getByRole('button',{name:'载入更早的消息'});
  try {
    await command('page-start');
    await page.goto(data.url+'/workbench?view=tasks&project=default');
    await page.locator('#refreshed').getByText(/上次刷新/).waitFor({state:'attached'});
    await page.locator('[data-view=messages]').click();
    await more().waitFor();await count(50);
    assert.equal(await old.count(),0);
    await more().click();await count(52);
    assert.match(await old.innerText(),/执行中|等待执行/);
    assert.match(await note.innerText(),/待明确读取/);
    pass('首批 50 条，载入旧记录共 52 条');
    await old.scrollIntoViewIfNeeded();
    const before=await position();
    await command('page-update');
    await refresh();
    await old.getByText('已中止',{exact:true}).waitFor();
    await note.getByText('已读取',{exact:true}).waitFor();
    assert.ok(Math.abs(await position()-before)<2);
    const preserved=await old.elementHandle();
    const second=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/workbench/messages'&&
      r.request().postDataJSON().before!==null);
    await refresh();await second;
    assert.ok(Math.abs(await position()-before)<2);
    assert.equal(await preserved.evaluate(n=>n.isConnected),true,'unchanged poll replaced the row');
    await preserved.dispose();
    if(!await page.locator('#state').isVisible())await page.locator('#filter-button').click();
    await page.locator('#state').selectOption('open');
    await count(0);
    await page.locator('#state').selectOption('');
    await count(52);
    pass('第二页取消和已读同步，筛选剔除结束项，位置保持');
    const report=await command('page-burst');
    assert.equal(report.calls.length,1);
    await refresh();
    await page.locator('#count').filter({hasText:/^105$/}).waitFor({state:'attached'});
    const showAll=page.getByRole('button',{name:'显示更多消息'});
    if(await showAll.isVisible())await showAll.click();
    await count(105);
    const ids=await rows.evaluateAll(list=>list.map(n=>n.dataset.mail));
    assert.equal(new Set(ids).size,105);
    assert.match(await rows.first().innerText(),/分页留言 105/);
    assert.match(await rows.last().innerText(),/待中止的旧任务/);
    const opened=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/workbench/message');
    await note.click();
    const {message}=await (await opened).json();
    assert.equal(message.seen,data.now);
    assert.equal(message.delivered,data.now);
    await page.locator('#inspector').getByText('已读取',{exact:true}).first().waitFor();
    await frames(page);
    await page.screenshot({path:out('older-message.png'),scale:'css'});
    pass('轮询间新增 53 条无断档，旧留言仍能打开且详情一致');
    fs.writeFileSync(out('pagination.json'),JSON.stringify({engine:data.engine,version:data.version,checks},null,2));
  } catch(error){
    await page.screenshot({path:out('failure.png'),scale:'css'}).catch(()=>{});
    throw error;
  } finally { await page.close() }
}
module.exports={pagination};
if(require.main===module)launch(pagination,'owner_fixture.py').catch(e=>{console.error(e);process.exitCode=1});
