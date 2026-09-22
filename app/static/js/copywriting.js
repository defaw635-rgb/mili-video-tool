const cp = (id) => document.getElementById(id);
const cpState = {
  projects: [], project: null, step: 2, providers: {}, voices: [], selectedVoice: '',
  voiceVersions: new Set(), syncVersions: new Set(), selectedRows: new Set(), activeTask: '', lastTask: null,
  projectQuery: '', voiceQuery: '', voiceGender: '', voiceFavorites: new Set(JSON.parse(localStorage.getItem('smartcutVoiceFavorites')||'[]')),
  autoRewriteStarted: new Set(),
};

function cpDebounce(key, fn, delay=500){ clearTimeout(cpState[key]); cpState[key]=setTimeout(fn,delay); }
function cpVersions(){ return cpState.project?.versions || []; }
function cpAiVersions(){ return cpVersions().filter(v=>!v.is_locked); }
function cpSelectedVersions(set){ return cpVersions().filter(v=>set.has(v.id)); }
function cpCell(version, segmentId){ return version?.segments?.find(row=>row.segment_id===segmentId); }

async function cpLoadProjects(openLatest=false){
  try{
    const data=await api('/api/copywriting/projects'); cpState.projects=data.projects||[]; cpRenderProjects();
    if(openLatest && !cpState.project && cpState.projects.length) await cpOpenProject(cpState.projects[0].id);
  }catch(error){ toast(error.message,true); }
}

function cpRenderProjects(){
  const query=cpState.projectQuery.trim().toLowerCase(),rows=cpState.projects.filter(item=>!query||item.title.toLowerCase().includes(query)||String(item.status).toLowerCase().includes(query));
  cp('cp-project-count').textContent=query?`${rows.length}/${cpState.projects.length} 条`:`${cpState.projects.length} 条`;
  cp('cp-project-list').innerHTML=rows.length?rows.map(item=>`
    <article class="cp-project-item ${cpState.project?.id===item.id?'active':''}">
      <button class="cp-project-open" data-project-id="${item.id}"><strong>${escapeHtml(item.title)}</strong><span>${escapeHtml(item.status)} · ${item.segment_count||0} 条分镜</span><small>${formatTime(item.updated_at)}</small></button>
      <div><button data-project-copy="${item.id}" title="复制项目">⧉</button><button data-project-delete="${item.id}" title="删除项目">×</button></div>
    </article>`).join(''):`<p class="muted">${query?'没有匹配的文案项目':'暂无文案项目'}</p>`;
  document.querySelectorAll('[data-project-id]').forEach(button=>button.onclick=()=>cpOpenProject(button.dataset.projectId));
  document.querySelectorAll('[data-project-copy]').forEach(button=>button.onclick=()=>cpDuplicateProject(button.dataset.projectCopy));
  document.querySelectorAll('[data-project-delete]').forEach(button=>button.onclick=()=>cpDeleteProject(button.dataset.projectDelete));
}

async function cpDuplicateProject(id){
  try{const project=await api(`/api/copywriting/projects/${id}/duplicate`,{method:'POST'});cpState.project=project;cpState.voiceVersions=new Set(cpVersions().map(v=>v.id));cpState.syncVersions=new Set(cpVersions().map(v=>v.id));await cpLoadProjects();cpRenderAll();cpShowStep(project.current_step||2,false);toast('文案项目已复制');}catch(error){toast(error.message,true);}
}

async function cpDeleteProject(id){
  const item=cpState.projects.find(row=>row.id===id);if(!confirm(`确认删除文案项目“${item?.title||''}”吗？\n原始素材和已生成的混剪视频不会被删除。`))return;
  try{await api(`/api/copywriting/projects/${id}`,{method:'DELETE'});if(cpState.project?.id===id){cpState.project=null;document.querySelectorAll('.cp-step-panel').forEach(panel=>panel.hidden=true);cp('cp-welcome').hidden=false;}await cpLoadProjects(true);toast('文案项目记录已删除');}catch(error){toast(error.message,true);}
}

