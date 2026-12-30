const {launch,frames,hud,assert,path,fs}=require('./browser.cjs');
const {audit}=require('./audit.cjs');
const {output}=require('./measure.cjs');

// Protect the local avatar path without ever checking a user's picture into Git.
async function checkAvatars(data) {
  const pg=await data.page(1440,900);
  try {
    const encoded=await pg.evaluate(()=>{
      // The centered square is green. Deterministic noisy margins push a real PNG
      // over 2 MiB and reveal whether non-square pictures are stretched.
      const c=document.createElement('canvas');
      c.width=1920; c.height=1024;
      const ctx=c.getContext('2d'),rgba=ctx.createImageData(c.width,c.height);
      let seed=17;
      for(let i=0;i<rgba.data.length;i+=4) {
        seed=(Math.imul(seed,1664525)+1013904223)>>>0;
        rgba.data[i]=seed>>>24; rgba.data[i+1]=seed>>>16&255;
        rgba.data[i+2]=seed>>>8&255; rgba.data[i+3]=255;
      }
      ctx.putImageData(rgba,0,0);
      ctx.fillStyle='#208040';ctx.fillRect(448,0,1024,1024);
      return c.toDataURL('image/png').split(',')[1];
    });
    const png=Buffer.from(encoded,'base64');
    assert.ok(png.length>2*1024*1024 && png.length<8*1024*1024);
    const badDimensions=Buffer.from(png.subarray(0,33));
    badDimensions.writeUInt32BE(65535,16);
    const hits=new Map();
    let restore=false;
    await pg.route(data.url+'/assets/**',route=>{
      const key=path.basename(new URL(route.request().url()).pathname,'.png');
      hits.set(key,(hits.get(key)||0)+1);
      const body=key==='agy'||(key==='codex' && restore) ? png :
        key==='cursor' ? badDimensions : null;
      return body ? route.fulfill({contentType:'image/png',body}) : route.fulfill({status:404});
    });
    await pg.addInitScript(()=>{
      const decode=window.createImageBitmap.bind(window);
      window.avatarDecodes=[];
      window.createImageBitmap=(blob,...opts)=>{
        window.avatarDecodes.push(blob.size);
        return decode(blob,...opts);
      };
    });
    await pg.goto(data.url+'/workbench');
    const pics=name=>pg.locator('#content .actor').filter({has:pg.locator('.actor-name[title="'+name+'"]')}).locator('.avatar');
    await pics('agy').first().locator('canvas').waitFor();
    await pg.waitForLoadState('networkidle');await frames(pg);
    const values=await pics('agy').evaluateAll(tiles=>tiles.map(tile=>{
      const c=tile.querySelector('canvas'),ctx=c.getContext('2d');
      return [c.width,c.height,...ctx.getImageData(5,32,1,1).data];
    }));
    assert.ok(values.length>1);
    for(const row of values)assert.deepEqual(row,[64,64,32,128,64,255]);
    for(const name of ['cursor-cli','codex'])assert.ok((await pics(name).first().innerText()).trim());
    assert.deepEqual(await pg.evaluate(()=>window.avatarDecodes),[png.length]);
    await pg.locator('[data-key="mode:board"]').click();
    await pics('agy').first().locator('canvas').waitFor();
    await pg.locator('[data-key="mode:list"]').click();
    await pics('agy').first().locator('canvas').waitFor();
    assert.equal(hits.get('codex'),1);
    assert.equal(hits.get('cursor'),1);
    restore=true;
    await pg.locator('#refresh').click();
    await pics('codex').first().locator('canvas').waitFor();
    assert.equal(hits.get('agy'),1);
    assert.equal(hits.get('codex'),2);
    assert.deepEqual(await pg.evaluate(()=>window.avatarDecodes),[png.length,png.length]);
  } finally {await pg.close()}
}

