// Evidence for the two user-facing workflows. Imported only by the peer panel.
export function workUI({el,note,sizeLabel,frameTable,frameViewer}) {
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
        movie.controls=true; movie.preload='metadata'; movie.playsInline=true;
        movie.setAttribute('aria-label','播放本轮 5 秒静音样片');
        movie.src='/api/peer-file?'+new URLSearchParams({...params,slot:'movie'});
        movie.onplay=()=>{view.dirty=true;};
        movie.onended=()=>{hint.textContent='播放完毕。';};
        movie.onerror=()=>{hint.textContent='当前浮窗无法解码，可保存交付包后播放。';};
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
  return {describeTask,describeVideo,result};
}