async function cpOpenProject(id){
  try{
    cpState.project=await api(`/api/copywriting/projects/${encodeURIComponent(id)}`);
    cpState.voiceVersions=new Set(cpVersions().map(v=>v.id)); cpState.syncVersions=new Set(cpVersions().map(v=>v.id));
    cpState.selectedRows.clear(); cpState.step=Math.max(2,Number(cpState.project.current_step)||2);
    cp('cp-welcome').hidden=true; cpRenderAll(); cpShowStep(cpState.step,false); cpRenderProjects(); await cpLoadTasks();
  }catch(error){toast(error.message,true);}
}

function cpRenderAll(){
  const p=cpState.project; if(!p)return;
  cp('cp-title').value=p.title; cp('cp-title-count').textContent=`${p.title.length}/120`;
  cp('cp-info-title').textContent=p.title; cp('cp-info-segments').textContent=`${p.segments.length} 条`; cp('cp-info-versions').textContent=`${p.versions.length} 个`; cp('cp-info-status').textContent=p.status;
  cp('cp-style').value=p.settings.rewrite_style||'生活化、亲切自然'; cp('cp-audience').value=p.settings.audience||'普通消费者';
  cp('cp-length-mode').value=p.settings.length_mode||'接近原文（±20%）';
  ttsUI.projectChanged();
  cpRenderSegments(); cpRenderRewrite(); cpRenderVoiceVersions(); cpRenderVoiceGrid(); cpRenderVoicePreview(); cpRenderSync(); cpUpdateSteps();cpUpdateOutdatedNotice();
}

function cpUpdateOutdatedNotice(){const settings=cpState.project?.settings||{},parts=[];if(settings.rewrite_outdated)parts.push('改写内容');if(settings.voice_outdated)parts.push('配音');const notice=cp('cp-outdated-notice');notice.hidden=!parts.length;notice.textContent=parts.length?`前面的文案内容已发生变化，${parts.join('和')}可能已过期。旧结果仍保留，请按需重新生成，不会静默覆盖。`:'';}

function cpShowStep(step,save=true){
  cpState.step=Math.max(1,Math.min(5,Number(step)||1));
  ttsUI.showStep(cpState.step);
  cp('cp-welcome').hidden=true;
  for(let i=1;i<=5;i++){cp(`cp-step-${i}`).hidden=i!==cpState.step; const button=document.querySelector(`.cp-steps [data-step="${i}"]`); button.classList.toggle('active',i===cpState.step); button.classList.toggle('done',i<cpState.step);}
  const labels={1:['导入文案','创建或导入完整文案'],2:['文案处理工作台','拆解分镜并调整章节结构'],3:['文案改写工作台','自动保留原版并生成两个高差异版本'],4:['本地配音工作台','使用保存的克隆音色逐句生成，完成后自动同步混剪'],5:['同步混剪项目','每个分镜汇总三个版本配音并均衡参与混剪']};
  cp('cp-page-title').textContent=labels[cpState.step][0]; cp('cp-page-subtitle').textContent=labels[cpState.step][1];
  const next=Math.min(5,cpState.step+1); cp('cp-side-next').dataset.next=next; cp('cp-side-next').textContent=cpState.step===5?'已到最后一步':`下一步：${labels[next][0]} →`;
  if(save&&cpState.project) api(`/api/copywriting/projects/${cpState.project.id}`,{method:'PATCH',body:{current_step:cpState.step}}).catch(e=>toast(e.message,true));
  if(cpState.step===3)setTimeout(cpMaybeAutoRewrite,80);
}

function cpUpdateSteps(){
  const done=Math.max(cpState.step,Number(cpState.project?.current_step)||2); document.querySelectorAll('.cp-steps button').forEach(button=>button.classList.toggle('done',Number(button.dataset.step)<done));
}

function cpRenderSegments(){
  const list=cp('cp-segment-list'), segments=cpState.project?.segments||[];
  list.innerHTML=segments.map((segment,index)=>`
    <article class="cp-segment-row" draggable="true" data-segment-id="${segment.id}">
      <div class="cp-segment-index"><span class="cp-drag">⠿</span><strong>${index+1}</strong></div>
      <div><input data-segment-name value="${escapeHtml(segment.name)}" maxlength="80"></div>
      <div><textarea data-segment-text rows="2">${escapeHtml(segment.original_text)}</textarea></div>
      <div class="cp-segment-actions"><button data-insert>插入</button><button data-remove class="danger">删除</button></div>
    </article>`).join('');
  list.querySelectorAll('.cp-segment-row').forEach((row,index)=>cpBindSegmentRow(row,index));
}

