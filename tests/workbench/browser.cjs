// Shared headless harness. Only loopback traffic to the disposable fixture is allowed.
const fs = require('node:fs');
const path = require('node:path');
const {spawn} = require('node:child_process');
const {createInterface} = require('node:readline');
const {once} = require('node:events');
const assert = require('node:assert/strict');
const pw = require('playwright');
const sizes = [[260,620],[900,720],[1440,900]];
const repo = path.resolve(__dirname, '../..');
const epoch = Number(process.env.FIXTURE_AT || Math.floor(Date.now()/1000));
const engine = process.env.BROWSER || 'chromium';

async function launch(run, fixture='fixture.py', args=[String(epoch)]) {
  const src = process.env.BASELINE_SRC || path.join(repo,'src');
  const child = spawn(process.env.PYTHON || 'python3',['-B',path.join(__dirname,fixture),...args],{
    cwd:repo, env:{PATH:'/usr/bin:/bin:/usr/sbin:/sbin',PYTHONPATH:src,LANG:'en_US.UTF-8'},
    stdio:['pipe','pipe','inherit']
  });
  const lines = createInterface({input:child.stdout})[Symbol.asyncIterator]();
  let browser;
  const errors=[];
  try {
    const first = (await lines.next()).value;
    assert.ok(first,'Fixture did not start');
    const data = JSON.parse(first);
    browser = await pw[engine].launch({headless:true});
    async function page(width,height,opts={}) {
      const pg = await browser.newPage({viewport:{width,height},locale:'zh-CN',timezoneId:'Asia/Shanghai',
        colorScheme:'light',reducedMotion:'reduce',deviceScaleFactor:1,...opts});
      pg.setDefaultTimeout(8000);
      pg.on('pageerror',err=>{errors.push(err.message);console.error(err.message)});
      await pg.route('**/*',route=>{
        const url = new URL(route.request().url());
        if (url.origin!==data.url && url.origin!==data.other) {
          errors.push('Non-fixture request: '+url.origin);
          return route.abort();
        }
        return route.continue();
      });
      if (process.env.FIXTURE_AT) await pg.clock.setFixedTime(new Date(epoch*1000));
      return pg;
    }
    async function command(text){
      child.stdin.write(text+'\n');
      return (await lines.next()).value;
    }
    await run({...data,page,command,engine,version:browser.version()});
    assert.deepEqual(errors,[]);
  } finally {
    child.stdin.end();
    if (browser) await browser.close();
    if (child.exitCode===null && !child.signalCode) await once(child,'exit');
    assert.equal(child.exitCode,0,'Fixture did not exit cleanly');
  }
}

async function frames(p) {
  await p.evaluate(async()=>{await document.fonts.ready;await new Promise(ok=>requestAnimationFrame(()=>requestAnimationFrame(ok)))});
}
async function hud(p,data) {
  await p.goto(data.url+'/?desktop=1');
  await p.locator('#project option[value="*"]').waitFor({state:'attached'});
  await p.locator('#project').selectOption('*');
  await p.waitForFunction(n=>document.querySelectorAll('#feed > .msg,#feed > .peer-mixed').length===n,data.count);
  await p.waitForFunction(()=>document.querySelector('#channels')?.children.length>1);
  await frames(p);
  await p.locator('#feed').evaluate(e=>{e.scrollTop=0});
  await p.locator('#project').blur();
  await p.mouse.move(1,1);
  await frames(p);
}
module.exports={launch,frames,sizes,hud,assert,path,fs,repo};
