// Take an unmodified 1x view first. The second screenshot adds guides derived from live DOM edges.
const {launch,frames,sizes,hud,assert,path,fs} = require('./browser.cjs');
const legacy = {
  frame:'#feed', toolbar:'#chanbar', project:'#project', row:'#feed > .msg', main:'#feed > .msg .mc',
  title:'#feed > .msg .m-title', meta:'#feed > .msg .m-from', time:'#feed > .msg .m-time',
  action:'#feed > .msg .cbtn', footer:'#footer',
};
async function measure(page,selectors,prefix,{columns=[],guides=['frame','row','main','title','time']}={}) {
  await frames(page);
  await page.screenshot({path:prefix+'.png',scale:'css',animations:'disabled'});
  const report = await page.evaluate(({selectors,columns,guides})=>{
    const n=x=>Math.round(x*100)/100;
    function item(el) {
      const box=el.getBoundingClientRect(),cs=getComputedStyle(el);
      let baseline;
      if(el.childElementCount===0 && el.textContent.trim() && !cs.display.includes('flex') && el.tagName!=='BUTTON') {
        const probe=document.createElement('span');
        probe.style.cssText='display:inline-block;vertical-align:baseline;padding:0;margin:0;width:0;height:0;border:0';
        el.prepend(probe);
        const tmp=probe.getBoundingClientRect(),r=el.getBoundingClientRect();
        if(tmp.height===0&&Math.abs(box.height-r.height)<.1&&Math.abs(box.top-r.top)<.1&&tmp.top>box.top)
          baseline=n(tmp.top);
        probe.remove();
      }
      return {x:n(box.left),y:n(box.top),w:n(box.width),h:n(box.height),right:n(box.right),bottom:n(box.bottom),
        font:cs.fontSize,weight:cs.fontWeight,line:cs.lineHeight,tracking:cs.letterSpacing,color:cs.color,
        padding:cs.padding,gap:cs.gap,radius:cs.borderRadius,baseline};
    }
    const values={};
    for(const [key,selector] of Object.entries(selectors)) {
      values[key]=[...document.querySelectorAll(selector)].filter(x=>x.getBoundingClientRect().height).slice(0,4).map(item);
    }
    const body=document.documentElement;
    const measured={width:innerWidth,height:innerHeight,dpr:devicePixelRatio,rootWidth:body.scrollWidth,
      scrollTop:document.querySelector(selectors.frame)?.scrollTop,values,
      timing:performance.getEntriesByType('navigation').map(n=>({load:n.loadEventEnd,dom:n.domContentLoadedEventEnd}))};
    const ns='http://www.w3.org/2000/svg';
    const svg=document.createElementNS(ns,'svg');
    svg.id='qa-measurements';
    svg.style.cssText='position:fixed;inset:0;pointer-events:none;z-index:2147483647;width:100vw;height:100vh';
    function draw(tag,attrs,content=''){
      const el=document.createElementNS(ns,tag);
      for(const [k,v] of Object.entries(attrs)) el.setAttribute(k,v);
      el.textContent=content;svg.append(el);
    }
    const ink='#00668f',mark='#a43319',text='#fff',base='#9d267c';
    function rect(x,y,w,h,c) {draw('rect',{x,y,width:w,height:h,fill:c});}
    function line(x1,y1,x2,y2,stroke=ink,dash='4,3') {
      draw('line',{x1:n(x1)+.5,y1:n(y1)+.5,x2:n(x2)+.5,y2:n(y2)+.5,stroke,'stroke-width':1,'stroke-dasharray':dash});
    }
    function label(x,y,content,color=ink) {
      const w=content.length*6.6+8;
      x=Math.max(1,Math.min(innerWidth-w-1,Math.round(x)));y=Math.min(innerHeight-17,Math.max(1,Math.round(y)));
      rect(x,y,w,16,color);
      draw('text',{x:x+4,y:y+12,fill:text,'font-size':11,'font-family':'Menlo,monospace'},content);
    }
    let ordinal=0;
    const seen=[];
    for(const name of [...guides,...columns]){
      const v=values[name]?.[0];if(!v||v.y>innerHeight||v.x>innerWidth)continue;
      if(seen.every(x=>Math.abs(v.x-x)>2)){
        line(v.x,0,v.x,innerHeight);seen.push(v.x);
        label(v.x,4+(ordinal++%4)*17,'x '+v.x);
      }
    }
    const row=values.row[0],next=values.row[1],title=values.title[0],frame=values.frame[0];
    if (frame) {
      line(frame.x,frame.y,frame.right,frame.y);
      line(frame.right-1,0,frame.right-1,innerHeight);
      label(frame.right-94,frame.y-18,'width '+frame.w);
    }
    if(row) {
      line(row.x,row.y,row.right,row.y,mark);
      line(row.x,row.bottom,row.right,row.bottom,mark);
      line(row.right-3,row.y,row.right-3,row.bottom,mark,'none');
      label(row.right-70,row.y+row.h*.48,'row '+row.h,mark);
      if(next) {
        line(row.x,next.y,row.right,next.y,mark);
        label(row.x+8,row.bottom-2,'gap '+n(next.y-row.bottom),mark);
      }
    }
    if(title) {
      line(title.x,title.y,title.right,title.y,base);
      line(title.x,title.bottom,title.right,title.bottom,base);
      if(title.baseline) line(title.x,title.baseline,title.right,title.baseline,base,'none');
      const txt=title.font+'/'+title.line+(title.baseline?'  base '+title.baseline:'');
      label(title.x+4,title.y-17,txt,base);
    }
    (document.querySelector('dialog[open]')||document.body).append(svg);
    return measured;
  },{selectors,columns,guides});
  await page.screenshot({path:prefix+'-guides.png',scale:'css',animations:'disabled'});
  await page.locator('#qa-measurements').evaluate(n=>n.remove());
  return report;
}
function output(directory=process.argv[2]){
  const folder=path.resolve(directory);
  fs.mkdirSync(folder,{recursive:true});
  return name=>path.join(folder,name);
}
async function capture(data) {
  const out=output();
  const shots={dataset:data.dataset,now:data.now,count:data.count,engine:data.engine,version:data.version,views:[]};
  for(const [width,height] of sizes) {
    const pg=await data.page(width,height);
    try {
      await hud(pg,data);
      const view=await measure(pg,legacy,out('hud-'+width));
      assert.equal(view.scrollTop,0);assert.equal(view.dpr,1);
      shots.views.push(view);
      console.log(width,view.values.row[0],view.values.title[0]);
    }catch(e){
      console.error(await pg.locator('body').innerText().then(s=>s.slice(0,400)));
      throw e;
    }finally{await pg.close()}
  }
  fs.writeFileSync(out('hud.json'),JSON.stringify(shots,null,2));
}
if (require.main===module) launch(capture).catch(e=>{console.error(e);process.exitCode=1});
module.exports={measure,output};