function cpBindSegmentRow(row,index){
  const segment=cpState.project.segments[index], name=row.querySelector('[data-segment-name]'), text=row.querySelector('[data-segment-text]');
  name.oninput=()=>{segment.name=name.value;cpQueueSegmentSave();};
  text.oninput=()=>{segment.original_text=text.value;cpQueueSegmentSave();};
  text.onkeydown=(event)=>cpSegmentKeydown(event,index,text);
  row.querySelector('[data-insert]').onclick=()=>cpInsertSegment(index+1);
  row.querySelector('[data-remove]').onclick=()=>cpRemoveSegment(index);
  row.ondragstart=event=>{row.classList.add('dragging');event.dataTransfer.setData('text/plain',String(index));}; row.ondragend=()=>row.classList.remove('dragging');
  row.ondragover=event=>event.preventDefault(); row.ondrop=event=>{event.preventDefault();const from=Number(event.dataTransfer.getData('text/plain'));if(Number.isInteger(from)&&from!==index){const [moved]=cpState.project.segments.splice(from,1);cpState.project.segments.splice(index,0,moved);cpRenderSegments();cpSaveSegments(true);}};
}

function cpSegmentKeydown(event,index,field){
  if(event.key==='Enter'&&!event.shiftKey){event.preventDefault();const point=field.selectionStart;const before=field.value.slice(0,point).trim(),after=field.value.slice(point).trim();cpState.project.segments[index].original_text=before;cpInsertSegment(index+1,after);return;}
  if(event.key==='Backspace'&&field.selectionStart===0&&field.selectionEnd===0&&index>0){event.preventDefault();const previous=cpState.project.segments[index-1];const offset=previous.original_text.length;previous.original_text=(previous.original_text+' '+field.value).trim();cpState.project.segments.splice(index,1);cpRenderSegments();cpSaveSegments(true).then(()=>{const target=document.querySelectorAll('[data-segment-text]')[index-1];target?.focus();target?.setSelectionRange(offset,offset);});}
}

function cpInsertSegment(index,text=''){
  cpState.project.segments.splice(index,0,{id:'',name:`分镜${index+1}`,original_text:text});cpRenderSegments();cpSaveSegments(true).then(()=>document.querySelectorAll('[data-segment-text]')[index]?.focus());
}
function cpRemoveSegment(index){if(cpState.project.segments.length<=1)return toast('至少保留一条分镜',true);if(!confirm('删除这条分镜吗？原始素材文件不会被删除。'))return;cpState.project.segments.splice(index,1);cpRenderSegments();cpSaveSegments(true);}
function cpQueueSegmentSave(){cp('cp-save-state').textContent='正在自动保存…';cpDebounce('segmentTimer',cpSaveSegments,550);}
async function cpSaveSegments(render=false){
  if(!cpState.project)return;try{const saved=await api(`/api/copywriting/projects/${cpState.project.id}/segments`,{method:'PUT',body:{segments:cpState.project.segments.map(x=>({id:x.id||'',name:x.name,original_text:x.original_text}))}});if(render){cpState.project=saved;cpRenderAll();}else{cpState.project.segments.forEach((segment,index)=>segment.id=saved.segments[index]?.id||segment.id);cpState.project.versions=saved.versions;cpState.project.status=saved.status;cpState.project.settings=saved.settings;cp('cp-info-segments').textContent=`${cpState.project.segments.length} 条`;cpUpdateOutdatedNotice();}cp('cp-save-state').textContent='已自动保存';}catch(error){cp('cp-save-state').textContent='保存失败';toast(error.message,true);}
}

