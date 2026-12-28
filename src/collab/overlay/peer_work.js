// Editors and evidence for the two user-facing workflows. Imported only by the peer panel.
export function workUI({el,button,field,choices,note,row,sizeLabel,frameTable,frameViewer,watchedDeliveries}) {
  const shotName=s=>s==='camera'?'镜头平移':'主体横移';
  function textBlock(title,text,open=false) {
    const box=el('details','peer-block');
    box.open=open;
    box.append(el('summary','peer-summary',title),el('pre','peer-answer',text));
    return box;
  }
  function describeTask(task) {
    const box=el('div','peer-task-desc');
    box.append(el('h4','','任务'),el('p','',task.prompt),el('h4','','验收条件'),el('p','',task.criteria));
    for (const [name,text] of Object.entries(task.files)) {
      const size=sizeLabel(new TextEncoder().encode(text).length);
      box.append(textBlock(name+' · '+size,text));
    }
    box.append(note('交付文件 · '+task.filename));
    return box;
  }
  function timeline(item) {
    return shotName(item.shot)+' · '+item.start_x+' → '+item.end_x+' px';
  }
  function describeVideo(item) {
    const box=el('div','peer-task-desc');
    box.append(el('strong','',timeline(item.timeline||item)),note('5 秒 · 1280 × 720 · 24 fps · 静音'),
      note('CPU 合成，前后各停留 12 帧，中间横移 96 帧。'));
    return box;
  }
  function editor(prior) {
    const task=el('div','scene-sheet'), video=el('div','scene-sheet');
    const prompt=field(task,'任务说明',el('textarea'));
    prompt.id='peer-prompt'; prompt.maxLength=8000; prompt.rows=3;
    prompt.placeholder='例如，按 SKU 汇总表格，修正库存文件';
    const criteria=field(task,'验收条件',el('textarea'));
    criteria.id='peer-criteria'; criteria.maxLength=2000; criteria.rows=2;
    criteria.placeholder='列出要核对的字段、格式或结果';
    const name=field(task,'交付文件名',el('input'));
    name.id='peer-filename'; name.maxLength=64; name.value='result.md';
    const attachment=field(task,'输入文件（可选）',el('input'));
    attachment.type='file'; attachment.multiple=true; attachment.id='peer-attachments';
    const files=new Map(), list=el('div','peer-inputs'), alert=el('p','scene-warn');
    alert.setAttribute('role','alert');
    let loading=false;
    function refresh() {
      list.replaceChildren();
      for (const [filename,content] of files) {
        const drop=button('移除',()=>{files.delete(filename); refresh();});
        drop.setAttribute('aria-label','移除 '+filename);
        list.append(row(textBlock(filename,content),drop));
      }
    }
    if (prior) {
      prompt.value=prior.task.prompt+'\n\n修改意见\n'+prior.review.comment;
      criteria.value=prior.task.criteria;
      name.value=prior.task.filename;
      Object.entries(prior.task.files).forEach(([k,v])=>files.set(k,v));
      const output=prior.files[name.value];
      if (output && (files.has(name.value)||files.size<8)) {
        files.set(name.value,output);
        task.prepend(note('已带入上轮交付和修改意见。可移除、更换文件再派单。'));
      } else task.prepend(note('已保留原始输入和修改意见。本轮未附上次交付，请核对后再发送。'));
      refresh();
    }
    attachment.onchange=async()=>{
      const chosen=Array.from(attachment.files);
      alert.textContent=''; loading=true; attachment.disabled=true;
      try {
        if (chosen.length+files.size>8) throw new Error('每轮最多 8 个文件。');
        const next=new Map(files);
        for (const f of chosen) {
          if (f.size>49152) throw new Error(f.name+' 超过 48 KiB。');
          if ([...next.keys()].some(k=>k.toLowerCase()===f.name.toLowerCase()))
            throw new Error('已有 '+f.name+'，请先移除旧文件。');
          const content=new TextDecoder('utf-8',{fatal:true,ignoreBOM:true}).decode(await f.arrayBuffer());
          next.set(f.name,content);
        }
        for (const f of chosen) files.set(f.name,next.get(f.name));
        refresh();
      } catch(e) {
        alert.textContent=e instanceof TypeError?'请使用 UTF-8 文本文件。':e.message;
      } finally {attachment.value='';attachment.disabled=false;loading=false;}
    };
    task.append(list,alert,note('最多 8 个 UTF-8 文本或代码文件，含任务合计 48 KiB。文件名使用英文、数字、点、短横线或下划线。'),
      el('p','peer-advice','对方确认后，任务、条件和所选文本会发给 Cursor。请勿附带密钥或敏感信息。只写独立副本，不执行、不合入。'));
    const shot=field(video,'运动方式',choices([['camera','镜头平移'],['subject','固定机位 · 主体横移']]));
    shot.id='peer-shot';
    const coords=el('div','peer-coords');
    video.append(coords);
    const start=field(coords,'起点（px）',el('input')), end=field(coords,'终点（px）',el('input'));
    for(const [n,value,id] of [[start,256,'start'],[end,1024,'end']]) {
      n.id='peer-'+id; n.type='number'; n.min=256; n.max=1024; n.step=2; n.value=value;
    }
    video.append(note('请填 256 到 1024 之间递增的偶数。'),
      el('div','peer-info','5 秒 · 720p · 24 fps · 静音'),
      note('接单端用 CPU 生成基准素材和视频，交付 MP4、时间轴、原图和 120 帧检查记录。出片后可另派原机复验。'));
    return {task,video,values(action) {
      if (action==='cursor.task') {
        if (loading) throw new Error('正在读取文件。');
        if (!prompt.value.trim() || !criteria.value.trim() || !name.value.trim())
          throw new Error('请写明任务、验收条件和交付文件名。');
        return {prompt:prompt.value.trim(),criteria:criteria.value.trim(),filename:name.value.trim(),files:Object.fromEntries(files)};
      }
      if (!start.value || !end.value || !start.checkValidity() || !end.checkValidity() || Number(start.value)>=Number(end.value))
        throw new Error('起点和终点应是 256 到 1024 之间递增的偶数。');
      return {shot:shot.value,start_x:Number(start.value),end_x:Number(end.value)};
    }};
  }
  function result(j,report,view,params) {
    if (j.task) {
      const name=j.task.filename;
      report.append(el('strong','peer-title',name),note('本轮独立副本 · 尚未合入'),
        textBlock('查看文件内容',j.files[name],!j.task.files[name]),
        textBlock('核对文件差异',j.diff||'交付内容与输入相同。',!!j.task.files[name]));
    } else {
      const p=j.proof;
      if (j.movie) {
        const movie=el('video','scene-movie'), hint=note('');
        const key=j.delivery.manifest_digest;
        let continuous=false;
        movie.controls=true; movie.preload='metadata'; movie.playsInline=true;
        movie.setAttribute('aria-label','播放本轮 5 秒静音样片');
        movie.src='/api/peer-file?'+new URLSearchParams({...params,slot:'movie'});
        movie.onplay=()=>{view.dirty=true;if(movie.currentTime<0.2) continuous=true;};
        movie.onseeking=()=>{continuous=movie.currentTime<0.2;};
        movie.onended=()=>{
          if (continuous && movie.currentTime>=4.95) {
            watchedDeliveries.add(key);
            if (view.played) view.played.disabled=false;
            hint.textContent='已完整播放，可核对画面后验收。';
          } else hint.textContent='请从头完整播放一次。';
        };
        movie.onerror=()=>{
          hint.textContent='当前浮窗无法解码。请保存交付包，在本机完整播放后确认。';
          if (view.played) view.played.disabled=false;
        };
        view.played=el('input');
        view.played.type='checkbox'; view.played.id='peer-played';
        view.played.disabled=!watchedDeliveries.has(key);
        view.played.onchange=()=>{view.dirty=true;};
        report.append(movie,hint,note('120 帧 · FFmpeg '+p.toolchain.versions.ffmpeg+' · CPU 合成'));
      } else {
        report.append(el('strong','scene-ok','120 帧独立复验通过 · 最大偏差 '+p.max_delta_px+' px'),
          note('原片 FFmpeg '+p.source_toolchain.versions.ffmpeg+' · 复建 '+p.toolchain.versions.ffmpeg),
          frameViewer(p.pictures,p.samples));
      }
      const table=el('details','peer-block');
      table.append(el('summary','peer-summary','核对 7 个采样点'),frameTable(p.samples));
      report.append(table);
    }
  }
  return {editor,describeTask,describeVideo,result};
}
