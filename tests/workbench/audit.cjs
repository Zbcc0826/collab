// Computed text colours and geometry at the actual rendered sizes. No style writes.
const {assert,frames}=require('./browser.cjs');
async function audit(page,view,opts={}){
  await frames(page);
  const result=await page.evaluate(view=>{
    const round=n=>Math.round(n*100)/100;
    function rgb(css) {
      const channel=css.match(/[\d.]+/g);
      return channel?channel.map(Number):[];
    }
    function over(top,bottom){
      const a=top[3]??1;
      return bottom.map((b,i)=>a*top[i]+(1-a)*b);
    }
    const light=c=>c.slice(0,3).reduce((s,v,i)=>{
      const v1=v/255;
      return s+[.2126,.7152,.0722][i]*(v1<=.04045?v1/12.92:Math.pow((v1+.055)/1.055,2.4));
    },0);
    function contrast(a,b) {
      const f=light(a),g=light(b);
      return (Math.max(f,g)+.05)/(Math.min(f,g)+.05);
    }
    const styles=new Map(),bg=new Map();
    const style=e=>{if(!styles.has(e)) styles.set(e,getComputedStyle(e));return styles.get(e)};
    function surface(e) {
      if(!e) return [255,255,255];
      if(!bg.has(e)) bg.set(e,over(rgb(style(e).backgroundColor),surface(e.parentElement)));
      return bg.get(e);
    }
    const result={view,width:innerWidth,height:innerHeight,rows:[],textSamples:0,contrast:{},issues:[],hoverControls:0,
                  overflow:[],animated:[],fontSamples:{},layout:{},reduced:matchMedia('(prefers-reduced-motion: reduce)').matches};
    const id=e=>(e.id?'#'+e.id:e.tagName+'.'+String(e.className).replaceAll(' ','.')).slice(0,90);
    function checkText(e,cs){
      const b=surface(e),f=over(rgb(cs.color),b);
      const ratio=contrast(f,b),key=f.map(Math.round).join(',')+' on '+b.map(Math.round).join(',');
      const large=parseFloat(cs.fontSize)>=(parseFloat(cs.fontWeight)>=700?18.67:24);
      result.textSamples++;
      result.contrast[key]=round(ratio);
      if(ratio<(large?3:4.5))result.issues.push([id(e),key,round(ratio)]);
      result.fontSamples[[cs.fontSize,cs.lineHeight,cs.fontWeight].join('/')]=id(e);
    }
    for(const e of document.querySelectorAll('body *')){
      if(e instanceof SVGElement||!e.getClientRects().length||e.closest('[hidden]')) continue;
      const r=e.getBoundingClientRect(),cs=style(e);
      if(!r.width||!r.height||cs.visibility==='hidden'||cs.opacity==='0')continue;
      if([...e.childNodes].some(n=>n.nodeType===3&&n.textContent.trim())||e.matches('select,textarea,input'))checkText(e,cs);
      if(e.matches('button,input,select,summary')) {
        result.hoverControls++;
        if(!e.getAttribute('aria-label')&&!e.textContent.trim()&&!e.closest('label')&&!e.getAttribute('aria-labelledby'))
          result.issues.push(['缺少名称',id(e)]);
      }
      if(e.matches('#app,#workspace,#head,#sidebar,#stage,.tr,button.tr,.branch-route,.dep-line,.detail-body,#controls,#filters,.detail-top,.detail-actions,.detail-body section,.ticket,.board,.branch-name,.outline-row,.round-link,#inspector,dialog,.letter-body,.letter-foot,.mail-row,.mail-modes,.file-form,.destinations,.mail-field,.receipt-log')
        &&e.scrollWidth>e.clientWidth+1 && !e.matches('.ell,.board')) result.overflow.push([id(e),e.scrollWidth,e.clientWidth]);
      if(result.reduced&&(cs.animationName!=='none'||parseFloat(cs.transitionDuration)>0))result.animated.push(id(e));
    }
    const row=document.querySelector('.table button.tr');
    if(row){
      const head=document.querySelector('.thead');
      const rect=n=>n.getBoundingClientRect(), left=n=>rect(n).left;
      const heading=document.querySelector('h1');
      const css=style(row);
      const displayed=[...head.children].map((n,i)=>[n,row.children[i]]).filter(([n])=>rect(n).width&&n.textContent);
      const deltas=displayed.map(([a,b])=>{
        const diff=style(a).textAlign==='right'?rect(a).right-rect(b).right:left(a)-left(b);
        return [a.innerText,round(diff)];
      });
      result.layout={rowHeight:round(rect(row).height),cols:css.gridTemplateColumns,columnGap:css.columnGap,
        titleOffset:round(left(row.firstElementChild)-left(heading)),headerAlignment:deltas};
    }
    result.rootWidth=document.documentElement.scrollWidth;
    result.minRatio=Math.min(...Object.values(result.contrast));
    return result;
  },view);
  if(opts.persist)opts.persist(result);
  assert.equal(result.rootWidth,result.width,'page overflow '+view);
  assert.equal(result.overflow.length,0,JSON.stringify(result.overflow.slice(0,6))+' '+view+' '+result.width);
  assert.equal(result.issues.length,0,JSON.stringify(result.issues.slice(0,6))+' '+view);
  assert.deepEqual(result.animated,[],'reduced motion '+view);
  if(result.layout.headerAlignment)
    assert.ok(result.layout.headerAlignment.every(([,x])=>Math.abs(x)<1.1),JSON.stringify(result.layout));
  assert.ok(result.textSamples>5);
  return result;
}
module.exports={audit};
