(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const state = {
    project: null,
    settings: {},
    activeChapterId: '',
    libraryMode: localStorage.getItem('smartcut_library_mode') || 'pool',
    assets: [],
    selected: new Set(),
    page: 1,
    pages: 1,
    total: 0,
    view: localStorage.getItem('smartcut_asset_view') || 'grid',
    scanTimer: null,
    saveTimer: null,
    pathMode: 'project',
    pathData: null,
    pickerMode: 'files',
    pickerData: null,
    pickerRootMode: false,
    pickerSelected: new Set(),
    relinkAssetId: '',
    previewId: '',
    previewAsset: null,
  };

  const supportedLabels = { video: '视频', image: '图片', audio: '配音' };
  const humanDuration = (seconds) => {
    const value = Number(seconds || 0);
    if (!value) return '—';
    const minutes = Math.floor(value / 60);
    const rest = Math.round((value % 60) * 10) / 10;
    return minutes ? `${minutes}:${String(Math.floor(rest)).padStart(2, '0')}` : `${rest.toFixed(rest < 10 ? 1 : 0)}s`;
  };
  const humanBytes = (bytes) => {
    let value = Number(bytes || 0);
    if (!value) return '—';
    const units = ['B', 'KB', 'MB', 'GB'];
    let index = 0;
    while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
    return `${value.toFixed(index > 1 ? 1 : 0)} ${units[index]}`;
  };
  const debounce = (fn, wait = 280) => {
    let timer;
    return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), wait); };
  };
  const errorText = (error) => error?.message || String(error || '操作失败');
  const currentChapter = () => state.project?.chapters?.find((item) => item.id === state.activeChapterId) || null;

  function setSaveState(text, busy = false) {
    const node = $('save-state');
    if (!node) return;
    node.textContent = text;
    node.classList.toggle('busy', busy);
  }

  async function loadRecent() {
    try {
      const [workspace, legacy] = await Promise.all([
        api('/api/workspace/recent?limit=12'),
        api('/api/projects/recent').catch(() => []),
      ]);
      const merged = new Map();
      [...(workspace || []), ...(legacy || [])].forEach((item) => {
        const path = item.project_path || item.path;
        if (!path) return;
        merged.set(path.toLowerCase(), {
          name: item.name || item.project_name || path.split(/[\\/]/).filter(Boolean).pop() || path,
          path,
          time: item.last_opened_at || item.updated_at || item.last_used_at || '',
        });
      });
      const rows = [...merged.values()].slice(0, 8);
      renderRecent($('recent-projects'), rows);
      renderRecent($('empty-recent-projects'), rows);
    } catch (error) {
      ['recent-projects', 'empty-recent-projects'].forEach((id) => {
        if ($(id)) $(id).innerHTML = '<span class="muted">最近项目读取失败</span>';
      });
    }
  }

  function renderRecent(container, rows) {
    if (!container) return;
    if (!rows.length) {
      container.innerHTML = '<span class="muted">暂无最近项目</span>';
      return;
    }
    container.innerHTML = rows.map((item) => `
      <button class="sc-recent-item" data-recent-path="${escapeHtml(item.path)}">
        <span>▰</span><p><b>${escapeHtml(item.name)}</b><small title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</small></p>
        <time>${item.time ? escapeHtml(formatTime(item.time)) : ''}</time>
      </button>`).join('');
    container.querySelectorAll('[data-recent-path]').forEach((button) => {
      button.addEventListener('click', () => openWorkspace(button.dataset.recentPath));
    });
  }

  async function openWorkspace(path) {
    if (!path) return;
    setSaveState('正在打开项目…', true);
    try {
      const [project, saved] = await Promise.all([
        api('/api/workspace/open', { method: 'POST', body: { path } }),
        api(`/api/projects/settings?path=${encodeURIComponent(path)}`).catch(() => ({})),
      ]);
      state.project = project;
      state.settings = saved?.settings || saved || {};
      if (saved?.output_path) state.settings.requested_output_path = saved.output_path;
      state.activeChapterId = project.chapters?.[0]?.id || '';
      state.selected.clear();
      applySavedSettings();
      renderProject();
      await loadAssets(true);
      monitorScan();
      loadRecent();
      setSaveState('参数会自动保存');
      toast(`已打开 ${project.name}`);
    } catch (error) {
      setSaveState('打开失败');
      toast(errorText(error), true);
    }
  }

  function applySavedSettings() {
    const settings = state.settings || {};
    const values = {
      versions: settings.versions ?? 1,
      fps: settings.fps ?? 30,
      crf: settings.crf ?? 6,
      'random-seed': settings.random_seed ?? '',
      'bgm-volume': Math.round(Number(settings.bgm_volume ?? 0.18) * 100),
      'bgm-same': String(settings.bgm_same ?? true),
      'bgm-start': settings.bgm_start_chapter ?? 1,
      'output-path': settings.requested_output_path || '',
    };
    Object.entries(values).forEach(([id, value]) => { if ($(id)) $(id).value = value; });
    if (settings.width && settings.height && $('aspect')) $('aspect').value = `${settings.width}x${settings.height}`;
    $('bgm-volume-value').textContent = `${$('bgm-volume').value}%`;
  }

  function renderProject() {
    if (!state.project) return;
    $('workspace-empty').hidden = true;
    $('workspace-active').hidden = false;
    $('project-name').textContent = state.project.name;
    $('project-source-badge').hidden = state.project.source_type !== 'copy_production';
    $('project-path').textContent = state.project.path;
    $('project-path').title = state.project.path;
    $('step-project').textContent = state.project.name;
    $('step-bgm').textContent = `${state.project.bgms?.length || 0} 首 BGM`;
    $('bgm-summary').textContent = `${state.project.bgms?.length || 0} 首 BGM`;
    renderChapters();
    renderRules();
    renderOverview();
    updateJobSummary();
    showScan(state.project.scan);
  }

  function renderChapters() {
    const chapters = state.project?.chapters || [];
    $('chapter-total').textContent = `${chapters.length} 个`;
    $('chapter-empty').hidden = Boolean(chapters.length);
    $('chapter-list').innerHTML = chapters.map((chapter, index) => `
      <article class="sc-chapter-row ${chapter.id === state.activeChapterId ? 'active' : ''} ${chapter.is_enabled ? '' : 'disabled'}"
        draggable="true" data-chapter-id="${chapter.id}" role="option" aria-selected="${chapter.id === state.activeChapterId}">
        <span class="sc-drag-handle" title="拖拽排序">⋮⋮</span><em>${String(index + 1).padStart(2, '0')}</em>
        <button class="sc-chapter-main" data-open-chapter="${chapter.id}"><b>${escapeHtml(chapter.name)}</b><small>${chapter.missing_count ? `⚠ ${chapter.missing_count} 丢失` : `${chapter.audio_count || 0} 配音`}</small></button>
        <strong>${chapter.visual_count || 0}</strong>
        <details class="sc-row-menu"><summary>•••</summary><div>
          <button data-chapter-action="rename">重命名</button><button data-chapter-action="copy">复制章节</button>
          <button data-chapter-action="clear">清空章节</button><button data-chapter-action="delete" class="danger">删除章节</button>
        </div></details>
      </article>`).join('');
    fillChapterTargets();
    bindChapterRows();
  }

  function bindChapterRows() {
    document.querySelectorAll('[data-open-chapter]').forEach((button) => {
      button.addEventListener('click', async () => {
        state.activeChapterId = button.dataset.openChapter;
        state.selected.clear();
        state.page = 1;
        renderChapters();
        renderRules();
        await loadAssets(true);
      });
    });
    document.querySelectorAll('.sc-chapter-row').forEach((row) => {
      row.addEventListener('dragstart', (event) => {
        event.dataTransfer.effectAllowed = 'move';
        if (event.target.closest('.sc-asset-card')) return;
        event.dataTransfer.setData('application/x-smartcut-chapter', row.dataset.chapterId);
      });
      row.addEventListener('dragover', (event) => { event.preventDefault(); row.classList.add('drag-over'); });
      row.addEventListener('dragleave', () => row.classList.remove('drag-over'));
      row.addEventListener('drop', async (event) => {
        event.preventDefault(); row.classList.remove('drag-over');
        const sourceChapter = event.dataTransfer.getData('application/x-smartcut-chapter');
        const assetIds = JSON.parse(event.dataTransfer.getData('application/x-smartcut-assets') || '[]');
        if (assetIds.length) return bulkAssets(state.libraryMode === 'pool' ? 'copy' : 'move', row.dataset.chapterId, assetIds);
        if (sourceChapter && sourceChapter !== row.dataset.chapterId) await reorderChapter(sourceChapter, row.dataset.chapterId);
      });
      row.querySelectorAll('[data-chapter-action]').forEach((button) => button.addEventListener('click', () => chapterAction(row.dataset.chapterId, button.dataset.chapterAction)));
    });
  }

  async function reorderChapter(sourceId, targetId) {
    const ids = state.project.chapters.map((item) => item.id);
    const from = ids.indexOf(sourceId);
    const to = ids.indexOf(targetId);
    if (from < 0 || to < 0) return;
    ids.splice(to, 0, ids.splice(from, 1)[0]);
    try {
      state.project = await api(`/api/workspace/projects/${state.project.id}/chapters/reorder`, { method: 'POST', body: { chapter_ids: ids } });
      renderProject();
      toast('章节顺序已保存');
    } catch (error) { toast(errorText(error), true); }
  }

  async function chapterAction(chapterId, action) {
    const chapter = state.project.chapters.find((item) => item.id === chapterId);
    if (!chapter) return;
    try {
      if (action === 'rename') {
        const name = prompt('章节名称', chapter.name)?.trim();
        if (!name || name === chapter.name) return;
        state.project = await api(`/api/workspace/chapters/${chapterId}`, { method: 'PATCH', body: { name } });
      } else if (action === 'copy') {
        const name = prompt('复制后的章节名称', `${chapter.name} 副本`)?.trim();
        if (!name) return;
        state.project = await api(`/api/workspace/chapters/${chapterId}/copy`, { method: 'POST', body: { name } });
      } else if (action === 'clear') {
        if (!confirm(`清空“${chapter.name}”中的素材引用？\n不会删除电脑或 NAS 上的原文件。`)) return;
        state.project = await api(`/api/workspace/chapters/${chapterId}/clear`, { method: 'POST' });
      } else if (action === 'delete') {
        if (!confirm(`删除章节“${chapter.name}”？\n仅删除 SmartCut 中的章节和素材关联，不会删除原文件。`)) return;
        state.project = await api(`/api/workspace/chapters/${chapterId}`, { method: 'DELETE' });
        if (state.activeChapterId === chapterId) state.activeChapterId = state.project.chapters?.[0]?.id || '';
      }
      state.selected.clear();
      renderProject();
      await loadAssets(true);
      toast('操作已保存，原素材未被删除');
    } catch (error) { toast(errorText(error), true); }
  }

  function fillChapterTargets() {
    const select = $('selection-target');
    if (!select) return;
    const options = (state.project?.chapters || []).filter((item) => state.libraryMode === 'pool' || item.id !== state.activeChapterId);
    select.innerHTML = '<option value="">选择目标章节</option>' + options.map((item) => `<option value="${item.id}">${escapeHtml(item.name)}</option>`).join('');
  }

  async function loadAssets(reset = false) {
    if (!state.project || (state.libraryMode === 'chapter' && !state.activeChapterId)) {
      state.assets = []; state.total = 0; state.pages = 1;
      renderLibrary(); return;
    }
    if (reset) { state.page = 1; state.assets = []; }
    const query = new URLSearchParams({
      search: $('asset-search').value,
      media_type: $('asset-type').value,
      status: $('asset-status').value,
      duration: $('asset-duration').value,
      sort: $('asset-sort').value,
      page: String(state.page),
      page_size: '60',
    });
    $('asset-grid').classList.add('loading');
    try {
      const endpoint = state.libraryMode === 'pool'
        ? `/api/workspace/projects/${state.project.id}/assets?${query}`
        : `/api/workspace/chapters/${state.activeChapterId}/assets?${query}`;
      const result = await api(endpoint);
      state.assets = reset ? result.items : [...state.assets, ...result.items];
      state.total = result.total; state.pages = result.pages;
      renderLibrary();
    } catch (error) { toast(errorText(error), true); }
    finally { $('asset-grid').classList.remove('loading'); }
  }

  function renderLibrary() {
    const chapter = currentChapter();
    const isPool = state.libraryMode === 'pool';
    $('library-kicker').textContent = isPool ? '全部章节素材 · 可拖到左侧章节' : '当前章节预览';
    $('active-chapter-name').textContent = isPool ? '素材总筛选池' : (chapter?.name || '请选择章节');
    $('active-chapter-count').textContent = `${state.total || (isPool ? 0 : chapter?.visual_count || 0)} 个素材`;
    document.querySelectorAll('[data-library-mode]').forEach((button) => button.classList.toggle('active', button.dataset.libraryMode === state.libraryMode));
    $('asset-total').textContent = `共 ${state.total} 个素材`;
    $('page-status').textContent = state.total ? `已显示 ${state.assets.length} / ${state.total}` : '';
    $('load-more').hidden = state.page >= state.pages;
    $('asset-empty').hidden = (!isPool && !chapter) || Boolean(state.assets.length) || Boolean(state.total);
    $('asset-empty-title').textContent = isPool ? '素材总筛选池还没有内容' : '这个章节还没有素材';
    $('asset-empty-copy').textContent = isPool ? '先选择左侧章节，再添加素材；素材只保存路径引用。' : '添加单个/多个素材，或直接引用一个素材文件夹。';
    $('asset-grid').className = `sc-asset-grid ${state.view === 'list' ? 'list' : ''}`;
    $('grid-view').classList.toggle('active', state.view === 'grid');
    $('list-view').classList.toggle('active', state.view === 'list');
    $('asset-grid').innerHTML = state.assets.map(assetCard).join('');
    bindAssetCards();
    renderSelection();
  }

  function assetCard(asset) {
    const missing = asset.metadata_status === '文件丢失';
    const isPool = state.libraryMode === 'pool';
    const thumb = asset.media_type === 'image'
      ? `<img loading="lazy" src="/api/workspace/assets/${asset.id}/stream" alt="">`
      : asset.thumbnail_path
        ? `<img loading="lazy" src="/api/workspace/assets/${asset.id}/thumbnail" alt="">`
        : `<div class="sc-thumb-placeholder"><span>${asset.media_type === 'audio' ? '♫' : '▶'}</span><small>${escapeHtml(asset.metadata_status || '等待缩略图')}</small></div>`;
    const chapterLabel = isPool
      ? `<small class="sc-asset-chapters" title="${escapeHtml((asset.chapter_names || []).join(' / '))}">${escapeHtml((asset.chapter_names || []).join(' / ') || '未加入章节')} · ${asset.assignment_count || 0} 处</small>`
      : `<small>${supportedLabels[asset.media_type] || asset.media_type} · ${asset.width && asset.height ? `${asset.width}×${asset.height}` : humanBytes(asset.size_bytes)}</small>`;
    const menu = isPool
      ? `<details class="sc-row-menu"><summary>⋮</summary><div><button data-asset-action="add-active">添加到当前章节</button><button data-asset-action="relink">重新定位</button></div></details>`
      : `<details class="sc-row-menu"><summary>⋮</summary><div><button data-asset-action="${asset.enabled ? 'disable' : 'enable'}">${asset.enabled ? '停用' : '启用'}</button><button data-asset-action="relink">重新定位</button><button data-asset-action="remove" class="danger">删除关联</button></div></details>`;
    return `<article class="sc-asset-card ${isPool ? 'pool-source' : ''} ${state.selected.has(asset.id) ? 'selected' : ''} ${asset.enabled ? '' : 'disabled'} ${missing ? 'missing' : ''}"
      data-asset-id="${asset.id}" draggable="true">
      <div class="sc-asset-thumb">${thumb}<button class="sc-asset-check" aria-label="选择素材">${state.selected.has(asset.id) ? '✓' : ''}</button>
        <span class="sc-duration">${humanDuration(asset.duration)}</span><button class="sc-preview-button" title="预览">▶</button>
        ${missing ? '<span class="sc-missing-badge">⚠ 文件丢失</span>' : ''}
      </div>
      <div class="sc-asset-info"><p><b title="${escapeHtml(asset.name)}">${escapeHtml(asset.name)}</b>${chapterLabel}</p>${menu}</div></article>`;
  }

  function bindAssetCards() {
    document.querySelectorAll('.sc-asset-card').forEach((card) => {
      const id = card.dataset.assetId;
      card.querySelector('.sc-asset-check').addEventListener('click', (event) => { event.stopPropagation(); toggleAsset(id); });
      card.querySelector('.sc-preview-button').addEventListener('click', (event) => { event.stopPropagation(); openPreview(id); });
      card.addEventListener('dblclick', () => openPreview(id));
      card.addEventListener('dragstart', (event) => {
        if (!state.selected.has(id)) { state.selected.clear(); state.selected.add(id); renderSelection(); }
        event.dataTransfer.effectAllowed = state.libraryMode === 'pool' ? 'copy' : 'move';
        event.dataTransfer.setData('application/x-smartcut-assets', JSON.stringify([...state.selected]));
      });
      card.querySelectorAll('[data-asset-action]').forEach((button) => button.addEventListener('click', async () => {
        const action = button.dataset.assetAction;
        if (action === 'add-active') return bulkAssets('copy', state.activeChapterId, [id]);
        if (action === 'relink') return openAssetPicker('relink', id);
        if (action === 'remove' && !confirm('从当前项目中移除这个素材引用？\n不会删除源文件。')) return;
        await bulkAssets(action, '', [id]);
      }));
    });
  }

  function toggleAsset(id) {
    state.selected.has(id) ? state.selected.delete(id) : state.selected.add(id);
    const card = document.querySelector(`.sc-asset-card[data-asset-id="${CSS.escape(id)}"]`);
    if (card) {
      card.classList.toggle('selected', state.selected.has(id));
      card.querySelector('.sc-asset-check').textContent = state.selected.has(id) ? '✓' : '';
    }
    renderSelection();
  }

  function renderSelection() {
    $('selection-bar').hidden = state.selected.size === 0;
    $('selected-count').textContent = state.selected.size;
    const isPool = state.libraryMode === 'pool';
    $('bulk-move').hidden = isPool;
    $('bulk-copy').textContent = isPool ? '添加到章节' : '复制到';
    $('bulk-enable').hidden = isPool;
    $('bulk-disable').hidden = isPool;
    $('bulk-remove').hidden = isPool;
    fillChapterTargets();
  }

  async function bulkAssets(action, target = '', ids = [...state.selected]) {
    if (!ids.length) return;
    if (['move', 'copy'].includes(action) && !target) { toast('请选择目标章节', true); return; }
    if (action === 'remove' && ids.length > 1 && !confirm(`移除选中的 ${ids.length} 个素材引用？\n不会删除原文件。`)) return;
    try {
      await api('/api/workspace/assets/bulk', { method: 'POST', body: { asset_ids: ids, action, target_chapter_id: target } });
      state.selected.clear();
      await reloadProject();
      await loadAssets(true);
      toast(action === 'remove' ? '素材引用已移除，原文件未删除' : action === 'copy' && state.libraryMode === 'pool' ? '已添加到章节，原素材和其他章节不受影响' : '素材操作已完成');
    } catch (error) { toast(errorText(error), true); }
  }

  async function reloadProject() {
    if (!state.project) return;
    state.project = await api(`/api/workspace/project?path=${encodeURIComponent(state.project.path)}`);
    if (!state.project.chapters.some((item) => item.id === state.activeChapterId)) state.activeChapterId = state.project.chapters?.[0]?.id || '';
    renderProject();
  }

  function renderRules() {
    const chapter = currentChapter();
    const controls = ['chapter-enabled', 'rule-pick-count', 'rule-repeat', 'rule-position', 'rule-mode', 'rule-remove-audio', 'rule-smart-duration', 'rule-distribution'];
    controls.forEach((id) => { $(id).disabled = !chapter; });
    document.querySelectorAll('input[name="pick-mode"]').forEach((input) => { input.disabled = !chapter; });
    $('rule-chapter-name').textContent = chapter?.name || '未选择章节';
    if (!chapter) return;
    $('chapter-enabled').checked = chapter.is_enabled;
    $('rule-pick-count').value = String(chapter.pick_count || 1);
    const mode = chapter.pick_mode || '随机';
    document.querySelectorAll('input[name="pick-mode"]').forEach((input) => { input.checked = input.value === mode; });
    $('rule-repeat').value = String(Boolean(chapter.allow_repeat));
    $('rule-position').value = chapter.position_mode || '固定位置';
    $('rule-mode').value = chapter.rules?.mode || '为配音填充画面';
    $('rule-remove-audio').checked = chapter.rules?.remove_audio !== false;
    $('rule-smart-duration').checked = chapter.rules?.smart_duration !== false;
    $('rule-distribution').value = chapter.rules?.distribution || '智能降重';
  }

  async function saveChapterRules() {
    const chapter = currentChapter();
    if (!chapter) return;
    const body = {
      is_enabled: $('chapter-enabled').checked,
      pick_count: Number($('rule-pick-count').value),
      pick_mode: document.querySelector('input[name="pick-mode"]:checked')?.value || '随机',
      allow_repeat: $('rule-repeat').value === 'true',
      position_mode: $('rule-position').value,
      rules: {
        mode: $('rule-mode').value,
        remove_audio: $('rule-remove-audio').checked,
        smart_duration: $('rule-smart-duration').checked,
        distribution: $('rule-distribution').value,
      },
    };
    setSaveState('正在保存…', true);
    try {
      state.project = await api(`/api/workspace/chapters/${chapter.id}`, { method: 'PATCH', body });
      renderChapters(); renderOverview(); updateJobSummary();
      setSaveState('已自动保存');
    } catch (error) { setSaveState('保存失败'); toast(errorText(error), true); }
  }

  function renderOverview() {
    const overview = state.project?.overview || {};
    $('overview-project').textContent = state.project?.name || '—';
    $('overview-chapters').textContent = overview.enabled_chapter_count ?? 0;
    $('overview-assets').textContent = overview.usable_assets ?? 0;
    $('overview-combinations').textContent = Number(overview.estimated_combinations || 0).toLocaleString('zh-CN');
    $('overview-duration').textContent = overview.estimated_duration_min != null ? `${Math.round(overview.estimated_duration_min)}–${Math.round(overview.estimated_duration_max)} 秒` : '—';
    $('overview-chapter-list').innerHTML = (state.project?.chapters || []).map((item, index) => `
      <div class="${item.is_enabled ? '' : 'disabled'}"><span>${String(index + 1).padStart(2, '0')}</span><b>${escapeHtml(item.name)}</b><em>${item.enabled_visual_count || 0} 条</em><small>${item.pick_mode || '随机'} ${item.pick_count || 1} 条</small></div>`).join('');
  }

  function updateJobSummary() {
    const overview = state.project?.overview || {};
    $('job-versions').textContent = $('versions').value || '1';
    $('job-chapters').textContent = overview.enabled_chapter_count || 0;
    $('job-assets').textContent = overview.usable_assets || 0;
    const ready = Boolean(state.project && Number(overview.enabled_chapter_count) && Number(overview.usable_assets) && $('output-path').value);
    $('start-job').disabled = !ready;
    $('submit-hint').textContent = !state.project ? '请先选择项目' : !$('output-path').value ? '请选择测试版输出目录' : !overview.usable_assets ? '没有可用的已启用素材' : '任务只写入测试版队列与输出目录';
  }

  function outputSettings() {
    const [width, height] = $('aspect').value.split('x').map(Number);
    const seed = $('random-seed').value.trim();
    return {
      versions: Number($('versions').value || 1), width, height,
      fps: Number($('fps').value || 30), crf: Number($('crf').value || 6),
      random_seed: seed === '' ? null : Number(seed),
      bgm_volume: Number($('bgm-volume').value || 0) / 100,
      bgm_same: $('bgm-same').value === 'true',
      bgm_start_chapter: Number($('bgm-start').value || 1),
    };
  }

  async function saveOutputSettings() {
    if (!state.project) return;
    clearTimeout(state.saveTimer);
    state.saveTimer = setTimeout(async () => {
      setSaveState('正在保存…', true);
      try {
        const settings = outputSettings();
        await api('/api/projects/settings', { method: 'PUT', body: { project_path: state.project.path, output_path: $('output-path').value, settings } });
        setSaveState('已自动保存');
      } catch (error) { setSaveState('保存失败'); toast(errorText(error), true); }
    }, 350);
    updateJobSummary();
  }

  async function startJob() {
    const errorNode = $('submit-error');
    errorNode.hidden = true;
    if (!state.project || !$('output-path').value) return;
    const body = { project_path: state.project.path, requested_output_path: $('output-path').value, ...outputSettings(), chapter_rules: {} };
    $('start-job').disabled = true; $('start-job').textContent = '正在创建任务…';
    try {
      const result = await api('/api/jobs', { method: 'POST', body });
      toast('混剪任务已创建');
      location.href = `/jobs?focus=${encodeURIComponent(result.job_id)}`;
    } catch (error) {
      errorNode.textContent = errorText(error); errorNode.hidden = false;
      $('start-job').disabled = false; toast(errorText(error), true);
    } finally { $('start-job').textContent = '开始混剪'; updateJobSummary(); }
  }

  function showScan(scan) {
    if (!scan) return;
    const running = ['等待扫描', '扫描中'].includes(scan.status);
    $('scan-banner').hidden = !running;
    $('scan-title').textContent = scan.status || '正在扫描素材';
    $('scan-message').textContent = scan.message || '正在准备…';
    const percent = scan.total ? Math.min(100, Math.round(scan.completed / scan.total * 100)) : 8;
    $('scan-progress').style.width = `${percent}%`;
  }

  function monitorScan() {
    clearTimeout(state.scanTimer);
    if (!state.project) return;
    const poll = async () => {
      try {
        const scan = await api(`/api/workspace/projects/${state.project.id}/scan`);
        showScan(scan);
        if (scan.running || ['等待扫描', '扫描中'].includes(scan.status)) {
          state.scanTimer = setTimeout(poll, 900);
        } else {
          await reloadProject(); await loadAssets(true);
          if (['失败', '扫描失败'].includes(scan.status)) toast(scan.message || '素材扫描失败', true);
          else toast(scan.message || '素材扫描完成');
        }
      } catch (error) { $('scan-banner').hidden = true; toast(errorText(error), true); }
    };
    poll();
  }

  async function refreshProject() {
    if (!state.project) return;
    try {
      await api(`/api/workspace/projects/${state.project.id}/refresh`, { method: 'POST' });
      monitorScan();
    } catch (error) { toast(errorText(error), true); }
  }

  async function createChapter() {
    if (!state.project) return;
    const name = prompt('新章节名称')?.trim();
    if (!name) return;
    try {
      state.project = await api(`/api/workspace/projects/${state.project.id}/chapters`, { method: 'POST', body: { name } });
      state.activeChapterId = state.project.chapters.at(-1)?.id || state.activeChapterId;
      renderProject(); await loadAssets(true); toast('章节已创建');
    } catch (error) { toast(errorText(error), true); }
  }

  async function openPathDialog(mode) {
    state.pathMode = mode;
    $('dialog-title').textContent = mode === 'project' ? '选择项目根目录' : '选择测试版输出目录';
    $('select-current').textContent = mode === 'project' ? '选择此项目' : '选择此输出目录';
    $('path-error').hidden = true;
    $('folder-search').value = '';
    $('path-dialog').showModal();
    await browsePath(mode === 'output' && $('output-path').value ? $('output-path').value : '');
  }

  async function browsePath(path = '') {
    const errorNode = $('path-error'); errorNode.hidden = true;
    $('folder-list').innerHTML = '<div class="sc-loading-row">正在读取目录…</div>';
    try {
      const data = await api(`/api/paths/browse${path ? `?path=${encodeURIComponent(path)}` : ''}`);
      state.pathData = data;
      $('path-current').textContent = data.current || '可访问的根目录';
      $('manual-path').value = data.current || path || '';
      renderPathRows();
      const status = await api('/api/paths/status').catch(() => null);
      if (status) {
        $('storage-overview-title').textContent = `${status.accessible_count}/${status.total_count} 个存储入口可用`;
        $('storage-overview-detail').textContent = `服务器账户：${status.windows_account}`;
      }
    } catch (error) {
      errorNode.textContent = errorText(error); errorNode.hidden = false;
      $('folder-list').innerHTML = '';
    }
  }

  function renderPathRows() {
    const data = state.pathData || {};
    const filter = $('folder-search').value.trim().toLowerCase();
    let rows = data.is_root_list ? (data.roots || []) : (data.folders || []);
    rows = rows.filter((item) => !filter || item.name.toLowerCase().includes(filter));
    $('folder-count').textContent = `${rows.length} 个目录`;
    const parent = data.parent ? `<button class="folder-row parent" data-path="${escapeHtml(data.parent)}"><span>↰</span><p><b>返回上一级</b><small>${escapeHtml(data.parent)}</small></p></button>` : '';
    $('folder-list').innerHTML = parent + rows.map((item) => `
      <button class="folder-row ${item.accessible === false ? 'locked' : ''}" data-path="${escapeHtml(item.path)}" ${item.accessible === false ? 'disabled' : ''}>
        <span>${item.accessible === false ? '⊘' : '▰'}</span><p><b>${escapeHtml(item.name)}</b><small>${escapeHtml(item.path)}${item.error ? ` · ${escapeHtml(item.error)}` : ''}</small></p><i>›</i>
      </button>`).join('') || '<div class="sc-loading-row">当前目录没有可显示的子文件夹</div>';
    $('folder-list').querySelectorAll('[data-path]').forEach((button) => button.addEventListener('click', () => browsePath(button.dataset.path)));
  }

  async function selectCurrentPath() {
    const path = state.pathData?.current || $('manual-path').value.trim();
    if (!path) { toast('请先打开一个目录', true); return; }
    $('path-dialog').close();
    if (state.pathMode === 'project') await openWorkspace(path);
    else { $('output-path').value = path; saveOutputSettings(); updateJobSummary(); }
  }

  async function openAssetPicker(mode, assetId = '') {
    const chapter = currentChapter();
    if (!chapter) { toast('请先选择章节', true); return; }
    state.pickerMode = mode;
    state.relinkAssetId = assetId;
    state.pickerSelected.clear();
    $('asset-picker-title').textContent = mode === 'folder' ? '添加素材文件夹' : mode === 'relink' ? '重新定位素材文件' : '添加素材';
    $('picker-confirm').textContent = mode === 'folder' ? '添加此文件夹' : mode === 'relink' ? '使用所选文件' : '添加所选素材';
    $('picker-search').value = '';
    $('asset-picker-dialog').showModal();
    const lastPath = localStorage.getItem('smartcut_asset_picker_path');
    await browsePicker(lastPath || state.pickerData?.current || state.project.path);
  }

  async function browsePicker(path) {
    $('picker-error').hidden = true;
    $('picker-list').innerHTML = '<div class="sc-loading-row">正在读取素材…</div>';
    try {
      state.pickerRootMode = false;
      state.pickerData = await api(`/api/workspace/files?path=${encodeURIComponent(path)}`);
      $('picker-current').value = state.pickerData.current;
      $('picker-parent').disabled = !state.pickerData.parent;
      $('picker-confirm').disabled = false;
      localStorage.setItem('smartcut_asset_picker_path', state.pickerData.current);
      state.pickerSelected.clear(); renderPickerRows();
    } catch (error) {
      $('picker-error').textContent = errorText(error); $('picker-error').hidden = false; $('picker-list').innerHTML = '';
    }
  }

  async function browsePickerRoots() {
    $('picker-error').hidden = true;
    $('picker-list').innerHTML = '<div class="sc-loading-row">正在读取本机磁盘、移动硬盘和 NAS…</div>';
    try {
      const data = await api('/api/paths/browse');
      state.pickerRootMode = true;
      state.pickerData = data;
      state.pickerSelected.clear();
      $('picker-current').value = '可访问的磁盘与共享目录';
      $('picker-parent').disabled = true;
      $('picker-confirm').disabled = true;
      renderPickerRows();
    } catch (error) {
      $('picker-error').textContent = errorText(error); $('picker-error').hidden = false; $('picker-list').innerHTML = '';
    }
  }

  function renderPickerRows() {
    const data = state.pickerData || { folders: [], files: [] };
    const filter = $('picker-search').value.trim().toLowerCase();
    if (state.pickerRootMode || data.is_root_list) {
      const roots = (data.roots || []).filter((item) => !filter || `${item.name} ${item.path}`.toLowerCase().includes(filter));
      $('picker-selection-count').textContent = `${roots.length} 个存储入口`;
      $('picker-list').innerHTML = roots.map((item) => `<button type="button" class="sc-picker-row folder ${item.accessible === false ? 'locked' : ''}" data-picker-root="${escapeHtml(item.path)}" ${item.accessible === false ? 'disabled' : ''}><span>${item.kind === 'network' || item.kind === 'nas' ? '⌁' : item.kind === 'removable' ? '▣' : '▰'}</span><p><b>${escapeHtml(item.name)}</b><small>${escapeHtml(item.path)}${item.error ? ` · ${escapeHtml(item.error)}` : ''}</small></p><i>›</i></button>`).join('') || '<div class="sc-loading-row">没有可访问的磁盘；请检查服务器存储设置</div>';
      $('picker-list').querySelectorAll('[data-picker-root]').forEach((button) => button.addEventListener('click', () => browsePicker(button.dataset.pickerRoot)));
      return;
    }
    const folders = data.folders.filter((item) => !filter || item.name.toLowerCase().includes(filter));
    const files = data.files.filter((item) => !filter || item.name.toLowerCase().includes(filter));
    $('picker-selection-count').textContent = `已选择 ${state.pickerSelected.size} 个`;
    $('picker-list').innerHTML = folders.map((item) => `<button type="button" class="sc-picker-row folder" data-picker-folder="${escapeHtml(item.path)}"><span>▰</span><p><b>${escapeHtml(item.name)}</b><small>文件夹</small></p><i>›</i></button>`).join('') +
      files.map((item) => `<button type="button" class="sc-picker-row file ${state.pickerSelected.has(item.path) ? 'selected' : ''}" data-picker-file="${escapeHtml(item.path)}"><span>${item.media_type === 'audio' ? '♫' : item.media_type === 'image' ? '▧' : '▶'}</span><p><b>${escapeHtml(item.name)}</b><small>${supportedLabels[item.media_type] || item.media_type} · ${humanBytes(item.size)}</small></p><i>${state.pickerSelected.has(item.path) ? '✓' : ''}</i></button>`).join('') || '<div class="sc-loading-row">当前目录没有受支持的素材</div>';
    $('picker-list').querySelectorAll('[data-picker-folder]').forEach((button) => button.addEventListener('click', () => browsePicker(button.dataset.pickerFolder)));
    $('picker-list').querySelectorAll('[data-picker-file]').forEach((button) => button.addEventListener('click', () => {
      const value = button.dataset.pickerFile;
      if (state.pickerMode === 'relink') state.pickerSelected = new Set([value]);
      else state.pickerSelected.has(value) ? state.pickerSelected.delete(value) : state.pickerSelected.add(value);
      renderPickerRows();
    }));
  }

  async function confirmPicker() {
    try {
      if (state.pickerMode === 'relink') {
        const path = [...state.pickerSelected][0];
        if (!path) throw new Error('请选择一个素材文件');
        await api(`/api/workspace/assets/${state.relinkAssetId}/relink`, { method: 'POST', body: { path } });
        $('asset-picker-dialog').close(); await loadAssets(true); toast('素材路径已更新'); return;
      }
      const paths = state.pickerMode === 'folder' ? [state.pickerData.current] : [...state.pickerSelected];
      if (!paths.length) throw new Error('请选择要添加的素材');
      await api(`/api/workspace/chapters/${state.activeChapterId}/assets`, { method: 'POST', body: { paths } });
      $('asset-picker-dialog').close(); monitorScan(); toast('已加入扫描队列，仅记录素材路径');
    } catch (error) { toast(errorText(error), true); }
  }

  async function openPreview(id) {
    try {
      const asset = await api(`/api/workspace/assets/${id}`);
      state.previewId = id; state.previewAsset = asset;
      $('preview-name').textContent = asset.name;
      const url = `/api/workspace/assets/${id}/stream`;
      $('preview-stage').innerHTML = asset.metadata_status === '文件丢失'
        ? '<div class="sc-preview-missing">⚠ 源文件不存在，请重新定位</div>'
        : asset.media_type === 'video' ? `<video controls autoplay src="${url}"></video>`
          : asset.media_type === 'audio' ? `<audio controls autoplay src="${url}"></audio>` : `<img src="${url}" alt="">`;
      $('preview-meta').innerHTML = [
        ['类型', supportedLabels[asset.media_type] || asset.media_type], ['时长', humanDuration(asset.duration)],
        ['分辨率', asset.width && asset.height ? `${asset.width} × ${asset.height}` : '—'], ['FPS', asset.fps ? Number(asset.fps).toFixed(2) : '—'],
        ['文件大小', humanBytes(asset.size_bytes)], ['文件路径', asset.source_path],
      ].map(([key, value]) => `<div><dt>${key}</dt><dd title="${escapeHtml(value)}">${escapeHtml(value)}</dd></div>`).join('');
      $('preview-dialog').showModal();
    } catch (error) { toast(errorText(error), true); }
  }

  function previewSibling(direction) {
    const index = state.assets.findIndex((item) => item.id === state.previewId);
    if (index < 0 || !state.assets.length) return;
    const next = (index + direction + state.assets.length) % state.assets.length;
    openPreview(state.assets[next].id);
  }

  function closePreview() { $('preview-stage').innerHTML = ''; $('preview-dialog').close(); }

  function bindEvents() {
    ['choose-project', 'change-project', 'edit-project'].forEach((id) => $(id)?.addEventListener('click', () => openPathDialog('project')));
    $('choose-output').addEventListener('click', () => openPathDialog('output'));
    $('show-storage-roots').addEventListener('click', () => browsePath(''));
    $('refresh-folders').addEventListener('click', () => browsePath(state.pathData?.current || ''));
    $('open-manual-path').addEventListener('click', () => browsePath($('manual-path').value.trim()));
    $('manual-path').addEventListener('keydown', (event) => { if (event.key === 'Enter') { event.preventDefault(); browsePath(event.target.value.trim()); } });
    $('folder-search').addEventListener('input', renderPathRows);
    $('select-current').addEventListener('click', selectCurrentPath);
    $('refresh-project').addEventListener('click', refreshProject);
    $('import-chapters').addEventListener('click', refreshProject);
    $('new-chapter').addEventListener('click', createChapter);
    $('chapter-more').addEventListener('click', () => { const chapter = currentChapter(); if (chapter) chapterAction(chapter.id, 'rename'); });
    $('add-files').addEventListener('click', () => openAssetPicker('files'));
    $('add-folder').addEventListener('click', () => openAssetPicker('folder'));
    document.querySelectorAll('[data-empty-action]').forEach((button) => button.addEventListener('click', () => openAssetPicker(button.dataset.emptyAction)));
    const reload = debounce(() => loadAssets(true));
    $('asset-search').addEventListener('input', reload);
    ['asset-type', 'asset-status', 'asset-duration', 'asset-sort'].forEach((id) => $(id).addEventListener('change', () => loadAssets(true)));
    $('grid-view').addEventListener('click', () => { state.view = 'grid'; localStorage.setItem('smartcut_asset_view', state.view); renderLibrary(); });
    $('list-view').addEventListener('click', () => { state.view = 'list'; localStorage.setItem('smartcut_asset_view', state.view); renderLibrary(); });
    $('load-more').addEventListener('click', () => { if (state.page < state.pages) { state.page += 1; loadAssets(false); } });
    $('clear-selection').addEventListener('click', () => { state.selected.clear(); renderLibrary(); });
    document.querySelectorAll('[data-bulk]').forEach((button) => button.addEventListener('click', () => bulkAssets(button.dataset.bulk, $('selection-target').value)));
    ['chapter-enabled', 'rule-pick-count', 'rule-repeat', 'rule-position', 'rule-mode', 'rule-remove-audio', 'rule-smart-duration', 'rule-distribution'].forEach((id) => $(id).addEventListener('change', saveChapterRules));
    document.querySelectorAll('input[name="pick-mode"]').forEach((input) => input.addEventListener('change', saveChapterRules));
    ['versions', 'aspect', 'fps', 'crf', 'random-seed', 'bgm-volume', 'bgm-same', 'bgm-start'].forEach((id) => $(id).addEventListener('input', () => {
      if (id === 'bgm-volume') $('bgm-volume-value').textContent = `${$('bgm-volume').value}%`;
      saveOutputSettings();
    }));
    $('start-job').addEventListener('click', startJob);
    $('picker-parent').addEventListener('click', () => state.pickerData?.parent ? browsePicker(state.pickerData.parent) : browsePickerRoots());
    $('picker-roots-button').addEventListener('click', browsePickerRoots);
    $('picker-search').addEventListener('input', renderPickerRows);
    $('picker-manual-button').addEventListener('click', () => { const path = prompt('输入完整文件夹路径', $('picker-current').value); if (path?.trim()) browsePicker(path.trim()); });
    $('picker-confirm').addEventListener('click', confirmPicker);
    document.querySelectorAll('[data-library-mode]').forEach((button) => button.addEventListener('click', async () => {
      state.libraryMode = button.dataset.libraryMode;
      localStorage.setItem('smartcut_library_mode', state.libraryMode);
      state.selected.clear(); state.page = 1;
      await loadAssets(true);
    }));
    $('preview-close').addEventListener('click', closePreview);
    $('preview-prev').addEventListener('click', () => previewSibling(-1));
    $('preview-next').addEventListener('click', () => previewSibling(1));
    $('preview-relink').addEventListener('click', () => { closePreview(); openAssetPicker('relink', state.previewId); });
    $('preview-copy-path').addEventListener('click', async () => { try { await navigator.clipboard.writeText(state.previewAsset?.source_path || ''); toast('文件路径已复制'); } catch { toast('复制失败', true); } });
    document.addEventListener('keydown', (event) => {
      if (!$('preview-dialog').open) return;
      if (event.key === 'Escape') { event.preventDefault(); closePreview(); }
      if (event.key === 'ArrowLeft') previewSibling(-1);
      if (event.key === 'ArrowRight') previewSibling(1);
      if (event.code === 'Space') { const media = $('preview-stage').querySelector('video,audio'); if (media) { event.preventDefault(); media.paused ? media.play() : media.pause(); } }
    });
  }

  async function init() {
    bindEvents();
    await loadRecent();
    const params = new URLSearchParams(location.search);
    const project = params.get('project');
    if (project) openWorkspace(project);
  }

  init();
})();