async function check(data) {
  const out=output(),report={dataset:data.dataset,engine:data.engine,browser:data.version,tests:[],audit:[],elapsed:{}};
  const persist=()=>fs.writeFileSync(out('interaction.json'),JSON.stringify(report,null,2));
  const pass=t=>{console.log('PASS',t);report.tests.push(t);persist()};
  const measure=(p,name)=>audit(p,name,{persist:item=>{report.audit.push(item);persist()}});
  const p=await data.page(1440,900);
  const find=sel=>p.locator(sel);
  const click=async sel=>{await find(sel).first().click();await frames(p)};
  const input=async (sel,text)=>{await find(sel).fill(text);await frames(p)};
  const area=async (w,h)=>{await p.setViewportSize({width:w,height:h});await frames(p)};
  const rows='.tasks-table button.tr';
  const allKeys=sel=>find(sel).evaluateAll(all=>all.map(b=>b.dataset.task||b.dataset.tree).sort());
  const inspect=async text=>{
    await p.waitForFunction(text=>document.querySelector('#inspector')?.getAttribute('aria-busy')==='false' &&
        document.querySelector('#detail-heading')?.textContent.includes(text),text);
    await frames(p);
  };
  const task=(id)=>'[data-task*="editor-call-'+String(id).padStart(4,'0')+':"]';
  const byKey=x=>'[data-key="'+x+'"]';
  const mode=id=>click(byKey('mode:'+id));
  const key=async x=>{await p.keyboard.press(x);await frames(p)};
  const waitScan=async()=>p.waitForFunction(()=>document.querySelectorAll('#content [title^="collab/"]').length>0);
  const sameTask=async id=>assert.ok((await find('#detail-heading').innerText()).includes(id));
  const dialogClose=async()=>key('Escape');
  const save=async name=>p.screenshot({path:out(name+'.png'),scale:'css'});
  const start=performance.now();
  try{
    const calls=[];
    p.on('request',r=>{if (r.method()!=='GET') calls.push(r.method())});
    await p.goto(data.url+'/workbench');
    await find(rows).first().waitFor();
    report.elapsed.firstList=Math.round(performance.now()-start);
    await waitScan();
    report.elapsed.firstTreeIndex=Math.round(performance.now()-start);
    await measure(p,'列表');
    const ids=await allKeys(rows);
    assert.equal(ids.length,17);assert.equal(new Set(ids).size,17);
    assert.equal(await find('.tasks-table .tr[aria-label*="已结束"][aria-label*="未验证"]').count(),4);
    await click(task(11));await inspect('对齐搜索结果');
    await measure(p,'任务详情');
    const verifyIds=async()=>{
      const nodes=await find('.tasks-table .tr .device-tag').evaluateAll(tags=>tags.map(tag=>{
        const a=tag.getBoundingClientRect(),b=tag.closest('.actor').getBoundingClientRect();
        const line=tag.closest('.device-line');
        return {id:tag.textContent.trim().slice(-8),fits:a.x>=b.x-1&&a.right<=b.right+1&&
          line.scrollWidth<=line.clientWidth+1&&tag.scrollWidth<=tag.clientWidth+1};
      }));
      assert.equal(nodes.filter(n=>n.fits&&/^(22222222|33333333)$/.test(n.id)).length,2,JSON.stringify(nodes));
    };
    await verifyIds();
    assert.equal(await find('.outline-row.task.selected').count(),1);
    await click('#evidence summary');
    assert.ok((await find('#evidence').innerText()).includes('执行回执'));
    await click('#output summary');
    assert.ok((await find('#output').innerText()).includes('run_00001101'));
    await click(byKey('detail:diff'));
    await inspect('collab/call0011-00001101');
    assert.ok((await find('.patch').innerText()).includes('text.lower()'));
    await measure(p,'本轮差异');
    await click(byKey('detail:back'));await inspect('对齐搜索结果');
    await dialogClose();
    pass('本轮输出、证据、工作树、差异与返回均绑定 0011 / 00001101');
    await click(task(6));await inspect('撤销');
    await click(byKey('round:run_00000601'));
    await p.waitForFunction(()=>document.querySelector('#inspector .splits').textContent.includes('超时'));
    assert.equal(await find('#inspector .branch-name').count(),0);
    await click('#output summary');
    assert.ok((await find('#output').innerText()).includes('run_00000601'));
    await click(byKey('detail:diff'));await inspect('00000601');await dialogClose();
    await key('/');assert.ok(await find('#search').evaluate(n=>n===document.activeElement));
    await input('#search','run_00000601');
    assert.equal(await find(rows).count(),1);
    for(const [view,sel] of [['list',rows],['board','.ticket'],['graph','.dep-line > .dep-node']]){
      await mode(view);
      const hit=find(sel);
      assert.match(await hit.innerText(),/超时/);
      assert.doesNotMatch(await hit.innerText(),/已结束|待查收/);
      if(view!=='graph') assert.match(await hit.innerText(),/已查收/);
      assert.match(await hit.getAttribute('aria-label'),/超时，已查收/);
      await find('#state').selectOption('error');assert.equal(await hit.count(),1);
      await find('#state').selectOption('');await frames(p);
    }
    await mode('list');
    await click(rows);await inspect('撤销');
    assert.ok((await find('.splits').innerText()).includes('超时'));
    await dialogClose();
    await input('#search','');
    await input('#search','codex');
    assert.match(await find('.tasks-table').innerText(),/由 codex 发起/);
    await click(byKey('only-agent'));assert.equal(await find(rows).count(),3);
    await click('#clear');
    pass('搜索旧轮时，三视图、状态过滤和详情一致。区分发起人和执行者');
    const cold=await data.page(260,620);
    try{
      let ready=false;
      await cold.route('**/api/workbench/snapshot*',async route=>{
        const response=await route.fetch(),json=await response.json();
        if(!ready) Object.assign(json,{trees:[],pending:true,scanned_at:0});
        await route.fulfill({response,json});
      });
      await cold.goto(data.url+'/workbench');
      await cold.locator(task(11)).first().click();
      await cold.getByText('正在核对分支和差异…').waitFor();
      await cold.locator('#output summary').click();
      await cold.locator(byKey('detail:compose')).focus();ready=true;
      await cold.locator(byKey('detail:diff')).waitFor();
      assert.ok(await cold.locator('#output').evaluate(n=>n.open));
      assert.ok(await cold.locator(byKey('detail:compose')).evaluate(n=>n===document.activeElement));
      await cold.locator(byKey('detail:diff')).click();
      await cold.locator('.patch').getByText(/text.lower/).first().waitFor();
    }finally{await cold.close()}
    pass('扫描先于或晚于任务详情返回，都能从原地查看本轮差异，保留焦点和已打开的输出');
    await mode('board');await measure(p,'看板');
    assert.deepEqual(await allKeys('.ticket'),ids);
    await click(task(10));await inspect('切换文档');await dialogClose();
    await mode('graph');await measure(p,'依赖');
    assert.deepEqual(await allKeys('.dep-line > .dep-node'),ids);
    const dep=find('.dep-line').filter({hasText:'验证大文档首屏延迟'});
    assert.equal(await dep.locator('.dep-stack button').count(),2);
    await dep.locator('.dep-stack button').first().click();await inspect('对齐搜索结果');await dialogClose();
    await mode('list');
    pass('实际点击看板与依赖节点，三视图 17 个主键一致');
    await find('#agent').selectOption('codex');assert.equal(await find(rows).count(),3);
    await find('#project').selectOption(data.docs);assert.equal(await find(rows).count(),0);
    await click('#clear');assert.equal(await find(rows).count(),17);
    await find('#device').selectOption('node_'+'3'.repeat(32));
    assert.equal(await find(rows).count(),1);
    assert.ok((await find(rows).innerText()).includes('离线'));
    await save('offline');
    await find('#device').selectOption('node_'+'2'.repeat(32));
    assert.equal(await find(rows).count(),1);
    assert.ok((await find(rows).innerText()).includes('在线'));
    await click('#clear');await find('#state').selectOption('blocked');
    assert.equal(await find(rows).count(),2);
    await click('#clear');
    pass('项目、执行者、同名在线和离线设备、状态与空结果');
    await click('[data-view=trees]');
    await measure(p,'工作树表格');
    const trees=await allKeys('.tree-table button.tr');assert.equal(trees.length,8);
    await click('.tree-table button[aria-label*="缺失"]');await inspect('call0004');
    assert.ok((await find('.detail-body').innerText()).includes('消失'));
    assert.equal(await find('#inspector .patch').count(),0);
    await dialogClose();await mode('map');
    assert.deepEqual(await allKeys('.branch-route'),trees);
    await measure(p,'工作树关系图');
    await click('.branch-route[aria-label*="00000602"]');await inspect('00000602');
    await click('.detail-body .info-link');await inspect('撤销');
    assert.equal(await find('.round-link[aria-current]').getAttribute('data-key'),'round:run_00000602');
    await dialogClose();
    await input('#search','fallback-for');assert.equal(await find('.branch-route').count(),1);
    await click('.branch-route');await inspect('legacy-encoding');
    const externalPath=await find('#inspector .facts').innerText();
    assert.ok(externalPath.includes('外部')||externalPath.includes('未关联'));
    await dialogClose();await click('[data-view=tasks]');
    pass('8 个工作树身份一致，缺失目录明确阻断，外部树、复跑与反向跳转准确');

    await area(900,720);
    await verifyIds();
    await find(task(10)).focus();await key('Enter');await inspect('切换文档');
    assert.equal(await find('#inspector').getAttribute('role'),'dialog');
    await key('Shift+Tab');assert.ok(await find('#inspector').evaluate(el=>el.contains(document.activeElement)));
    await dialogClose();assert.ok(await find(task(10)).evaluate(el=>el===document.activeElement));
    await click('#show-side');await find('.outline-row.project .node').first().focus();
    await key('ArrowDown');assert.ok(await find('#hierarchy').evaluate(el=>el.contains(document.activeElement)));
    await key('Escape');assert.ok(await find('#show-side').evaluate(el=>el===document.activeElement));
    pass('键盘打开、侧栏方向键、窄屏焦点封闭和 Esc 焦点归还');
    for(const [w,h] of [[260,620],[280,500],[320,560],[390,600],[620,580],[700,660],[768,720],[900,720],[1050,740],[1280,800],[1440,900]]){
      await area(w,h);await measure(p,'窗口 '+w);
      if([260,900].includes(w)){
        await click(task(11));await inspect('对齐搜索');
        await measure(p,'窄窗详情 '+w);await dialogClose();
        await mode('board');await measure(p,'窄窗看板 '+w);
        if(w===900){
          const lanes=await find('.lane-head').evaluateAll(list=>list.map(el=>{
            const {left,right}=el.getBoundingClientRect();
            return left>=0&&right<=innerWidth;
          }));
          assert.deepEqual(lanes,[true,true,true,true,true]);
          assert.ok(await find('.ticket-context').getByText('另一端离线，等待同步',{exact:true}).first().isVisible());
        }
        await mode('graph');await measure(p,'窄窗依赖 '+w);
        await mode('list');
        await click('#show-side');await click('[data-view=trees]');
        await mode('list');await measure(p,'窄窗工作树 '+w);
        if(w===260)assert.ok(await find('.file-totals span').evaluateAll(tags=>tags.length>0&&
            tags.every(tag=>tag.getBoundingClientRect().height<=19)));
        await mode('map');await measure(p,'窄窗关系图 '+w);
        await click('#show-side');await click('[data-view=tasks]');
      }
    }
    pass('并排详情与中窗可区分同名设备，看板五列可见，窄窗工作树计数不拆字');
    pass('11 个视口、正文对比度、表头列对齐、控件命名与减少动效');
    const state=()=>p.evaluate(()=>({
      key:document.activeElement?.dataset.key,top:document.querySelector('#content').scrollTop,
      focus:document.activeElement?.getBoundingClientRect().top,
    }));
    await area(900,550);
    await find('#content').evaluate(n=>n.scrollTop=400);
    await find(rows).nth(10).focus();
    const before=await state();
    assert.ok(before.top>0);
    assert.equal(await data.command('arrive'),'arrived');
    await p.waitForTimeout(480);
    await p.evaluate(()=>document.querySelector('#refresh').click());
    await p.waitForFunction(()=>document.querySelectorAll('.tasks-table button.tr').length===18);
    const after=await state();
    assert.equal(before.key,after.key);
    assert.ok(Math.abs(before.focus-after.focus)<2,JSON.stringify([before,after]));
    report.scroll={before,after};assert.deepEqual(calls,[]);
    pass('真实新单到达时保持阅读位置和原焦点，只读路径无 POST');
    const page=await data.page(430,620);
    try {
      await hud(page,{...data,count:18});
      const next=page.waitForEvent('popup');
      await page.locator('[data-workbench=trees]').click();
      const tab=await next;await tab.locator('.tree-table button.tr').first().waitFor({timeout:8000});
      assert.equal(new URL(tab.url()).searchParams.get('view'),'trees');
      await tab.close();
      await page.locator('#channels [data-channel=codex]').click();
      const composer=page.getByRole('button',{name:'给本机 codex 发消息'});
      assert.ok(await composer.isVisible());
      await page.keyboard.press('Escape');
      await page.evaluate(()=>window.__collabSetCollapsed(true));
      assert.ok(await page.locator('#scope-row').isHidden());
    }finally{await page.close()}
    pass('浮层独立窗口、头像联系人入口和折叠隔离');
    await checkAvatars(data);
    pass('大头像居中缩略、跨视图复用、异常尺寸回退与手动重试');
  }catch(e){
    await save('failure');
    console.error((await p.locator('body').innerText()).slice(-320));
    throw e;
  }finally{
    persist();await p.close();
  }
}
launch(check).catch(e=>{console.error(e);process.exitCode=1});