function cpRenderRewrite(){
  const p=cpState.project;if(!p)return;const versions=p.versions;
  cp('cp-rewrite-list').innerHTML=p.segments.map(segment=>{
    const cells=versions.map(version=>{const cell=cpCell(version,segment.id)||{text:'',history_count:0};return `<div class="cp-rewrite-cell ${version.is_locked?'locked':''}"><textarea data-version-cell="${version.id}" data-segment-cell="${segment.id}" ${version.is_locked?'readonly':''}>${escapeHtml(cell.text)}</textarea><footer><span class="cp-char-count">${cell.text.length} 字 ${version.is_locked?'🔒':''}</span>${version.is_locked?'':`<span>${Number(cell.history_count)>0?`<button data-restore-cell="${version.id}:${segment.id}">恢复上一版</button>`:''}<button data-rewrite-cell="${version.id}:${segment.id}">重写此条</button></span>`}</footer></div>`;}).join('');
    return `<article class="cp-rewrite-row"><div class="cp-rewrite-name"><input type="checkbox" data-rewrite-select="${segment.id}" ${cpState.selectedRows.has(segment.id)?'checked':''}><strong>${escapeHtml(segment.name)}</strong></div>${cells}</article>`;
  }).join('');
  document.querySelectorAll('[data-rewrite-select]').forEach(input=>input.onchange=()=>input.checked?cpState.selectedRows.add(input.dataset.rewriteSelect):cpState.selectedRows.delete(input.dataset.rewriteSelect));
  document.querySelectorAll('[data-version-cell]').forEach(field=>{field.oninput=()=>field.parentElement.querySelector('.cp-char-count').textContent=`${field.value.length} 字`;field.onblur=()=>cpSaveVersionCell(field);});
  document.querySelectorAll('[data-rewrite-cell]').forEach(button=>button.onclick=()=>{const [versionId,segmentId]=button.dataset.rewriteCell.split(':');cpSubmitRewrite(false,[versionId],[segmentId]);});
  document.querySelectorAll('[data-restore-cell]').forEach(button=>button.onclick=()=>{const [versionId,segmentId]=button.dataset.restoreCell.split(':');cpRestoreVersionCell(versionId,segmentId);});
  const ai=cpState.providers.ai||{};cp('cp-ai-notice').className=`cp-provider-notice${ai.available?'':' unavailable'}`;cp('cp-ai-notice').textContent=ai.available?`AI服务：${ai.name} · ${ai.model||'默认模型'}`:`AI自动改写未启用：${ai.message||'请在测试版后端配置模型'}。人工编辑功能可正常使用。`;
  cp('cp-rewrite-all').disabled=!ai.available;cp('cp-rewrite-selected').disabled=!ai.available;
}

async function cpSaveVersionCell(field){
  try{cpState.project=await api(`/api/copywriting/versions/${field.dataset.versionCell}/segments/${field.dataset.segmentCell}`,{method:'PUT',body:{text:field.value}});cp('cp-save-state').textContent='已自动保存';cpRenderAll();}catch(error){toast(error.message,true);}
}

async function cpRestoreVersionCell(versionId,segmentId){if(!confirm('恢复这个单元格的上一版文案吗？当前内容也会保留在历史中。'))return;try{cpState.project=await api(`/api/copywriting/versions/${versionId}/segments/${segmentId}/restore`,{method:'POST'});cpRenderAll();toast('已恢复上一版文案');}catch(error){toast(error.message,true);}}

async function cpSubmitRewrite(selectedOnly,versionIds=null,segmentIdsOverride=null){
  if(!cpState.project)return;const segmentIds=segmentIdsOverride||(selectedOnly?[...cpState.selectedRows]:[]);if(selectedOnly&&!segmentIds.length)return toast('请先勾选需要重写的分镜',true);
  try{const result=await api(`/api/copywriting/projects/${cpState.project.id}/rewrite`,{method:'POST',body:{version_ids:versionIds||cpAiVersions().map(v=>v.id),segment_ids:segmentIds,style:cp('cp-style').value,audience:cp('cp-audience').value.trim(),length_mode:cp('cp-length-mode').value}});cpState.activeTask=result.task_id;cpShowTask();}catch(error){toast(error.message,true);}
}

function cpNeedsInitialRewrite(){
  const p=cpState.project,versions=cpAiVersions();if(!p||!versions.length)return false;
  if(versions.every(version=>version.status==='待改写'))return true;
  return versions.every(version=>version.segments.every(cell=>{
    const source=p.segments.find(segment=>segment.id===cell.segment_id)?.original_text||'';
    return String(cell.text||'').trim()===String(source).trim();
  }));
}

