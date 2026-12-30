// Read-only evidence for work delivered by paired devices.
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
    if (task.tests) {
      const inputs=el('details','peer-block');
      const tests=Object.entries(task.tests);
      inputs.append(el('summary','peer-summary','输入 '+Object.keys(task.files).length+
        ' 个文件 · 只读测试 '+tests.length+' 个'));
      for (const [name,text] of Object.entries(task.files)) {
        inputs.append(textBlock(name+(task.writable.includes(name)?' · 可改动':' · 只读'),text));
      }
      for (const [name,text] of tests) inputs.append(textBlock(name+' · 只读测试',text));
      box.append(inputs,textBlock('可增删改的路径 · '+task.writable.length,task.writable.join('\n')));
      return box;
    }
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
  function projectResult(j,report) {
    const {passed,results}=j.test_report;
    const count=results.reduce((n,r)=>n+r.passed,0);
    const labels={failed:'未通过',empty:'无用例',timeout:'超时',error:'运行异常',limit:'资源超限',passed:'通过'};
    const tests=el('details','peer-block');
    tests.open=!passed;
    tests.append(el('summary','peer-summary','查看测试记录 · '+results.length+' 个文件'));
    for (const r of results) {
      const counts=r.total?' · '+r.passed+'/'+r.total+(r.skipped?' · 跳过 '+r.skipped:''):'';
      tests.append(note((r.runner==='node'?'Node':'unittest')+' · '+r.file+' · '+labels[r.state]+counts));
    }
    const changes=Object.entries(JSON.parse(j.files['project-changes.json']).changes);
    const names=changes.map(([name,value])=>{
      const kind=value===null?'删除':Object.hasOwn(j.task.files,name)?'修改':'新增';
      return kind+'  '+name;
    });
    report.append(el('strong',passed?'scene-ok':'scene-warn',passed?'测试通过 · '+count+' 项':'测试未全部通过'),
      tests,note('独立副本 · '+names.length+' 个文件改动 · 未合入'),
      el('pre','peer-answer',names.join('\n')),textBlock('核对完整差异',j.files['project.patch']),
      textBlock('查看完整改动',JSON.stringify(Object.fromEntries(changes),null,2)));
  }
  function result(j,report,view,params) {
    if (j.test_report) {
      projectResult(j,report);
    } else if (j.task) {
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
