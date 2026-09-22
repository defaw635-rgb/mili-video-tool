window.ttsUI = (() => {
  const state = {health: {}, audio: {}, history: [], historyIndex: -1, previewBusy: false, editVoice: '', dictionary: {}, replace: null, pollBusy: false, outputData: null, outputRootMode: false};
  const esc = value => escapeHtml(String(value ?? ''));
  const base = '/api/copywriting/tts';
  const gap = () => Number(cp('tts-gap').value === 'custom' ? cp('tts-gap-custom').value : cp('tts-gap').value);
  function settings(){return {voice_id:cpState.selectedVoice,speed:Number(cp('cp-speed').value),style:cp('tts-style').value,custom_instruct:cp('tts-custom').value.trim(),gap_ms:gap()};}
  function outputPath(){return cp('tts-main-output-path').value.trim()||cp('tts-output-path').value.trim();}
  function projectSettings(){const value=settings();return {voice_id:value.voice_id,speed:value.speed,tts_style:value.style,custom_instruct:value.custom_instruct,gap_ms:value.gap_ms,tts_engine:'cosyvoice',voice_output_root:outputPath()};}
  async function saveSettings(){
    if(!cpState.project)return;
    const values=projectSettings(); Object.assign(cpState.project.settings,values);
    try {await api(`/api/copywriting/projects/${cpState.project.id}`,{method:'PATCH',body:{settings:values}});cp('cp-save-state').textContent='配音设置已保存';}
    catch(error){toast(error.message,true);}
  }
  function changed(){cp('tts-custom-field').hidden=cp('tts-style').value!=='custom';cp('tts-gap-custom').hidden=cp('tts-gap').value!=='custom';cpDebounce('ttsSettingTimer',saveSettings,350);}
  function projectChanged(){
    if(!cpState.project)return;
    const p=cpState.project,s=p.settings;
    cpState.selectedVoice=cpState.voices.some(v=>v.id===s.voice_id)?s.voice_id:'';
    cp('cp-speed').value=Math.max(.85,Math.min(1.2,Number(s.speed)||1));cp('cp-speed-value').textContent=Number(cp('cp-speed').value).toFixed(2);
    cp('tts-style').value=s.tts_style||'douyin_ecommerce_natural';cp('tts-custom').value=s.custom_instruct||'';
    const value=Number(s.gap_ms??150);cp('tts-gap').value=[0,100,150,200,300].includes(value)?String(value):'custom';cp('tts-gap-custom').value=value;
    cp('tts-gap-custom').hidden=cp('tts-gap').value!=='custom';cp('tts-custom-field').hidden=cp('tts-style').value!=='custom';
    const output=s.voice_output_root||'';cp('tts-output-path').value=output;cp('tts-main-output-path').value=output;cp('cp-sync-output-path').value=output;
    cp('tts-display-script').textContent=p.segments.map(x=>x.original_text).join('\n');
    loadAudio();
  }
  async function openOutputDialog(){
    if(!cpState.project)return toast('请先创建文案项目',true);
    cp('tts-output-error').hidden=true;cp('tts-output-dialog').showModal();
    await browseOutput(outputPath());
  }
  async function browseOutput(path=''){
    cp('tts-output-error').hidden=true;cp('tts-output-list').innerHTML='<p class="muted" style="padding:18px">正在读取存储目录…</p>';
    try{
      const data=await api(`/api/paths/browse${path?`?path=${encodeURIComponent(path)}`:''}`);state.outputData=data;state.outputRootMode=Boolean(data.is_root_list);
      cp('tts-output-current').value=data.current||'可访问的磁盘与共享目录';cp('tts-output-parent').disabled=state.outputRootMode;cp('tts-output-confirm').disabled=state.outputRootMode;renderOutputRows();
    }catch(error){cp('tts-output-error').textContent=error.message;cp('tts-output-error').hidden=false;cp('tts-output-list').innerHTML='';}
  }
  function renderOutputRows(){
    const data=state.outputData||{};const roots=data.roots||[],folders=data.folders||[];const rows=state.outputRootMode?roots:folders;
    cp('tts-output-list').innerHTML=rows.map(item=>`<button type="button" class="tts-output-row" data-output-path="${esc(item.path)}" ${item.accessible===false?'disabled':''}><span>${item.kind==='network'||item.kind==='nas'?'⌁':item.kind==='removable'?'▣':'▰'}</span><p><b>${esc(item.name)}</b><small>${esc(item.path)}${item.error?' · '+esc(item.error):''}</small></p><i>›</i></button>`).join('')||'<p class="muted" style="padding:18px">当前目录没有子文件夹，可以直接选择此目录。</p>';
    cp('tts-output-list').querySelectorAll('[data-output-path]').forEach(button=>button.onclick=()=>browseOutput(button.dataset.outputPath));
  }
  async function selectOutput(){
    const path=state.outputData?.current;if(!path)return toast('请先打开一个保存目录',true);
    cp('tts-output-path').value=path;cp('tts-main-output-path').value=path;cp('cp-sync-output-path').value=path;cpState.project.settings.voice_output_root=path;
    await saveSettings();cp('tts-output-dialog').close();toast('配音保存位置已更新');
  }
  function showStep(step){cp('tts-settings').hidden=step!==4;cp('tts-script-panel').hidden=step!==4;}
  async function refreshHealth(){
    if(state.pollBusy)return;state.pollBusy=true;
    try {
      state.health=await api(base+'/health');
      const labels={ready:'已加载 · READY',busy:'生成中',loading:'加载中',not_installed:'未安装',downloading:'正在下载',available:'可用',load_failed:'加载失败',failed:'下载失败',unavailable:'服务未运行',unloaded:'模型已卸载'};
      cp('tts-model-status').textContent=labels[state.health.status]||state.health.status;cp('tts-model-status').dataset.state=state.health.status;
      cp('tts-model-device').textContent=`${state.health.device||'—'} · CUDA ${state.health.cuda?'可用':'不可用'}${state.health.device==='CPU'?' · 当前使用 CPU 配音，生成速度可能较慢。':''}`;
      cp('tts-start').hidden=['ready','busy','loading'].includes(state.health.status);cp('tts-start').textContent=state.health.status==='unloaded'?'重新加载':'启动服务';
      cp('tts-download').hidden=!['not_installed','failed','downloading'].includes(state.health.status);cp('tts-download').disabled=state.health.status==='downloading';
      cp('tts-model-status').title=state.health.message||'';
    }catch(error){cp('tts-model-status').textContent='无法连接本地服务';}finally{state.pollBusy=false;}
  }
  async function refreshVoices(){const data=await api('/api/copywriting/voices');cpState.voices=data.voices||[];cpState.providers.tts=data.provider;renderVoices();}
  function renderVoices(){
    const cloned=cpState.voices.filter(v=>v.voice_type==='cloned').length;
    cp('cp-tts-notice').textContent=`${cpState.voices.length-cloned} 个原有音色 · ${cloned} 个克隆音色`;
    const q=cpState.voiceQuery.toLowerCase().trim(),tag=cpState.voiceGender;
    const voices=cpState.voices.filter(v=>(!q||`${v.name} ${v.scene||''} ${(v.tags||[]).join(' ')}`.toLowerCase().includes(q))&&(!tag||(v.tags||[]).includes(tag)||(tag==='自定义'&&v.voice_type==='cloned')));
    let group='';cp('cp-voice-grid').innerHTML=voices.length?voices.map(v=>{const heading=v.source_group!==group?`<h4 class="tts-voice-group">${esc(v.source_group||'音色')}</h4>`:'';group=v.source_group;const more=v.editable?`<details><summary>更多</summary><div class="tts-card-menu"><button data-reference="${v.id}">查看参考音频</button><button data-edit="${v.id}">重命名 / 标签</button><button data-copy="${v.id}">复制音色配置</button><button data-delete="${v.id}">删除音色</button></div></details>`:'';const unavailable=v.available===false;return heading+`<article class="cp-voice-card ${v.id===cpState.selectedVoice?'active':''} ${unavailable?'unavailable':''}"><header><span class="cp-voice-avatar">${esc(v.name.slice(0,1))}</span><div><strong>${esc(v.name)} <em class="tts-engine-badge">${v.voice_type==='cloned'?'克隆':'原有'}</em></strong><small>${esc(v.scene||(v.tags||[]).join(' / ')||'自定义音色')}${unavailable?' · 当前环境不可用':''}</small></div></header><div class="tts-card-actions"><button data-use="${v.id}" ${unavailable?'disabled':''}>${v.id===cpState.selectedVoice?'✓ 已选择':unavailable?'不可用':'使用'}</button><button data-audition="${v.id}" ${unavailable?'disabled':''}>试听</button>${more}</div></article>`;}).join(''):'<div class="tts-empty"><strong>没有匹配的音色</strong><p>调整搜索或筛选条件，也可以创建克隆音色。</p><button class="button secondary" data-create-voice>＋ 克隆新音色</button></div>';
    const grid=cp('cp-voice-grid');
    grid.querySelector('[data-create-voice]')?.addEventListener('click',()=>openClone());
    grid.querySelectorAll('[data-use]').forEach(b=>b.onclick=()=>selectVoice(b.dataset.use));
    grid.querySelectorAll('[data-audition]').forEach(b=>b.onclick=()=>{selectVoice(b.dataset.audition);preview();});
    grid.querySelectorAll('[data-reference]').forEach(b=>b.onclick=()=>{const player=cp('cp-audio-preview');player.src=base+`/voices/${b.dataset.reference}/reference`;player.hidden=false;cp('tts-preview-status').textContent='参考音频';player.play().catch(()=>{});});
    grid.querySelectorAll('[data-edit]').forEach(b=>b.onclick=()=>openClone(b.dataset.edit));
    grid.querySelectorAll('[data-copy]').forEach(b=>b.onclick=async()=>{try{await api(base+`/voices/${b.dataset.copy}/copy`,{method:'POST'});await refreshVoices();toast('音色配置已复制');}catch(e){toast(e.message,true);}});
    grid.querySelectorAll('[data-delete]').forEach(b=>b.onclick=async()=>{if(!confirm('从音色库移除这个音色？已有项目配音和参考文件会保留。'))return;try{await api(base+`/voices/${b.dataset.delete}`,{method:'DELETE'});if(cpState.selectedVoice===b.dataset.delete){cpState.selectedVoice='';await saveSettings();}await refreshVoices();}catch(e){toast(e.message,true);}});
    cp('tts-selected-name').textContent=cpState.voices.find(v=>v.id===cpState.selectedVoice)?.name||'请先选择或克隆音色';
  }
  function selectVoice(id){cpState.selectedVoice=id;if(cpState.project)cpState.project.settings.voice_id=id;renderVoices();saveSettings();}
  function openClone(id=''){
    state.editVoice=id;const voice=cpState.voices.find(v=>v.id===id);
    cp('tts-voice-form').reset();cp('tts-clone-message').textContent='';cp('tts-reference-player').hidden=true;
    cp('tts-voice-dialog-title').textContent=id?'编辑音色':'克隆新音色';cp('tts-save-voice').textContent=id?'保存':'创建音色';
    cp('tts-clone-fields').hidden=Boolean(id);cp('tts-voice-name').value=voice?.name||'';cp('tts-voice-tags').value=(voice?.tags||[]).join(', ');
    cp('tts-voice-dialog').showModal();
  }
  async function submitVoice(event){
    event.preventDefault();const name=cp('tts-voice-name').value.trim(),tags=cp('tts-voice-tags').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
    const button=cp('tts-save-voice');button.disabled=true;cp('tts-clone-message').textContent=state.editVoice?'正在保存…':'正在校验录音并提取音色…';
    try {
      if(state.editVoice){await api(base+`/voices/${state.editVoice}`,{method:'PATCH',body:{name,tags}});}
      else{
        const file=cp('tts-reference-file').files[0];if(!file)throw Error('请选择参考音频。');if(file.size>30*1024*1024)throw Error('参考音频最大 30MB。');
        if(!cp('tts-authorized').checked)throw Error('请确认拥有该声音的使用或克隆授权。');
        const text=cp('tts-reference-text').value.trim();if(!text)throw Error('请填写参考音频原文。');
        const audio=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=reject;reader.readAsDataURL(file);});
        const result=await api(base+'/voices',{method:'POST',body:{name,tags,audio,extension:'.'+file.name.split('.').pop().toLowerCase(),reference_text:text,authorized:true}});
        cpState.selectedVoice=result.voice_id;if(cpState.project)cpState.project.settings.voice_id=result.voice_id;
        if(result.inspection?.warnings?.length)toast(result.inspection.warnings.join(' '),true);
      }
      await refreshVoices();await saveSettings();cp('tts-voice-dialog').close();toast('音色已保存');
    }catch(error){cp('tts-clone-message').textContent=error.message;}finally{button.disabled=false;}
  }
  async function preview(regenerate=false){
    if(state.previewBusy)return;if(!cpState.selectedVoice)return toast('请先选择或克隆音色',true);
    state.previewBusy=true;cp('tts-preview').disabled=true;cp('tts-regenerate-preview').disabled=true;cp('tts-preview-status').textContent='正在生成这句话…';
    try {
      const result=await fetch(base+'/preview',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify({...settings(),text:cp('tts-sample').value,project_id:cpState.project?.id||'',regenerate})});
      if(!result.ok){const data=await result.json().catch(()=>({detail:'试听生成失败'}));throw Error(data.detail);}
      const url=URL.createObjectURL(await result.blob());state.history.push({url,name:cpState.voices.find(v=>v.id===cpState.selectedVoice)?.name||'试听',speed:settings().speed});
      if(state.history.length>10)URL.revokeObjectURL(state.history.shift().url);
      state.historyIndex=state.history.length-1;playHistory();
    }catch(error){cp('tts-preview-status').textContent=error.message;toast(error.message,true);}finally{state.previewBusy=false;cp('tts-preview').disabled=false;cp('tts-regenerate-preview').disabled=false;}
  }
  function playHistory(){const item=state.history[state.historyIndex];if(!item)return;const player=cp('cp-audio-preview');player.src=item.url;player.hidden=false;cp('tts-preview-status').textContent=`${item.name} · ${item.speed}x · ${state.historyIndex+1}/${state.history.length}`;cp('tts-previous-preview').disabled=state.history.length<2;player.play().catch(()=>{});}
  async function loadAudio(){if(!cpState.project)return;const id=cpState.project.id;try{const result=await api(base+`/projects/${id}/audio`);if(cpState.project?.id!==id)return;state.audio=result.versions||{};renderSentences();}catch{state.audio={};renderSentences();}}
  function audioUrl(v,s){return base+`/projects/${cpState.project.id}/${v}/${s}/audio`;}
  function renderSentences(){
    if(!cpState.project)return;
    const outputs=new Map((cpState.project.voice_outputs||[]).map(r=>[r.version_id+':'+r.segment_id,r]));
    const versions=cpSelectedVersions(cpState.voiceVersions);
    cp('cp-voice-preview-table').innerHTML=versions.map(v=>`<div class="tts-version-head"><strong>${esc(v.name)} · ${v.segments.length} 句</strong>${state.audio[v.id]?.merged_path?`<button class="button secondary" data-merged="${v.id}">▶ 完整口播</button>`:'<small>逐句完成后生成完整口播</small>'}</div>`+v.segments.map((s,i)=>{const output=outputs.get(v.id+':'+s.segment_id),item=state.audio[v.id]?.segments?.[s.segment_id],ready=output?.status==='已完成';return `<article class="tts-sentence"><strong>${String(i+1).padStart(2,'0')}</strong><div><p>${esc(s.text)}</p><div class="tts-row-actions"><small class="${ready?'tts-ready':output?.status==='失败'?'tts-failed':''}">${esc(output?.status||'待生成')}${item?.duration?' · '+Number(item.duration).toFixed(2)+'秒':''}</small><button data-play="${v.id}:${s.segment_id}" ${ready?'':'disabled'}>▶ 播放 / 暂停</button><button data-retry="${v.id}:${s.segment_id}">重新生成</button><button data-replace="${v.id}:${s.segment_id}">替换</button><button class="danger" data-remove-audio="${v.id}:${s.segment_id}" ${ready?'':'disabled'}>移除配音</button></div><small>${esc(output?.error_message||'')}</small><audio controls preload="none" hidden data-player="${v.id}:${s.segment_id}"></audio></div></article>`;}).join('')).join('')||'<p class="muted">请选择配音版本。</p>';
    const list=cp('cp-voice-preview-table');
    list.querySelectorAll('[data-play]').forEach(b=>b.onclick=()=>{const [v,s]=b.dataset.play.split(':');const audio=list.querySelector(`[data-player="${b.dataset.play}"]`);if(!audio.src)audio.src=audioUrl(v,s);audio.hidden=false;if(audio.paused){document.querySelectorAll('audio').forEach(a=>{if(a!==audio)a.pause();});audio.play().catch(()=>toast('音频无法播放，请重新生成。',true));}else audio.pause();});
    list.querySelectorAll('[data-retry]').forEach(b=>b.onclick=()=>submit([b.dataset.retry]));
    list.querySelectorAll('[data-replace]').forEach(b=>b.onclick=()=>{state.replace=b.dataset.replace;cp('tts-replace-file').value='';cp('tts-replace-file').click();});
    list.querySelectorAll('[data-remove-audio]').forEach(b=>b.onclick=async()=>{if(!confirm('移除本句配音关联？原音频文件仍会保留。'))return;try{const [v,s]=b.dataset.removeAudio.split(':');await api(audioUrl(v,s),{method:'DELETE'});await reloadProjectAudio();}catch(e){toast(e.message,true);}});
    list.querySelectorAll('[data-merged]').forEach(b=>b.onclick=()=>{const audio=cp('cp-audio-preview');audio.src=base+`/projects/${cpState.project.id}/${b.dataset.merged}/merged`;audio.hidden=false;cp('tts-preview-status').textContent='完整口播';audio.play().catch(()=>{});});
    cp('cp-retry-tts').hidden=!cpState.project.voice_outputs.some(x=>x.status!=='已完成');
  }
  async function reloadProjectAudio(){cpState.project=await api(`/api/copywriting/projects/${cpState.project.id}`);await loadAudio();cpRenderSync();}
  async function submit(targets=[]){
    if(!cpState.project)return toast('请先创建文案项目',true);if(cpState.activeTask)return toast('请等待当前任务完成',true);if(!cpState.selectedVoice)return toast('请先选择或克隆音色',true);
    const selectedOutput=outputPath();if(!selectedOutput)return toast('请先选择配音保存位置，避免占用系统盘',true);
    const versions=targets.length?[...new Set(targets.map(x=>x.split(':')[0]))]:[...cpState.voiceVersions];if(!versions.length)return toast('请选择至少一个配音版本',true);
    try {await saveSettings();const result=await api(`/api/copywriting/projects/${cpState.project.id}/tts`,{method:'POST',body:{...settings(),output_path:selectedOutput,version_ids:versions,segment_ids:[],targets,resume:!targets.length}});cpState.activeTask=result.task_id;cpShowTask();}catch(error){toast(error.message,true);}
  }
  async function replaceAudio(){const file=cp('tts-replace-file').files[0];if(!file||!state.replace)return;const [v,s]=state.replace.split(':');try{const result=await fetch(audioUrl(v,s)+'?extension='+encodeURIComponent('.'+file.name.split('.').pop()),{method:'PUT',headers:{'X-CSRF-Token':csrfToken,'Content-Type':'application/octet-stream'},body:file});if(!result.ok)throw Error((await result.json()).detail);await reloadProjectAudio();toast('已替换当前句音频');}catch(e){toast(e.message,true);}}
  async function openDictionary(){try{state.dictionary=await api(base+'/dictionary?project_id='+encodeURIComponent(cpState.project?.id||''));renderDictionary();cp('tts-dictionary-dialog').showModal();}catch(e){toast(e.message,true);}}
  function renderDictionary(){const scope=cp('tts-dictionary-scope').value;cp('tts-dictionary-text').value=Object.entries(state.dictionary[scope]||{}).map(([k,v])=>`${k} = ${v}`).join('\n');cp('tts-dictionary-defaults').textContent='内置：'+Object.entries(state.dictionary.built_in||{}).map(([k,v])=>`${k} → ${v}`).join('；');}
  async function saveDictionary(){try{const entries={};for(const line of cp('tts-dictionary-text').value.split('\n')){if(!line.trim())continue;const index=line.indexOf('=');if(index<1)throw Error('每行请使用 原词 = 读法');const k=line.slice(0,index).trim(),v=line.slice(index+1).trim();if(!v)throw Error('读法不能为空');entries[k]=v;}const project_id=cp('tts-dictionary-scope').value==='project'?cpState.project?.id||'':'';if(cp('tts-dictionary-scope').value==='project'&&!project_id)throw Error('请先创建项目');await api(base+'/dictionary',{method:'PUT',body:{entries,project_id}});cp('tts-dictionary-dialog').close();toast('发音词典已保存');}catch(e){toast(e.message,true);}}
  function bind(){
    cp('tts-clone').onclick=()=>openClone();cp('tts-voice-form').onsubmit=submitVoice;
    document.querySelectorAll('[data-close-dialog]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
    cp('tts-reference-file').onchange=()=>{const f=cp('tts-reference-file').files[0],p=cp('tts-reference-player');if(p.dataset.url)URL.revokeObjectURL(p.dataset.url);if(f){p.dataset.url=URL.createObjectURL(f);p.src=p.dataset.url;p.hidden=false;}};
    cp('tts-preview').onclick=()=>preview();cp('tts-regenerate-preview').onclick=()=>preview(true);cp('tts-previous-preview').onclick=()=>{state.historyIndex=(state.historyIndex-1+state.history.length)%state.history.length;playHistory();};
    cp('tts-start').onclick=async()=>{try{await api(base+'/start',{method:'POST'});refreshHealth();}catch(e){toast(e.message,true);}};
    cp('tts-download').onclick=async()=>{try{await api(base+'/download',{method:'POST'});refreshHealth();}catch(e){toast(e.message,true);}};
    cp('tts-style').onchange=changed;cp('tts-custom').oninput=changed;cp('tts-gap').onchange=changed;cp('tts-gap-custom').oninput=changed;cp('cp-speed').addEventListener('input',changed);
    cp('tts-output-select').onclick=openOutputDialog;cp('tts-main-output-select').onclick=openOutputDialog;cp('cp-sync-output-select').onclick=openOutputDialog;cp('tts-output-roots').onclick=()=>browseOutput('');cp('tts-output-parent').onclick=()=>state.outputData?.parent?browseOutput(state.outputData.parent):browseOutput('');cp('tts-output-confirm').onclick=selectOutput;
    cp('tts-dictionary').onclick=openDictionary;cp('tts-dictionary-scope').onchange=renderDictionary;cp('tts-save-dictionary').onclick=saveDictionary;cp('tts-replace-file').onchange=replaceAudio;
    refreshHealth();setInterval(refreshHealth,5000);
  }
  return {bind,projectChanged,showStep,renderVoices,renderSentences,preview,submit,loadAudio};
})();
