const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || '';
async function api(url, options={}) {
  const headers = {...(options.headers || {})};
  if (options.method && !['GET','HEAD'].includes(options.method.toUpperCase())) headers['X-CSRF-Token'] = csrfToken;
  if (options.body && typeof options.body !== 'string') { headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.body); }
  const response = await fetch(url, {...options, headers});
  const type = response.headers.get('content-type') || '';
  const data = type.includes('application/json') ? await response.json() : await response.text();
  if (response.status === 401) { location.href='/login'; throw new Error('请先登录'); }
  if (!response.ok) throw new Error(data.detail || data || '操作失败');
  return data;
}
function toast(message, error=false) {
  const element = document.querySelector('#toast'); if(!element) return;
  element.textContent=message; element.className=`toast show${error?' error':''}`;
  clearTimeout(window.__toastTimer); window.__toastTimer=setTimeout(()=>element.className='toast',2600);
}
function escapeHtml(value=''){return String(value).replace(/[&<>'"]/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char]));}
function formatTime(value){if(!value)return '—';try{return new Date(value).toLocaleString('zh-CN',{hour12:false});}catch{return value;}}

