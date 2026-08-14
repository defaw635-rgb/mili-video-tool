const userDialog=document.querySelector('#user-dialog');

async function loadStatus(){
  try{
    const data=await api('/api/admin/status');
    const mixing=Number(data.running_count||0),materials=Number(data.running_material_count||0);
    document.querySelector('#admin-running').textContent=mixing+materials;
    document.querySelector('#admin-running-detail').textContent=`混剪 ${mixing} 个 · 素材处理 ${materials} 个`;
    document.querySelector('#admin-limit').textContent=data.max_concurrent_jobs;
    document.querySelector('#admin-cpu').textContent=data.system.cpu_percent??'—';
    document.querySelector('#admin-memory').textContent=data.system.memory_percent??'—';
    document.querySelector('[name="max_concurrent_jobs"]').value=data.max_concurrent_jobs;
    document.querySelector('[name="ffmpeg_threads_per_job"]').value=data.ffmpeg_threads_per_job;
    const mixRows=(data.running_jobs||[]).map(job=>`<div class="running-job-row"><b>混剪 · ${escapeHtml(job.username_snapshot)}</b> · ${escapeHtml(job.project_name)} · ${job.progress_current}/${job.progress_total} · ${escapeHtml(job.current_message)} <button class="button danger-outline tiny" data-admin-cancel="${job.id}">取消</button></div>`);
    const materialRows=(data.running_material_jobs||[]).map(job=>`<div class="running-job-row"><b>素材 · ${escapeHtml(job.username_snapshot)}</b> · ${escapeHtml(job.title||job.kind)} · ${Math.round(Number(job.progress||0)*100)}% · ${escapeHtml(job.message||'')} <button class="button danger-outline tiny" data-admin-material-cancel="${job.id}">取消</button></div>`);
    document.querySelector('#running-jobs').innerHTML=(mixRows.length||materialRows.length)?[...mixRows,...materialRows].join(''):'<p class="muted small">当前没有运行中的任务</p>';
    document.querySelectorAll('[data-admin-cancel]').forEach(button=>button.onclick=()=>cancelRunning(button.dataset.adminCancel,false));
    document.querySelectorAll('[data-admin-material-cancel]').forEach(button=>button.onclick=()=>cancelRunning(button.dataset.adminMaterialCancel,true));
  }catch(error){toast(error.message,true);}
}

async function cancelRunning(id,isMaterial){
  if(!confirm('确认由管理员取消这个任务？'))return;
  try{await api(isMaterial?`/api/materials/tasks/${id}/cancel`:`/api/jobs/${id}/cancel`,{method:'POST'});toast('已请求安全取消任务');loadStatus();}catch(error){toast(error.message,true);}
}

async function loadUsers(){
  try{
    const result=await api('/api/admin/users'),users=result.users||[];
    document.querySelector('#users-body').innerHTML=users.map(user=>`<tr><td><b>${escapeHtml(user.username)}</b></td><td>${user.is_admin?'管理员':'员工'}</td><td><span class="status-badge ${user.is_enabled?'done':'cancelled'}">${user.is_enabled?'已启用':'已禁用'}</span></td><td>${formatTime(user.created_at)}</td><td class="table-actions"><button data-toggle="${user.id}" data-active="${!!user.is_enabled}">${user.is_enabled?'禁用':'启用'}</button><button data-password="${user.id}">重置密码</button><button class="danger-text" data-delete="${user.id}">删除</button></td></tr>`).join('');
    document.querySelectorAll('[data-toggle]').forEach(button=>button.onclick=()=>toggleUser(button.dataset.toggle,button.dataset.active==='true'));
    document.querySelectorAll('[data-password]').forEach(button=>button.onclick=()=>openPassword(button.dataset.password));
    document.querySelectorAll('[data-delete]').forEach(button=>button.onclick=()=>deleteUser(button.dataset.delete));
  }catch(error){toast(error.message,true);}
}

async function loadStorage(){
  try{
    const data=await api('/api/admin/storage');
    document.querySelector('#storage-account').textContent=data.windows_account||'—';
    document.querySelector('#storage-total').textContent=data.total_count??0;
    document.querySelector('#storage-ready').textContent=data.accessible_count??0;
    document.querySelector('[name="allowed_roots"]').value=(data.configured_roots||[]).join('\n');
    const labels={local:'本地磁盘',network:'网络磁盘',nas:'NAS共享',removable:'移动磁盘',optical:'光驱',drive:'磁盘'};
    document.querySelector('#storage-root-list').innerHTML=(data.roots||[]).map(root=>`<article class="storage-root ${root.accessible?'ready':'locked'}"><span>${root.accessible?'✓':'!'}</span><div><b>${escapeHtml(root.name)}</b><small>${escapeHtml(root.path)}</small>${root.error?`<em>${escapeHtml(root.error)}</em>`:''}</div><i>${root.accessible?'已连接':(labels[root.kind]||'存储')+'不可用'}</i></article>`).join('')||'<p class="muted small">尚未发现任何存储位置</p>';
  }catch(error){toast(error.message,true);}
}

async function toggleUser(id,active){try{await api(`/api/admin/users/${id}/enabled`,{method:'PUT',body:{enabled:!active}});toast(active?'账号已禁用':'账号已启用');loadUsers();}catch(error){toast(error.message,true);}}
async function deleteUser(id){if(!confirm('确定删除该账号？已生成的视频不会删除。'))return;try{await api(`/api/admin/users/${id}`,{method:'DELETE'});toast('账号已删除');loadUsers();}catch(error){toast(error.message,true);}}
function openPassword(id){document.querySelector('#password-form [name="user_id"]').value=id;document.querySelector('#password-dialog').showModal();}

document.querySelector('#show-create-user').onclick=()=>userDialog.showModal();
document.querySelectorAll('[data-close]').forEach(button=>button.onclick=()=>button.closest('dialog').close());
document.querySelector('#user-form').onsubmit=async event=>{event.preventDefault();const form=event.currentTarget,data=Object.fromEntries(new FormData(form));data.is_admin=form.is_admin.checked;try{await api('/api/admin/users',{method:'POST',body:data});toast('员工账号已创建');userDialog.close();form.reset();loadUsers();}catch(error){toast(error.message,true);}};
document.querySelector('#password-form').onsubmit=async event=>{event.preventDefault();const data=Object.fromEntries(new FormData(event.currentTarget));try{await api(`/api/admin/users/${data.user_id}/password`,{method:'PUT',body:{password:data.password}});toast('密码已重置');document.querySelector('#password-dialog').close();event.currentTarget.reset();}catch(error){toast(error.message,true);}};
document.querySelector('#resource-form').onsubmit=async event=>{event.preventDefault();const data=Object.fromEntries(new FormData(event.currentTarget));data.max_concurrent_jobs=Number(data.max_concurrent_jobs);data.ffmpeg_threads_per_job=Number(data.ffmpeg_threads_per_job);try{await api('/api/admin/settings',{method:'PUT',body:data});toast('资源配置已保存');loadStatus();}catch(error){toast(error.message,true);}};
document.querySelector('#refresh-storage').onclick=loadStorage;
document.querySelector('#storage-form').onsubmit=async event=>{event.preventDefault();const roots=event.currentTarget.allowed_roots.value.split(/\r?\n/).map(item=>item.trim()).filter(Boolean);try{await api('/api/admin/storage',{method:'PUT',body:{allowed_roots:roots}});toast('存储配置已保存并立即生效');loadStorage();}catch(error){toast(error.message,true);}};

loadStatus();loadUsers();loadStorage();setInterval(loadStatus,5000);