async function cpMaybeAutoRewrite(){
  const p=cpState.project;if(!p||cpState.step!==3||!cpState.providers.ai?.available||cpState.activeTask)return;
  if(cpState.autoRewriteStarted.has(p.id)||!cpNeedsInitialRewrite())return;
  cpState.autoRewriteStarted.add(p.id);toast('正在自动生成两个高差异改写版本');await cpSubmitRewrite(false);
}

function cpRenderVoiceVersions(){
  const html=cpVersions().map(version=>`<label><input type="checkbox" data-voice-version="${version.id}" ${cpState.voiceVersions.has(version.id)?'checked':''}> ${escapeHtml(version.name)}</label>`).join('');cp('cp-voice-versions').innerHTML=html;
  document.querySelectorAll('[data-voice-version]').forEach(input=>input.onchange=()=>{input.checked?cpState.voiceVersions.add(input.dataset.voiceVersion):cpState.voiceVersions.delete(input.dataset.voiceVersion);cpRenderVoicePreview();});
}

function cpRenderVoiceGrid(){
  return ttsUI.renderVoices();
  cp('cp-tts-notice').textContent=`${cpState.providers.tts?.message||''} · 共 ${cpState.voices.length} 个可选音色`;
  const query=cpState.voiceQuery.trim().toLowerCase(),voices=cpState.voices.filter(voice=>(!query||`${voice.name} ${voice.scene} ${voice.id}`.toLowerCase().includes(query))&&(!cpState.voiceGender||voice.gender===cpState.voiceGender||(cpState.voiceGender==='premium'&&voice.tier==='真人感推荐')||(cpState.voiceGender==='favorite'&&cpState.voiceFavorites.has(voice.id))));
  cp('cp-voice-grid').innerHTML=voices.length?voices.map(voice=>`<article class="cp-voice-card ${voice.tier==='真人感推荐'?'premium':''} ${cpState.selectedVoice===voice.id?'active':''}" data-voice="${voice.id}"><header><span class="cp-voice-avatar">${voice.gender}</span><div><strong>${escapeHtml(voice.name)}</strong>${voice.tier==='真人感推荐'?'<em>真人感推荐</em>':''}<small>${escapeHtml(voice.language)}</small></div><button class="cp-favorite ${cpState.voiceFavorites.has(voice.id)?'active':''}" data-favorite-voice="${voice.id}" title="收藏音色">★</button></header><small>${escapeHtml(voice.scene)}</small><footer><span>${voice.engine==='qwen'?'本地 Qwen3-TTS':escapeHtml(voice.id)}</span><button data-preview-voice="${voice.id}">试听</button></footer></article>`).join(''):'<p class="muted">没有匹配的音色</p>';
  document.querySelectorAll('[data-voice]').forEach(card=>card.onclick=event=>{if(event.target.matches('[data-preview-voice]'))return;cpState.selectedVoice=card.dataset.voice;if(cpState.project)cpState.project.settings.voice_id=card.dataset.voice;cpRenderVoiceGrid();cpRenderVoicePreview();});
  document.querySelectorAll('[data-preview-voice]').forEach(button=>button.onclick=event=>{event.stopPropagation();cpState.selectedVoice=button.dataset.previewVoice;cpRenderVoiceGrid();cpPreviewVoice();});
  document.querySelectorAll('[data-favorite-voice]').forEach(button=>button.onclick=event=>{event.stopPropagation();const id=button.dataset.favoriteVoice;cpState.voiceFavorites.has(id)?cpState.voiceFavorites.delete(id):cpState.voiceFavorites.add(id);localStorage.setItem('smartcutVoiceFavorites',JSON.stringify([...cpState.voiceFavorites]));cpRenderVoiceGrid();});
}

function cpRenderVoicePreview(){
  return ttsUI.renderSentences();
  const versions=cpSelectedVersions(cpState.voiceVersions);cp('cp-voice-preview-table').innerHTML=versions.length?versions.map(version=>`<div class="cp-preview-row"><strong>${escapeHtml(version.name)}</strong><span>${version.segments.length} 条</span><span>${escapeHtml(cpState.voices.find(v=>v.id===cpState.selectedVoice)?.name||cpState.selectedVoice)}</span><span>${Number(cp('cp-speed').value||1).toFixed(2)} 倍速</span></div>`).join(''):'<p class="muted">请至少选择一个版本</p>';
  cp('cp-retry-tts').hidden=!(cpState.project?.voice_outputs||[]).some(item=>item.status==='失败');
}

