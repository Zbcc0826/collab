// macOS only. Drives the browser to request the two real system prompts.
// There is no automation of the native dialog or the user's authentication.
const {launch,frames,assert}=require('./browser.cjs');
const {output}=require('./measure.cjs');
const out=output();
async function verify(data){
  const p=await data.page(900,720);
  const panel=p.locator('#letter[open]');
  const press=async name=>panel.getByRole('button',{name,exact:true}).click();
  const shot=async name=>{await frames(p);await p.screenshot({path:out(name+'.png'),scale:'css',animations:'disabled'})};
  const report=async (cmd='report')=>JSON.parse(await data.command(cmd));
  const preview=async()=>{
    await press('发送留言');
    const lines=panel.locator('.review-body');
    await lines.waitFor();
    const content=await lines.innerText();
    for(const name of ['本机','codex','不消耗模型额度',data.project,data.title,data.body])assert.ok(content.includes(name));
  };
  try{
    console.log('macOS',data.engine,data.version,'helper SHA256',data.helper);
    await p.goto(data.url+'/workbench?view=messages&project=default&agent=codex');
    await panel.locator('[data-mode=note]:enabled').waitFor();
    await panel.getByLabel('标题',{exact:true}).fill(data.title);
    await panel.getByLabel('正文',{exact:true}).fill(data.body);
    await preview();
    await shot('macos-approval-900');
    if(process.env.DRY_REVIEW==='1'){
      console.log('Review only. No native request.');
      return;
    }
    console.log('STEP 1/2 请拒绝这条临时留言。');
    await press('核对并验证');
    const issue=panel.locator('.letter-error:not([hidden])');
    await Promise.race([issue.waitFor({timeout:315000}),
      panel.waitFor({state:'hidden',timeout:315000}).then(async()=>{
        throw Error('Expected denial, stopped after the first prompt. '+JSON.stringify(await report()))
      })]);
    assert.match(await issue.innerText(),/已拒绝/);
    assert.deepEqual(await report(),{decisions:['denied'],receipts:0,request:null,launches:0});
    assert.equal(await panel.getByLabel('正文',{exact:true}).inputValue(),data.body);
    await shot('macos-denied-900');
    console.log('PASS 拒绝后无投递');
    await p.waitForTimeout(800);
    await preview();
    console.log('STEP 2/2 请核对同一条留言，确认后亲自验证身份。');
    await press('核对并验证');
    await Promise.race([panel.waitFor({state:'hidden',timeout:315000}),
      issue.waitFor({timeout:315000}).then(async()=>{throw Error(await issue.innerText())})]);
    await p.locator('#inspector').getByText('待明确读取',{exact:true}).first().waitFor({timeout:15000});
    await shot('macos-unread-900');
    const observed=await report('read');
    assert.deepEqual(observed.decisions,['denied','approved']);
    assert.equal(observed.receipts,1);assert.equal(observed.launches,0);
    console.log('PASS 核对并验证');
    await p.locator('#inspector').getByText('已读取',{exact:true}).first().waitFor({timeout:17000});
    await shot('macos-message-900');
    assert.deepEqual(await report(),observed);
    console.log('PASS 发送留言');
    console.log('Unique request',observed.request,'delivered once, other reader blocked, model launches 0');
  }finally{await p.close()}
}
if(process.platform!=='darwin'||process.env.BASELINE_SRC)throw Error('A clean macOS candidate is required');
launch(verify,'human_note.py').catch(e=>{console.error(e);process.exitCode=1});