async function cpPreviewVoice(){
  return ttsUI.preview();
  const sample=cpSelectedVersions(cpState.voiceVersions)[0]?.segments?.[0]?.text||'你好，这里是奇凡智剪工作台免费音色试听。';
  try{const response=await fetch('/api/copywriting/voice-preview',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify({text:sample.slice(0,180),voice_id:cpState.selectedVoice,speed:Number(cp('cp-speed').value)})});if(!response.ok){const data=await response.json().catch(()=>({detail:'试听失败'}));throw new Error(data.detail||'试听失败');}const url=URL.createObjectURL(await response.blob());const audio=cp('cp-audio-preview');if(audio.dataset.url)URL.revokeObjectURL(audio.dataset.url);audio.dataset.url=url;audio.src=url;audio.hidden=false;await audio.play();}catch(error){toast(error.message,true);}
}

async function cpSubmitTts(){
  return ttsUI.submit();
  const versions=[...cpState.voiceVersions];if(!versions.length)return toast('请至少选择一个配音版本',true);
  try{const result=await api(`/api/copywriting/projects/${cpState.project.id}/tts`,{method:'POST',body:{version_ids:versions,segment_ids:[],targets:[],voice_id:cpState.selectedVoice,speed:Number(cp('cp-speed').value)}});cpState.activeTask=result.task_id;cpShowTask();}catch(error){toast(error.message,true);}
}

async function cpRetryFailedTts(){return ttsUI.submit();}

function cpRenderSync(){
  const p=cpState.project;if(!p)return;const outputs=new Map((p.voice_outputs||[]).map(x=>[`${x.version_id}:${x.segment_id}`,x]));
  cp('cp-output-tree').innerHTML=`<div class="cp-tree-version">▾ ${escapeHtml(p.title)}_多版本混剪</div>`+p.segments.map(segment=>{
    const files=cpVersions().map(version=>{const voice=outputs.get(`${version.id}:${segment.id}`);return `voice_V${version.version_number}.wav ${voice?.status==='已完成'?'✓':'待生成'}`;});
    return `<div class="cp-tree-chapter">▾ ${String(segment.sort_order).padStart(2,'0')}_${escapeHtml(segment.name)}</div><div class="cp-tree-files">${files.join('　')}<br>script_V1/V2/V3.txt　metadata.json</div>`;
  }).join('');
  cp('cp-sync-versions').innerHTML=cpVersions().map(version=>`<label><input type="checkbox" data-sync-version="${version.id}" ${cpState.syncVersions.has(version.id)?'checked':''}> ${escapeHtml(version.name)} · ${version.segments.length} 条分镜</label>`).join('');
  document.querySelectorAll('[data-sync-version]').forEach(input=>input.onchange=()=>input.checked?cpState.syncVersions.add(input.dataset.syncVersion):cpState.syncVersions.delete(input.dataset.syncVersion));
  const syncs=[...new Map((p.syncs||[]).map(item=>[item.mix_project_path,item])).values()];cp('cp-sync-results').innerHTML=syncs.length?syncs.map(item=>`<div class="cp-sync-result"><strong>${escapeHtml(item.status)}</strong> · ${escapeHtml(item.mix_project_path)}<br><small>${escapeHtml(item.message)}</small></div>`).join(''):'尚未同步';
  cp('cp-open-mixer').disabled=!syncs.length;
}

async function cpLoadRecentMixProjects(){
  try{const items=await api('/api/projects/recent');const rows=Array.isArray(items)?items:(items.projects||[]);cp('cp-source-project').innerHTML='<option value="">不引用现有视频，稍后手动添加</option>'+rows.map(row=>`<option value="${escapeHtml(row.project_path)}">${escapeHtml(row.project_name)} · ${escapeHtml(row.project_path)}</option>`).join('');}catch{}
}

async function cpSubmitSync(){
  const versions=[...cpState.syncVersions];if(!versions.length)return toast('请至少选择一个需要同步的版本',true);
  try{const result=await api(`/api/copywriting/projects/${cpState.project.id}/sync`,{method:'POST',body:{version_ids:versions,source_project_path:cp('cp-source-project').value}});cpState.activeTask=result.task_id;cpShowTask();}catch(error){toast(error.message,true);}
}

function cpSetTaskBusy(busy){['cp-rewrite-all','cp-rewrite-selected','cp-submit-tts','cp-retry-tts','cp-submit-sync'].forEach(id=>{const button=cp(id);if(button)button.disabled=busy||(id.startsWith('cp-rewrite')&&!cpState.providers.ai?.available);});}
function cpShowTask(){cpSetTaskBusy(true);cp('cp-task-bar').hidden=false;cp('cp-task-title').textContent='任务处理中';cp('cp-task-message').textContent='正在准备…';cp('cp-task-progress').style.width='0%';}

async function cpLoadTasks(){
  if(!cpState.project)return;
  try{
    const data=await api(`/api/copywriting/tasks?project_id=${encodeURIComponent(cpState.project.id)}`),tasks=data.tasks||[],active=tasks.find(item=>['等待中','处理中'].includes(item.status)),latest=tasks[0];
    if(active){cpSetTaskBusy(true);cpState.activeTask=active.id;cp('cp-task-bar').hidden=false;cp('cp-task-title').textContent=`${active.kind} · ${active.status}`;cp('cp-task-message').textContent=active.message||'';cp('cp-task-progress').style.width=`${Math.round((Number(active.progress)||0)*100)}%`;}
    else{cpSetTaskBusy(false);cp('cp-task-bar').hidden=true;cpState.activeTask='';if(latest&&cpState.lastTask!==`${latest.id}:${latest.status}`){const previous=cpState.lastTask;cpState.lastTask=`${latest.id}:${latest.status}`;if(previous&&['已完成','部分失败','失败'].includes(latest.status)){cpState.project=await api(`/api/copywriting/projects/${cpState.project.id}`);cpRenderAll();toast(latest.status==='已完成'?latest.message||'任务完成':latest.error_message||latest.message||latest.status,latest.status!=='已完成');if(latest.kind==='同步混剪'&&latest.status==='已完成'){const target=cpState.project.syncs?.[0]?.mix_project_path;if(target)setTimeout(()=>{location.href=`/?project=${encodeURIComponent(target)}`;},900);}}}}
  }catch{}
}

async function cpCreateProject(){
  const title=cp('cp-create-title').value.trim(),text=cp('cp-create-text').value.trim();if(!text)return toast('请输入或导入完整文案',true);
  try{cpState.project=await api('/api/copywriting/projects',{method:'POST',body:{title:title||'未命名文案',original_text:text}});cpState.voiceVersions=new Set(cpVersions().map(v=>v.id));cpState.syncVersions=new Set(cpVersions().map(v=>v.id));await cpLoadProjects();cpRenderAll();cpShowStep(2);toast('文案项目已创建');}catch(error){toast(error.message,true);}
}

function cpOpenCreate(){cp('cp-welcome').hidden=true;cpShowStep(1,false);cp('cp-create-title').focus();}

async function cpLoadProviders(){
  try{cpState.providers=await api('/api/copywriting/providers');const voices=await api('/api/copywriting/voices');cpState.voices=voices.voices||[];cpState.providers.tts=voices.provider||cpState.providers.tts;cpRenderVoiceGrid();if(cpState.project)cpRenderAll();if(cpState.step===3)setTimeout(cpMaybeAutoRewrite,80);}catch(error){toast(error.message,true);}
}

function cpBindEvents(){
  ttsUI.bind();
  document.querySelectorAll('.cp-steps button').forEach(button=>button.onclick=()=>cpShowStep(button.dataset.step));
  document.querySelectorAll('[data-next]').forEach(button=>button.onclick=()=>{if(!cpState.project)return cpOpenCreate();cpShowStep(button.dataset.next);});
  document.querySelectorAll('[data-open-create]').forEach(button=>button.onclick=cpOpenCreate);
  cp('cp-new-project').onclick=()=>{cp('cp-create-title').value='';cp('cp-create-text').value='';cpOpenCreate();};cp('cp-import-button').onclick=cpOpenCreate;cp('cp-cancel-create').onclick=()=>cpState.project?cpShowStep(2):cp('cp-welcome').hidden=false;cp('cp-create-project').onclick=cpCreateProject;
  cp('cp-text-file-button').onclick=()=>cp('cp-text-file').click();cp('cp-text-file').onchange=async()=>{const file=cp('cp-text-file').files[0];if(!file)return;try{cp('cp-create-text').value=await file.text();if(!cp('cp-create-title').value)cp('cp-create-title').value=file.name.replace(/\.txt$/i,'');cpOpenCreate();}catch(error){toast(`TXT读取失败：${error.message}`,true);}};
  cp('cp-project-search').oninput=()=>{cpState.projectQuery=cp('cp-project-search').value;cpRenderProjects();};
  cp('cp-refresh-projects').onclick=()=>cpLoadProjects();cp('cp-add-segment').onclick=()=>cpInsertSegment(cpState.project.segments.length);cp('cp-add-segment-bottom').onclick=()=>cpInsertSegment(cpState.project.segments.length);
  cp('cp-clear-segments').onclick=()=>{if(!confirm('确认清空分镜内容吗？项目和原始文件不会被删除。'))return;cpState.project.segments=[{id:cpState.project.segments[0]?.id||'',name:'分镜1',original_text:''}];cpRenderSegments();cpSaveSegments(true);};
  cp('cp-title').oninput=()=>{cp('cp-title-count').textContent=`${cp('cp-title').value.length}/120`;cpDebounce('titleTimer',async()=>{try{cpState.project=await api(`/api/copywriting/projects/${cpState.project.id}`,{method:'PATCH',body:{title:cp('cp-title').value}});cpRenderAll();await cpLoadProjects();}catch(error){toast(error.message,true);}},600);};
  cp('cp-style').onchange=cpSaveRewriteSettings;cp('cp-length-mode').onchange=cpSaveRewriteSettings;cp('cp-audience').oninput=()=>cpDebounce('settingsTimer',cpSaveRewriteSettings,600);cp('cp-rewrite-all').onclick=()=>cpSubmitRewrite(false);cp('cp-rewrite-selected').onclick=()=>cpSubmitRewrite(true);
  cp('cp-voice-search').oninput=()=>{cpState.voiceQuery=cp('cp-voice-search').value;cpRenderVoiceGrid();};cp('cp-voice-gender').onchange=()=>{cpState.voiceGender=cp('cp-voice-gender').value;cpRenderVoiceGrid();};
  cp('cp-speed').oninput=()=>{cp('cp-speed-value').textContent=Number(cp('cp-speed').value).toFixed(2);cpRenderVoicePreview();};document.querySelectorAll('[data-speed]').forEach(button=>button.onclick=()=>{cp('cp-speed').value=button.dataset.speed;cp('cp-speed').dispatchEvent(new Event('input'));});
  cp('cp-submit-tts').onclick=cpSubmitTts;cp('cp-retry-tts').onclick=cpRetryFailedTts;cp('cp-submit-sync').onclick=cpSubmitSync;cp('cp-open-mixer').onclick=()=>{const target=cpState.project?.syncs?.[0]?.mix_project_path;if(target)location.href=`/?project=${encodeURIComponent(target)}`;};
  cp('cp-cancel-task').onclick=async()=>{if(!cpState.activeTask)return;try{await api(`/api/copywriting/tasks/${cpState.activeTask}/cancel`,{method:'POST'});toast('已请求取消任务');}catch(error){toast(error.message,true);}};
}

async function cpSaveRewriteSettings(){
  if(!cpState.project)return;try{cpState.project=await api(`/api/copywriting/projects/${cpState.project.id}`,{method:'PATCH',body:{settings:{rewrite_style:cp('cp-style').value,audience:cp('cp-audience').value.trim(),length_mode:cp('cp-length-mode').value}}});cp('cp-save-state').textContent='已自动保存';}catch(error){toast(error.message,true);}
}

(async function cpInit(){
  cpBindEvents();await Promise.all([cpLoadProviders(),cpLoadRecentMixProjects(),cpLoadProjects(true)]);setInterval(cpLoadTasks,1300);
})();
