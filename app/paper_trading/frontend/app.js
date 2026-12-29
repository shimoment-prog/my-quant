(() => {
  'use strict';

  const main = document.getElementById('main');
  const statusLabel = document.getElementById('server-state');
  const renameDialog = document.getElementById('rename-task-dialog');
  const renameInput = document.getElementById('rename-task-name');
  const renameError = document.getElementById('rename-task-error');
  const renameSave = document.getElementById('rename-task-save');
  const renameCancel = document.getElementById('rename-task-cancel');
  const folderDialog = document.getElementById('task-folder-dialog');
  const folderName = document.getElementById('task-folder-name');
  const folderTarget = document.getElementById('task-folder-target');
  const folderError = document.getElementById('task-folder-error');
  const folderDelete = document.getElementById('task-folder-delete');
  const folderCancel = document.getElementById('task-folder-cancel');
  const folderSave = document.getElementById('task-folder-save');
  const wecom = {
    dialog: document.getElementById('wecom-dialog'),
    forms: document.getElementById('wecom-forms'),
    close: document.getElementById('wecom-close'),
  };
  const STORAGE_KEY = 'paper-trading.selected-task';
  const COLLAPSED_FOLDERS_KEY = 'paper-trading.collapsed-folders';
  const KELTNER_DMI_STRATEGY = 'double_keltner_dmi_reversal';
  const liveDialog = document.getElementById('live-config-dialog');
  const liveForm = document.getElementById('live-config-form');
  const liveConfigEnvironment = document.getElementById('live-config-environment');
  const liveEnvironments = {demo: '合约测试环境', production: '正式子账户'};
  const liveSessions = Object.fromEntries(Object.keys(liveEnvironments).map(environment => [environment, {
    overview: null, detail: null, taskId: null, search: '', showArchived: false,
    request: 0, loading: false, action: false, chart: null,
  }]));
  const liveConnection = {
    dialog: document.getElementById('live-connection-dialog'),
    form: document.getElementById('live-connection-form'),
    environment: document.getElementById('live-connection-environment'),
    status: document.getElementById('live-connection-status'),
    fields: document.getElementById('live-connection-fields'),
    key: document.getElementById('live-api-key'),
    secret: document.getElementById('live-api-secret'),
    error: document.getElementById('live-connection-error'),
    close: document.getElementById('live-connection-close'),
    check: document.getElementById('live-connection-check'),
    save: document.getElementById('live-connection-save'),
    operation: null,
  };
  const liveStatusNames = {
    draft: '草稿', running: '运行中', waiting: '等待价格', paused: '暂停开仓',
    takeover: '人工接管', blocked: '待核对', recovering: '对账中', protecting: '挂保护单中',
    stopping: '停止中', closing: '平仓中', stopped: '已停止', archived: '已归档',
  };
  const emaStrategyDefaults = {prior_bars: 3, exit_model: 'rr15'};
  const dmiFields = [
    ['length', '肯特纳周期 · 根', 'min="2" max="500" step="1"'],
    ['inner_multiplier', '橙轨倍数', 'min="0.01" max="25" step="any"'],
    ['outer_multiplier', '蓝轨倍数', 'min="0.01" max="25" step="any"'],
    ['dmi_length', 'DMI / ADX 周期 · 根', 'min="2" max="100" step="1"'],
    ['max_adverse_di_points', '反向 DI 最大领先 · 点', 'min="0" max="100" step="any"'],
  ];
  const statusNames = {draft: '草稿', starting: '启动中', running: '运行中', paused: '已暂停', manual_paused: '手动暂停', connection_paused: '行情恢复中', ending: '结束中', stopped: '已结束', error: '异常'};
  const exitNames = {rr15: '固定 1.5R', trail_ema: '1.5R 后 EMA 追踪', ema_slow: '1.5R 后 EMA 变缓退出', ema_turn: '1.5R 后 EMA 转向退出'};
  const opNames = {gt: '大于 >', gte: '大于等于 ≥', lt: '小于 <', lte: '小于等于 ≤', cross_up: '上穿', cross_down: '下穿', between: '位于区间', bullish: 'K线收涨（阳线）', bearish: 'K线收跌（阴线）', wick_above: '整根K在线上方', wick_below: '整根K在线下方'};
  const sourceNames = {open: '开盘价', high: '最高价', low: '最低价', close: '收盘价', volume: '成交量'};
  const reasonNames = {stop: '止损', stop_loss: '止损', stop_gap: '跳空止损', target: '固定止盈', take_profit: '固定止盈', ema_slow_close: 'EMA变缓', ema_turn_close: 'EMA转向', manual_close: '手动平仓', manual_stop: '手动平仓并结束', close: '手动平仓', long_exit: '多单平仓条件', short_exit: '空单平仓条件'};
  const state = {
    bootstrap: null, tasks: [], view: 'task', taskId: null, detail: null,
    folders: null, collapsedFolders: new Set(), folderEdit: null,
    tab: 'trades', selectedTrade: null, taskRequest: 0, taskBusy: false,
    taskError: '', actionBusy: false, deletingTaskId: null, deletedTaskIds: new Set(), search: '', tradeFilter: 'all',
    showOscillator: true, showPositions: true, wizard: null, editor: null,
    charts: null, shellTaskId: null, tabSignature: null, tabUi: new Map(), history: null, focusRequest: 0,
    lastListRefresh: 0, lastBootstrapRefresh: 0, taskListRevision: 0,
    wecomConfigured: false, wecomRevision: 0, wecomOperation: null, wecomPending: new Set(),
    liveEnvironment: 'demo', liveConfig: null, wecomEnvironment: null,
    get live() { return liveSessions[this.liveEnvironment]; },
  };
  try { state.taskId = localStorage.getItem(STORAGE_KEY); } catch (_) { /* Storage is optional. */ }
  try {
    const stored = JSON.parse(localStorage.getItem(COLLAPSED_FOLDERS_KEY));
    if (Array.isArray(stored)) state.collapsedFolders = new Set(stored);
  } catch (_) { /* Storage is optional. */ }
  const clone = value => JSON.parse(JSON.stringify(value));
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const finite = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
  const number = (value, digits = 2) => finite(value) ? Number(value).toLocaleString('en-US', {minimumFractionDigits: digits, maximumFractionDigits: digits}) : '—';
  const price = value => finite(value) ? Number(value).toLocaleString('en-US', {maximumFractionDigits: 8}) : '—';
  const basisPoints = value => finite(value) ? `${price(value)} 基点（${price(Number(value) / 100)}%）` : '—';
  const signed = value => finite(value) ? `${Number(value) > 0 ? '+' : ''}${number(value)}` : '—';
  const pnlClass = value => finite(value) ? Number(value) > 0 ? 'positive' : Number(value) < 0 ? 'negative' : '' : '';
  const msDate = value => finite(value) && Number(value) > 0 ? new Intl.DateTimeFormat('zh-CN', {timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'}).format(new Date(Number(value))) : '—';
  const fullDate = value => finite(value) && Number(value) > 0 ? new Intl.DateTimeFormat('zh-CN', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'}).format(new Date(Number(value))) : '—';
  const statusBadge = (status, label = statusNames[status] || status || '未知') =>
    `<span class="status ${esc(status)}"><i class="status-dot" aria-hidden="true"></i>${esc(label)}</span>`;
  const liveStatusBadge = status => statusBadge(status, liveStatusNames[status] || status || '待核对');
  const displayStatus = task => {
    if ((task.end_requested || task.pause_reason === 'ending') && task.status !== 'stopped') return 'ending';
    if (task.status === 'paused') {
      if (task.pause_reason === 'manual' || task.manual_paused) return 'manual_paused';
      if (task.pause_reason === 'connection') return 'connection_paused';
    }
    return task.status;
  };
  const selectedOptions = (items, selected) => items.map(item => { const [value, label] = Array.isArray(item) ? item : [item, item]; return `<option value="${esc(value)}"${String(value) === String(selected) ? ' selected' : ''}>${esc(label)}</option>`; }).join('');
  const jsonBlock = object => `<pre class="json-block">${esc(JSON.stringify(object, null, 2))}</pre>`;
  const inputField = (label, name, value, attrs = '', hint = '') => `<label class="field"><span>${esc(label)}</span><input data-wizard="${esc(name)}" value="${esc(value)}" ${attrs}>${hint ? `<small>${esc(hint)}</small>` : ''}</label>`;
  const detailItem = (label, value, cls = '') => `<div class="detail-item ${cls}"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
  let toastTimer;
  let sidebarMarkup;

  function notify(message, error = false) {
    const toast = document.getElementById('toast');
    toast.textContent = message; toast.hidden = false; toast.classList.toggle('error', error);
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { toast.hidden = true; }, error ? 9000 : 5000);
  }

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 25000);
    try {
      const response = await fetch(path, {...options, cache: 'no-store', signal: controller.signal, headers: {'Content-Type': 'application/json', ...options.headers}});
      const contentType = response.headers.get('Content-Type') || '';
      const payload = contentType.includes('json') ? await response.json() : {error: await response.text()};
      if (!response.ok) throw new Error(payload.error || `请求失败（HTTP ${response.status}）`);
      return payload;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('后台响应超时，请检查服务与网络。');
      if (error instanceof TypeError) throw new Error('无法连接本地后台，请确认服务仍在运行。');
      throw error;
    } finally { clearTimeout(timer); }
  }

  function liveApi(path = '', options, environment = state.liveEnvironment) {
    return api(`/api/live${path}?environment=${encodeURIComponent(environment)}`, options);
  }

  function strategies() { return state.bootstrap?.strategies || []; }
  function strategyById(id) { return strategies().find(item => item.id === id); }
  function taskStrategy(task) { return task?.config?.strategy || task?.strategy || {}; }

  function codeRuleSummary(strategy, params = strategy?.params || {}) {
    if (strategy?.id === KELTNER_DMI_STRATEGY) {
      const adx = params.adx_enabled ? `ADX < ${params.adx_max}` : '关闭 ADX 过滤';
      return `周期 ${params.length} · 橙轨 ${params.inner_multiplier} · 蓝轨 ${params.outer_multiplier} · DMI ${params.dmi_length}（反向领先 ≤ ${params.max_adverse_di_points} 点）· ${adx} · 固定 1R`;
    }
    return `N=${params.prior_bars} · ${exitNames[params.exit_model] || params.exit_model || '—'}`;
  }

  function wizardDefaults(strategy) {
    if (strategy?.kind !== 'code') return {};
    return clone(strategy.params || emaStrategyDefaults);
  }

  function wizardDefaultInterval(strategy) {
    return strategy?.default_interval || '4h';
  }
  function canDeleteTask(data) { return Boolean(data?.task && ['draft', 'stopped'].includes(data.task.status) && !data.position && !data.pending_order); }
  function rememberTask() {
    try { if (state.taskId) localStorage.setItem(STORAGE_KEY, state.taskId); else localStorage.removeItem(STORAGE_KEY); } catch (_) { /* Optional preference. */ }
  }

  function folderKey(id, environment) {
    return environment ? `${environment}-${id}` : id;
  }

  function setFolderCollapsed(id, collapsed, environment = state.view === 'live' ? state.liveEnvironment : null) {
    const key = folderKey(id, environment);
    if (collapsed) state.collapsedFolders.add(key);
    else state.collapsedFolders.delete(key);
    try { localStorage.setItem(COLLAPSED_FOLDERS_KEY, JSON.stringify([...state.collapsedFolders])); }
    catch (_) { /* Storage is optional. */ }
  }

  function taskButton(task) {
    const strategy = taskStrategy(task), account = task.account || {};
    return `<button type="button" class="task-item" data-task-id="${esc(task.id)}" data-sidebar-key="task-${esc(task.id)}" aria-pressed="${state.view === 'task' && state.taskId === task.id}"><strong>${esc(task.name)}</strong><span class="task-meta">${esc(task.symbol)} · ${esc(task.interval)}${strategy.name ? ` · ${esc(strategy.name)}` : ''}</span><span class="task-state"><span class="${task.status === 'error' ? 'negative' : task.status === 'running' && !task.end_requested ? 'positive' : 'muted'}">${esc(statusNames[displayStatus(task)] || task.status)}</span>${finite(account.equity) ? `<span class="tabular">${number(account.equity)} U</span>` : ''}</span></button>`;
  }

  function liveTaskButton(task) {
    return `<button class="task-item" type="button" data-action="live-select" data-live-id="${esc(task.id)}"
      data-sidebar-key="${state.liveEnvironment}-${esc(task.id)}" aria-pressed="${task.id === state.live.taskId}">
      <strong>${esc(task.name)}</strong><span class="task-meta">${esc(task.symbol)} · ${esc(task.interval)}</span>
      <span class="task-state">${liveStatusBadge(task.status)}</span>
    </button>`;
  }

  function liveTaskControl(task) {
    return task.control || task.status;
  }

  function visibleLiveTasks(live, overview = live.overview) {
    return (overview?.tasks || []).filter(task => (liveTaskControl(task) === 'archived') === live.showArchived);
  }

  function renderSidebar() {
    const environment = state.view === 'live' ? state.liveEnvironment : null;
    const liveMode = Boolean(environment);
    const listing = liveMode ? state.live.overview : state;
    const archived = liveMode && state.live.showArchived;
    const tasks = liveMode ? visibleLiveTasks(state.live) : state.tasks;
    const folders = archived ? [] : listing?.folders || [];
    const renderTask = liveMode ? liveTaskButton : taskButton;
    const taskLabel = {production: '正式子账户任务', demo: '合约测试任务'}[environment] || '模拟任务';
    const search = liveMode ? state.live.search : state.search;
    const searchInput = document.getElementById('task-search');
    const library = document.getElementById('library-nav');
    const taskList = document.getElementById('task-list');
    document.getElementById('sidebar-title').textContent = archived ? '已归档任务' : liveMode ? taskLabel : '我的任务';
    document.getElementById('sidebar-account-note').textContent = liveMode ? '任务共用同一合约账户' : '每个任务拥有独立账户';
    document.getElementById('task-count').textContent = listing ? tasks.length : '—';
    document.getElementById('new-task').hidden = liveMode;
    document.getElementById('new-folder').hidden = archived || !Array.isArray(listing?.folders);
    library.hidden = liveMode;
    library.setAttribute('aria-pressed', state.view === 'library' || state.view === 'editor');
    document.getElementById('paper-nav').setAttribute('aria-pressed', !liveMode);
    for (const button of document.querySelectorAll('.app-header [data-environment]')) {
      button.setAttribute('aria-pressed', button.dataset.environment === environment);
    }
    taskList.setAttribute('aria-label', taskLabel);
    if (searchInput.value !== search) searchInput.value = search;
    searchInput.placeholder = liveMode ? '搜索本环境任务、币种…' : '搜索任务、币种…';
    searchInput.disabled = liveMode && !tasks.length && !folders.length;
    const query = search.trim().toLowerCase();
    const matches = task => `${task.name} ${task.symbol} ${task.interval} ${taskStrategy(task).name || ''}`.toLowerCase().includes(query);

    const groups = new Map(folders.map(folder => [folder.id, []]));
    const unfiled = [];
    for (const task of tasks) {
      const group = groups.get(task.folder_id);
      if (group) group.push(task);
      else unfiled.push(task);
    }
    const sections = [];
    for (const folder of folders) {
      const tasks = groups.get(folder.id);
      const nameMatches = folder.name.toLowerCase().includes(query);
      const visible = nameMatches ? tasks : tasks.filter(matches);
      if (query && !nameMatches && !visible.length) continue;
      const key = folderKey(folder.id, environment);
      const expanded = Boolean(query) || !state.collapsedFolders.has(key);
      const id = esc(folder.id), name = esc(folder.name);
      const content = visible.length ? visible.map(renderTask).join('') : '<p class="sidebar-empty">暂无任务</p>';
      sections.push(`<section class="task-folder"><div class="task-folder-heading"><button type="button" class="folder-toggle" data-action="toggle-folder" data-folder-id="${id}" data-sidebar-key="toggle-${esc(key)}" aria-controls="tasks-${id}" aria-expanded="${expanded}"${query ? ' disabled' : ''}><span class="folder-chevron" aria-hidden="true">›</span><span class="folder-label">${name}</span><span class="folder-count">${visible.length}</span></button><button type="button" class="folder-edit" data-action="edit-folder" data-folder-id="${id}" data-sidebar-key="edit-${esc(key)}" aria-label="编辑文件夹 ${name}">⋯</button></div><div id="tasks-${id}" class="folder-tasks"${expanded ? '' : ' hidden'}>${content}</div></section>`);
    }
    const loose = unfiled.filter(matches);
    if (loose.length) {
      if (folders.length) sections.push('<div class="unfiled-heading">未归类任务</div>');
      sections.push(...loose.map(renderTask));
    }
    let empty = liveMode ? (archived ? '当前环境暂无已归档任务。' : '当前环境暂无未归档任务。') :
      '还没有模拟任务。点击“新建”配置第一个任务。';
    if (!listing) empty = state.live.error ? '任务列表加载失败。' : '正在加载任务…';
    else if (query) empty = '没有匹配的任务或文件夹。';
    const archiveCount = liveMode ? (listing?.tasks || []).filter(task => liveTaskControl(task) === 'archived').length : 0;
    const archiveToggle = archived || archiveCount ? `<button class="button button-small live-archive-toggle" type="button"
      data-action="live-archive-toggle" data-sidebar-key="live-archive-toggle" aria-pressed="${archived}"${state.live.action ? ' disabled' : ''}>
      ${archived ? '返回任务列表' : `已归档任务（${archiveCount}）`}
    </button>` : '';
    const html = archiveToggle + (sections.join('') || `<p class="sidebar-empty">${empty}</p>`);
    taskList.classList.toggle('has-folders', Boolean(folders.length));
    setSidebarMarkup(taskList, html);
  }

  function setSidebarMarkup(taskList, html) {
    if (sidebarMarkup === html) return;
    const focused = taskList.contains(document.activeElement) && document.activeElement.dataset.sidebarKey;
    taskList.innerHTML = html;
    if (focused) taskList.querySelector(`[data-sidebar-key="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
    sidebarMarkup = html;
  }

  function renderEmpty(message = '') {
    destroyCharts(); state.shellTaskId = null;
    main.innerHTML = `<div class="page-empty"><span class="pill">独立账户 · 实时模拟</span><h1>${message ? '暂时无法连接后台' : '从一个模拟任务开始'}</h1><p>${esc(message || '选择策略、币种与周期，设置资金。各任务独立运行，图表和交易记录互不混用。')}</p><div class="actions">${message ? '<button class="button button-primary" data-action="refresh">重新连接</button>' : '<button class="button button-primary" data-action="new-task">＋ 创建模拟任务</button><button class="button" data-action="library">浏览策略库</button>'}</div></div>`;
  }

  async function bootstrap(initial = false) {
    const listRevision = state.taskListRevision;
    const wecomRevision = state.wecomRevision;
    try {
      const data = await api('/api/bootstrap');
      data.tasks = (data.tasks || []).filter(task => !state.deletedTaskIds.has(task.id));
      if (listRevision === state.taskListRevision) {
        state.tasks = data.tasks;
        state.folders = Array.isArray(data.folders) ? data.folders : null;
      }
      else data.tasks = state.tasks;
      state.bootstrap = data; state.lastBootstrapRefresh = Date.now();
      if (wecomRevision === state.wecomRevision) {
        state.wecomConfigured = data.notifications?.wecom_configured === true;
        updateWecomDialog();
        if (state.view === 'task' && state.detail) renderTab();
      }
      statusLabel.textContent = data.market?.error ? '后台已连接 · 行情目录待恢复' : '后台已连接 · 公开行情';
      statusLabel.classList.toggle('is-error', Boolean(data.market?.error));
      statusLabel.title = data.market?.error || '币安公开行情连接状态';
      renderSidebar();
      if (initial && state.view === 'task') {
        if (!state.tasks.some(task => task.id === state.taskId)) state.taskId = state.tasks[0]?.id || null;
        if (state.taskId) openTask(state.taskId); else renderEmpty();
      }
      return true;
    } catch (error) {
      statusLabel.textContent = '后台未连接'; statusLabel.classList.add('is-error'); statusLabel.title = error.message;
      if (initial && state.view === 'task') renderEmpty(error.message); else notify(error.message, true);
      return false;
    }
  }

  async function refreshTaskList() {
    const listRevision = state.taskListRevision;
    try {
      const data = await api('/api/tasks');
      if (listRevision !== state.taskListRevision) return;
      state.tasks = (data.tasks || []).filter(task => !state.deletedTaskIds.has(task.id));
      state.folders = Array.isArray(data.folders) ? data.folders : null;
      state.lastListRefresh = Date.now(); renderSidebar();
    } catch (_) { /* The selected task connection displays failures without replacing its last valid data. */ }
  }

  function openTask(id) {
    if (state.deletedTaskIds.has(id)) return;
    if (state.view === 'task' && state.taskId === id && state.detail) { loadTask(true); return; }
    leaveTaskView('task'); state.taskId = id; state.detail = null; state.taskError = '';
    state.selectedTrade = null; state.tab = 'trades'; state.taskRequest++; state.taskBusy = false;
    state.tabUi.clear(); state.focusRequest++; state.history = newHistory(id);
    state.shellTaskId = null; destroyCharts(); rememberTask(); renderSidebar();
    main.innerHTML = '<div class="page-empty"><span class="loading-dot"></span><h1>正在读取任务</h1><p>加载该任务的独立账户、图表与交易记录。</p></div>';
    loadTask(true);
  }

  async function loadTask(force = false) {
    if (!state.taskId || state.view !== 'task' || state.deletingTaskId === state.taskId || state.deletedTaskIds.has(state.taskId) || (state.taskBusy && !force)) return;
    const id = state.taskId, request = ++state.taskRequest; state.taskBusy = true;
    try {
      const data = await api(`/api/tasks/${encodeURIComponent(id)}`);
      if (request !== state.taskRequest || state.taskId !== id || state.view !== 'task') return;
      state.detail = data; state.taskError = '';
      updateTaskView();
    } catch (error) {
      if (request !== state.taskRequest || state.taskId !== id || state.view !== 'task') return;
      state.taskError = error.message;
      if (state.detail) updateTaskView();
      else main.innerHTML = `<div class="page-empty"><h1>任务暂时不可用</h1><p>${esc(error.message)}</p><button class="button" data-action="retry-task">重新读取</button></div>`;
    } finally { if (request === state.taskRequest) state.taskBusy = false; }
  }

  function taskShell() {
    saveTabUi(document.getElementById('tab-content'));
    destroyCharts();
    state.tabSignature = null;
    main.innerHTML = `<section id="task-header"></section><div id="task-notice" class="gap-small"></div><section id="kpi-grid" class="kpis" aria-label="当前任务账户摘要"></section><section class="panel chart-panel"><div class="chart-toolbar"><div><h3 id="chart-title"></h3><span id="chart-live-label" class="chart-live-label"></span></div><div class="chart-tools"><label class="checkbox-label"><input type="checkbox" data-toggle="positions" ${state.showPositions ? 'checked' : ''}>交易仓位</label><label id="oscillator-toggle" class="checkbox-label" hidden><input type="checkbox" data-toggle="oscillator" ${state.showOscillator ? 'checked' : ''}><span></span></label><button id="history-button" class="button button-small" data-action="chart-history">加载更早K线</button><button class="button button-small" data-action="chart-latest">返回最新</button></div></div><div id="chart-legend" class="chart-legend"></div><div id="history-status" class="chart-history-status" role="status"></div><div id="price-wrap" class="chart-price-wrap"><div id="price-chart" class="price-chart"></div><div id="chart-empty" class="chart-empty"><strong>等待真实行情</strong><span>启动任务后加载历史预热与实时K线。</span></div><svg id="trade-overlay" class="trade-overlay" aria-label="本任务多空交易仓位图"></svg></div><div id="rsi-wrap" class="rsi-wrap"><div id="rsi-chart" class="rsi-chart"></div></div><p class="chart-note">“信号”标记指向刚收盘的关键K；“成交多 / 成交空”标记对应实际开仓所在K，平仓另标“平”。K线标签为开盘时间，详情记录实际信号与成交时间。未收盘指标随行情变化，仅供预览；信号仍收盘确认。</p></section><div class="tabs" role="tablist" aria-label="任务详情">${[['trades', '交易明细'], ['account', '账户'], ['config', '规则与配置'], ['logs', '日志']].map(([id, label]) => `<button class="tab" id="tab-${id}" data-tab="${id}" role="tab" aria-controls="tab-content" aria-selected="${state.tab === id}">${label}</button>`).join('')}</div><section id="tab-content" class="tab-content" role="tabpanel" aria-labelledby="tab-${state.tab}"></section>`;
    createCharts();
  }

  function updateTaskView() {
    const data = state.detail, task = data.task, account = data.account || {}, strategy = taskStrategy(task);
    if (state.shellTaskId !== task.id) { state.shellTaskId = task.id; taskShell(); }
    const busy = state.actionBusy ? ' disabled' : '';
    const ending = Boolean(task.end_requested || task.pause_reason === 'ending');
    const manualPause = task.pause_reason === 'manual' || task.manual_paused;
    const connectionPause = task.status === 'paused' && task.pause_reason === 'connection' && !manualPause && !ending;
    const canForceStop = ['starting', 'running', 'paused', 'error'].includes(task.status);
    const restartable = task.status === 'stopped' && task.can_restart;
    let buttons = `<button class="button" data-action="copy-task"${busy}>复制配置</button>`;
    if (eligibleLiveSource(task)) buttons += `<button class="button" data-action="live-deploy"${busy}>部署到实盘</button>`;
    if (task.status === 'draft') buttons += `<button class="button" data-action="edit-draft"${busy}>继续配置</button><button class="button button-primary" data-action="task-start"${busy}>启动模拟</button>`;
    if ((task.status === 'running' || connectionPause) && !ending) buttons += `<button class="button" data-action="task-pause"${busy}>暂停模拟</button>`;
    if (task.status === 'paused' && !ending && !connectionPause) buttons += `<button class="button button-primary" data-action="task-resume"${busy}>恢复模拟</button>`;
    if (task.status === 'error' && !ending) buttons += `<button class="button" data-action="task-start"${busy}>重试连接 / 恢复初始化</button>`;
    if (['running', 'paused', 'error'].includes(task.status) && !ending) buttons += `<button class="button" data-action="task-stop"${busy}>结束任务</button>`;
    if (['running', 'paused', 'error'].includes(task.status) && (data.position || data.pending_order) && !data.pending_exit) {
      buttons += `<button class="button button-danger" data-action="task-close"${busy}>平仓并结束</button>`;
    }
    if (canForceStop) buttons += `<button class="button button-danger" data-action="task-force_stop"${busy}>强制结束</button>`;
    if (restartable) buttons += `<button class="button button-primary" data-action="task-restart"${busy}>重新启动</button>`;
    if (canDeleteTask(data)) buttons += `<button class="button button-danger" data-action="delete-task"${busy}>${state.deletingTaskId === task.id ? '正在删除…' : '删除任务'}</button>`;
    const folderButton = state.folders === null ? '' : `<button class="button button-small" type="button" data-action="move-task-folder"${busy}>移动到文件夹</button>`;
    document.getElementById('task-header').innerHTML = `<div class="eyebrow">独立模拟任务 / ${esc(task.symbol)} · ${esc(task.interval)}</div><div class="row"><div class="actions"><h1>${esc(task.name)}</h1>${statusBadge(displayStatus(task))}<button class="button button-small" type="button" data-action="rename-task"${busy}>改名</button>${folderButton}</div><div class="actions">${buttons}</div></div><p class="subtitle">${esc(strategy.name || '策略')} · v${esc(strategy.version || '—')} · ${strategy.kind === 'manual' ? '手动策略' : '代码策略'}${strategy.kind === 'code' && strategy.params ? ` · ${esc(codeRuleSummary(strategy))}` : ''} · ${task.started_at_ms ? `开始于 ${fullDate(task.started_at_ms)}` : '尚未启动'}</p>`;
    const connection = task.connection || {};
    let notice = '';
    if (state.taskError) notice = `<div class="notice error">页面与后台连接中断：${esc(state.taskError)} 下方保留最后一次成功读取的数据。</div>`;
    else if (task.status === 'draft') notice = '<div class="notice">这是已保存的草稿。启动后才会接收行情并等待新的实时交易信号；历史预热不会补开历史订单。</div>';
    else if (task.status === 'stopped') {
      const heading = task.stop_mode === 'force' ? '任务已强制结束。' : '任务已结束。';
      const stoppedAt = task.stopped_at_ms ? `结束时间 ${fullDate(task.stopped_at_ms)}。` : '';
      const checkpoint = task.stop_checkpoint_ms ? `计算保留至 ${fullDate(task.stop_checkpoint_ms)}。` : '';
      const preserved = data.position || data.pending_order ? '账户、持仓和待成交状态已保留。' : '账户和交易记录已保留。';
      const restart = restartable ? '重新启动后会从上次计算位置补算至今，再接回实时模拟。' : '';
      notice = `<div class="notice">${heading}${stoppedAt}${checkpoint}${preserved}${restart}</div>`;
    }
    else if (connectionPause) notice = `<div class="notice warning">${esc(connection.status === 'recovering' && connection.message ? connection.message : '行情恢复中，正在校验历史成交与 K 线并补算账户。')}</div>`;
    else if (task.status === 'paused' && manualPause && !ending) notice = '<div class="notice">模拟已暂停：账户、持仓和策略计算保留在暂停位置，图表可继续查看行情。点击“恢复模拟”后，会补算暂停期间的交易、费用和账户变动，再接回实时模拟。</div>';
    else if (connection.message || !['connected', 'live', 'ok', 'healthy', 'running'].includes(connection.status)) {
      const tone = task.status === 'error' || connection.status === 'error' ? 'error'
        : connection.status === 'connected' && connection.source?.startsWith('production_') ? '' : 'warning';
      notice = `<div class="notice ${tone}">${esc(connection.message || '正在等待或恢复行情。')}</div>`;
    }
    if (task.recovery_in_progress) {
      const progress = task.replay_progress;
      notice += `<div class="notice gap-small">${progress ? `本轮已处理 ${number(progress.quotes, 0)} 笔聚合成交，目标 ${msDate(progress.target_ms)}。` : ''} ${task.replay_cursor_ms ? `账户已保存至 ${msDate(task.replay_cursor_ms)}。` : ''} 重新恢复时从已保存位置继续。结束和平仓按操作时间生效。</div>`;
    }
    if (task.status !== 'stopped') {
      if (data.pending_order) notice += `<div class="notice gap-small">${manualPause && !ending ? '待成交订单保留在暂停位置，恢复时按历史价格顺序补算。' : '有模拟订单等待后续有效价格成交。信号价与最终模拟成交价可能不同。'}</div>`;
      if (data.pending_exit || (task.end_requested && data.position)) notice += `<div class="notice gap-small">${data.pending_exit ? '已请求平仓，等待下一笔有效实时报价。' : '已停止开新仓；现有持仓退出后结束任务。'}</div>`;
    }
    document.getElementById('task-notice').innerHTML = notice;
    document.getElementById('kpi-grid').innerHTML = [
      ['当前权益', account.equity, '余额 + 浮动盈亏', ''], ['账户余额', account.balance, '含已发生费用的资金余额', ''],
      ['已实现净盈亏', account.realized_pnl, '已平仓交易，扣除双边费用', pnlClass(account.realized_pnl)], ['浮动盈亏', account.unrealized_pnl, '未平仓仓位，不计入闭单胜率', pnlClass(account.unrealized_pnl)],
    ].map(([label, value, hint, cls]) => `<div class="kpi" title="${esc(hint)}"><span class="kpi-label">${label} · USDT</span><strong class="kpi-value ${cls}">${label.includes('盈亏') ? signed(value) : number(value)}</strong><small>${hint}</small></div>`).join('');
    document.getElementById('chart-title').textContent = `${task.symbol} · ${task.interval} · 策略运行周期`;
    document.getElementById('chart-live-label').textContent = `最近行情 ${msDate(task.last_quote_time_ms || connection.last_event_ms)} · 最近确认K ${msDate(task.last_bar_time_ms)}`;
    updateCharts(data);
    renderTab();
  }

  function renderTab() {
    if (!state.detail || !document.getElementById('tab-content')) return;
    for (const button of main.querySelectorAll('[data-tab]')) button.setAttribute('aria-selected', button.dataset.tab === state.tab);
    const container = document.getElementById('tab-content'); container.setAttribute('aria-labelledby', `tab-${state.tab}`);
    const data = state.detail;
    const quote = data.position ? [data.metadata?.last_price, data.metadata?.last_quote_timestamp_ms, data.task.connection?.status, data.task.recovery_in_progress, data.task.manual_paused, state.taskError] : null;
    const configInputs = [data.task.config, data.task.status, data.task.last_replay, data.task.replay_baseline_ms,
      data.task.wecom_enabled, state.wecomConfigured, state.wecomPending.has(data.task.id)];
    const relevant = state.tab === 'trades' ? [data.trades, data.position, quote, state.tradeFilter, state.selectedTrade] :
      state.tab === 'config' ? configInputs : state.tab === 'logs' ? data.logs : [data.account, data.equity, data.position];
    const signature = `${data.task.id}:${state.tab}:${JSON.stringify(relevant)}`;
    if (state.tabSignature === signature) return;
    saveTabUi(container);
    state.tabSignature = signature;
    container.dataset.uiOwner = `${data.task.id}:${state.tab}`;
    if (state.tab === 'trades') renderTrades(container);
    else if (state.tab === 'account') renderAccount(container);
    else if (state.tab === 'config') renderConfig(container);
    else renderLogs(container);
    restoreTabUi(container);
  }

  function elementUiKey(element) {
    if (element.dataset.uiKey) return element.dataset.uiKey;
    const scope = element.closest('[data-ui-scope]')?.dataset.uiScope || 'task';
    const detail = element.tagName === 'DETAILS' ? element : element.closest('details');
    const detailKey = detail ? detail.dataset.uiKey || `${scope}:${detail.querySelector('summary')?.textContent || ''}` : `${scope}:main`;
    return `${element.tagName}:${detailKey}:${element.classList.contains('table-wrap') ? 'table' : element.classList.contains('json-block') ? 'json' : 'detail'}`;
  }

  function saveTabUi(container) {
    const owner = container?.dataset.uiOwner;
    if (!owner || !owner.startsWith(`${state.taskId}:`)) return;
    const saved = state.tabUi.get(owner) || {details: new Map(), scroll: new Map()};
    for (const element of container.querySelectorAll('details')) saved.details.set(elementUiKey(element), element.open);
    for (const element of container.querySelectorAll('.table-wrap,.json-block')) saved.scroll.set(elementUiKey(element), {left: element.scrollLeft, top: element.scrollTop});
    state.tabUi.set(owner, saved);
  }

  function restoreTabUi(container) {
    const saved = state.tabUi.get(container.dataset.uiOwner); if (!saved) return;
    for (const element of container.querySelectorAll('details')) if (saved.details.has(elementUiKey(element))) element.open = saved.details.get(elementUiKey(element));
    for (const element of container.querySelectorAll('.table-wrap,.json-block')) {
      const position = saved.scroll.get(elementUiKey(element));
      if (position) { element.scrollLeft = position.left; element.scrollTop = position.top; }
    }
  }

  function currentTradeQuote(data = state.detail) {
    const value = data?.metadata?.last_price, time = data?.metadata?.last_quote_timestamp_ms;
    if (!finite(value) || Number(value) <= 0 || !finite(time) || Number(time) <= 0) return {value: null, time: null, label: '等待实时报价'};
    const label = state.taskError ? '最近报价 · 后台未连接' : data.task.manual_paused ? '账户暂停时价格' : data.task.connection?.status !== 'connected' || data.task.recovery_in_progress ? '最近报价 · 行情恢复中' : '最新报价';
    return {value: Number(value), time: Number(time), label};
  }

  function replayOrigin(origin) { return origin?.mode === 'historical_replay'; }
  function tradeReplayBadge(trade) {
    const parts = [];
    if (replayOrigin(trade.entry_origin)) parts.push('补算开仓');
    if (replayOrigin(trade.exit_origin)) parts.push('补算平仓');
    return parts.length ? `<span class="table-subtext">${parts.map(esc).join(' · ')}</span>` : '';
  }
  function tradeOriginDetails(trade) {
    const fields = [];
    for (const [label, origin] of [['开仓', trade.entry_origin], ['平仓', trade.exit_origin]]) {
      if (!replayOrigin(origin)) continue;
      fields.push(detailItem(`${label}来源`, `历史补算 · ${fullDate(origin.replayed_at_ms)}`));
      fields.push(detailItem(`${label}补算区间`, `${fullDate(origin.from_ms)} ～ ${fullDate(origin.through_ms)}`));
    }
    return fields.join('');
  }

  function renderTrades(container) {
    const data = state.detail;
    const quote = currentTradeQuote(data);
    let trades = [...(data.trades || [])];
    if (data.position && !trades.some(trade => trade.id === data.position.id)) trades.push({...data.position, status: 'open'});
    const filtered = trades.filter(trade => state.tradeFilter === 'all' || trade.status === state.tradeFilter).sort((a, b) => Number(b.entry_time_ms || 0) - Number(a.entry_time_ms || 0));
    container.innerHTML = `<div class="table-toolbar"><div class="actions"><h3>逐笔交易 <span class="muted">${trades.length}</span></h3><select aria-label="筛选交易状态" data-trade-filter>${selectedOptions([['all', '全部交易'], ['open', '持仓中'], ['closed', '已平仓']], state.tradeFilter)}</select></div><a class="button button-small" href="/api/tasks/${encodeURIComponent(data.task.id)}/trades.csv" download>导出 CSV</a></div>${filtered.length ? `<div class="table-wrap"><table><thead><tr>${['交易 / 方向', '开仓时间', '开仓价', '当前价格', '初始 / 当前止损', '止盈 / 激活价', '平仓时间', '平仓价 / 原因', '数量 / 保证金', '双边费用', '净盈亏 · U', '结果', '平仓后余额'].map(label => `<th>${label}</th>`).join('')}</tr></thead><tbody>${filtered.map(trade => {
      const open = trade.status === 'open' || !trade.exit_time_ms;
      const targetLabel = trade.target !== null && trade.target !== undefined ? price(trade.target) : `${price(trade.activation_level)}<span class="table-subtext">激活位 · 无固定止盈</span>`;
      const net = open ? null : trade.net_pnl;
      const currentPrice = open ? `${price(quote.value)}<span class="table-subtext">${esc(quote.label)}${quote.time ? ` · ${msDate(quote.time)}` : ''}</span>` : '—';
      return `<tr class="trade-row" data-trade-id="${esc(trade.id)}" tabindex="0" aria-selected="${state.selectedTrade === trade.id}"><td>#${esc(shortId(trade.id))}<span class="table-subtext ${trade.side === 'long' ? 'positive' : 'negative'}">${trade.side === 'long' ? '做多' : '做空'}${open ? ' · 持仓中' : ''}</span>${tradeReplayBadge(trade)}</td><td>${msDate(trade.entry_time_ms)}</td><td>${price(trade.entry_fill)}<span class="table-subtext">信号 ${price(trade.entry_reference)}</span></td><td>${currentPrice}</td><td>${price(trade.initial_stop)}<span class="table-subtext">当前 ${price(trade.stop ?? trade.initial_stop)}</span></td><td>${targetLabel}</td><td>${open ? '—' : msDate(trade.exit_time_ms)}</td><td>${open ? '—' : price(trade.exit_fill)}<span class="table-subtext">${open ? '持仓中' : esc(reasonNames[trade.exit_reason] || trade.exit_reason || '—')}</span></td><td>${price(trade.quantity)}<span class="table-subtext">${number(trade.margin_used)} U</span></td><td>${number(Number(trade.entry_fee || 0) + Number(trade.exit_fee || 0), 4)}</td><td class="${pnlClass(net)}">${open ? '未结算' : signed(net)}</td><td class="${pnlClass(net)}">${open ? '持仓中' : finite(net) ? Number(net) > 0 ? 'Win' : Number(net) < 0 ? 'Loss' : 'Flat' : '—'}</td><td>${open ? '—' : number(trade.balance_after)}</td></tr>`;
    }).join('')}</tbody></table></div>` : '<div class="panel empty"><h3>当前没有交易记录</h3><p>任务运行后，满足策略条件才会产生实时模拟订单。</p></div>'}<p class="form-note">Win / Loss 以已平仓净盈亏判断；持仓中的浮动盈亏单独展示，不计入胜率。历史补算开仓和平仓分别标注。点击交易行定位图表。</p><div id="trade-detail"></div>`;
    const selected = trades.find(trade => trade.id === state.selectedTrade);
    if (selected) renderTradeDetail(selected);
  }

  function shortId(id) { const text = String(id ?? ''); return text.length > 12 ? text.slice(-8) : text; }

  function renderTradeDetail(trade) {
    const node = document.getElementById('trade-detail'); if (!node) return;
    node.dataset.uiScope = trade.id;
    const history = trade.stop_history || [];
    const quote = currentTradeQuote(), open = trade.status === 'open' || !trade.exit_time_ms;
    const liveDetails = open ? `${detailItem('当前价格', price(quote.value))}${detailItem(quote.label, fullDate(quote.time))}` : '';
    node.innerHTML = `<section class="details-panel"><div class="row"><h3>#${esc(shortId(trade.id))} · ${trade.side === 'long' ? '多单' : '空单'}明细</h3><button class="button button-small" data-action="focus-trade">定位K线</button></div><div class="detail-grid">${detailItem('信号确认时间', fullDate(trade.signal_time_ms))}${detailItem('模拟开仓时间', fullDate(trade.entry_time_ms))}${detailItem('信号参考价', price(trade.entry_reference))}${detailItem('模拟开仓价', price(trade.entry_fill))}${liveDetails}${detailItem('初始止损 / 当前止损', `${price(trade.initial_stop)} / ${price(trade.stop ?? trade.initial_stop)}`)}${detailItem('固定止盈', trade.target == null ? '无固定止盈' : price(trade.target))}${detailItem('退出激活价', price(trade.activation_level))}${detailItem('数量 / 名义金额', `${price(trade.quantity)} / ${number(trade.entry_notional)} U`)}${detailItem('平仓时间', fullDate(trade.exit_time_ms))}${detailItem('模拟平仓价 / 原因', `${price(trade.exit_fill)} / ${reasonNames[trade.exit_reason] || trade.exit_reason || '持仓中'}`)}${detailItem('开仓费 / 平仓费', `${number(trade.entry_fee, 4)} / ${number(trade.exit_fee, 4)} U`)}${detailItem('毛盈亏 / 净盈亏', `${signed(trade.gross_pnl)} / ${signed(trade.net_pnl)} U`)}${tradeOriginDetails(trade)}</div>${history.length ? `<details class="gap-small"><summary>查看止损变化（按生效时间展示）</summary><div class="table-wrap gap-small"><table><thead><tr><th>生效时间</th><th>止损价</th><th>原因</th></tr></thead><tbody>${history.map(item => `<tr><td>${msDate(stopTime(item, trade.entry_time_ms))}</td><td>${price(item.stop)}</td><td>${esc(item.reason || '止损更新')}</td></tr>`).join('')}</tbody></table></div></details>` : ''}<details class="gap-small"><summary>查看完整信号条件与指标审计</summary>${jsonBlock(trade.audit || {message: '此笔交易没有附加条件审计。'})}</details></section>`;
  }

  function renderAccount(container) {
    const account = state.detail.account || {};
    const stats = [['初始本金 · U', number(account.initial_capital)], ['占用保证金 · U', number(account.margin_used)], ['可用资金 · U', number(account.available_balance)], ['累计费用 · U', number(account.fees_paid, 4)], ['已平仓 / 盈利 / 亏损', `${account.closed_count ?? '—'} / ${account.winning_count ?? '—'} / ${account.losing_count ?? '—'}`], ['闭单胜率', finite(account.win_rate) ? `${number(account.win_rate)}%` : '—'], ['权益收益率', finite(account.return_percent) ? `${signed(account.return_percent)}%` : '—'], ['最大回撤', finite(account.max_drawdown_percent) ? `${number(account.max_drawdown_percent)}%` : '—']];
    if (!container.querySelector('#account-stats')) container.innerHTML = '<div id="account-stats" class="stats-grid"></div><section class="panel gap"><h3>当前任务权益曲线</h3><div id="equity-chart" class="equity-chart"></div><p class="form-note">仅包含该任务的账户记录；回撤采样口径见“规则与配置”。</p></section><div id="account-position"></div>';
    document.getElementById('account-stats').innerHTML = stats.map(([label, value]) => `<div class="stat-card"><span>${label}</span><strong>${esc(value)}</strong></div>`).join('');
    document.getElementById('account-position').innerHTML = state.detail.position ? `<details class="panel gap"><summary>当前持仓详情</summary>${jsonBlock(state.detail.position)}</details>` : '<p class="form-note">当前没有未平仓仓位。</p>';
    drawEquity();
  }

  function wecomTaskPanel(task) {
    const busy = state.wecomPending.has(task.id);
    const status = state.wecomConfigured ? '机器人已配置。' : '请先配置机器人地址，启用的任务才会推送。';
    return `<section class="panel gap" aria-labelledby="task-wecom-heading">
      <div class="row">
        <h3 id="task-wecom-heading">企微交易推送</h3>
        <button class="button button-small" type="button" data-action="wecom-settings">机器人设置</button>
      </div>
      <label class="checkbox-label gap-small" aria-describedby="task-wecom-status">
        <input type="checkbox" data-wecom-task ${task.wecom_enabled ? 'checked' : ''} ${busy ? 'disabled' : ''}>
        推送本任务的模拟开仓信号
      </label>
      <p class="form-note" id="task-wecom-status" role="status">${busy ? '正在保存…' : status}</p>
    </section>`;
  }

  function renderConfig(container) {
    const task = state.detail.task, config = task.config || {}, strategy = config.strategy || {}, account = config.account || {};
    container.innerHTML = `<section class="panel"><div class="row"><h3>本次运行配置快照</h3><button class="button button-small" data-action="${task.status === 'draft' ? 'edit-draft' : 'copy-task'}">${task.status === 'draft' ? '编辑草稿' : '复制为新任务调整'}</button></div><dl class="summary-list gap"><dt>策略</dt><dd>${esc(strategy.name || strategy.id)} · v${esc(strategy.version || '—')} · ${strategy.kind === 'manual' ? '网页手动编排' : '代码接入'}</dd>${strategy.kind === 'code' ? `<dt>交易规则</dt><dd>${esc(codeRuleSummary(strategy))}</dd>` : ''}<dt>币种 / 周期</dt><dd>${esc(task.symbol)} / ${esc(task.interval)}</dd><dt>本金</dt><dd>${number(account.initial_capital)} USDT · 当前任务独享</dd><dt>每笔配置</dt><dd>${account.sizing === 'notional' ? '名义金额' : '保证金'} ${number(account.order_amount)} USDT × ${price(account.leverage)} 倍杠杆</dd><dt>手续费 / 滑点</dt><dd>单边 ${price(account.fee_percent)}% / ${price(account.slippage_ticks)} ticks</dd><dt>创建 / 启动</dt><dd>${fullDate(task.created_at_ms)} / ${fullDate(task.started_at_ms)}</dd></dl><details class="gap"><summary>查看完整规则及参数快照</summary>${jsonBlock(config)}</details></section>${wecomTaskPanel(task)}<section class="panel gap"><h3>模拟成交与统计口径</h3><p class="subtitle">${esc(state.bootstrap?.app?.execution_note || '收盘确认信号后，使用后续有效实时报价模拟成交。')}</p><ul class="form-note"><li>以实际收到的交易价格事件检查止盈止损；信号参考价与模拟成交价分别记录。</li><li>历史K线用于预热；不将启动之前的历史交易记作实时模拟交易。</li><li>单边手续费与滑点按该任务配置计入；当前模型未计永续资金费、标记价触发及强平。</li><li>开仓保证金与杠杆通过仓位数量体现，盈亏不会再次乘以杠杆。</li><li>休眠、断线、重启或手动恢复模拟后，按真实历史聚合成交与K线顺序补算交易、费用、持仓、余额和权益；分段校验并保存账户。暂停冻结已保存位置，恢复仍会补算暂停期间的策略交易。</li><li>历史成交缺失时保持恢复中并重试，不用K线高低价猜测触价顺序。补算交易保留来源和补算时间；旧版已经跳过的缺口不静默覆盖。</li></ul>${task.last_replay ? `<p class="form-note">最近历史补算：${fullDate(task.last_replay.from_ms)} ～ ${fullDate(task.last_replay.through_ms)}，${number(task.last_replay.quotes, 0)} 笔聚合成交、${number(task.last_replay.bars, 0)} 根K线；完成于 ${fullDate(task.last_replay.completed_at_ms)}。</p>` : ''}${task.replay_baseline_ms ? `<p class="form-note">账户补算基线：${fullDate(task.replay_baseline_ms)}。旧版已跳过的缺口若需重建，应另建隔离回测，不叠加改写当前账户。</p>` : ''}${state.detail.metadata ? `<details class="gap-small"><summary>数据来源、运行与统计元信息</summary>${jsonBlock(state.detail.metadata)}</details>` : ''}</section>`;
  }

  const recoveryRetryTypes = new Set(['start_retry', 'recovery_retry']);
  const hasRetryCount = log => Object.hasOwn(log.data || {}, 'retry_count');
  const logUiKey = log => `log-${log.id ?? `${log.time_ms}-${log.type}-${log.message}`}`;
  const logDisplayTime = log => log.data?.last_failure_ms ?? log.time_ms;

  function groupRecoveryLogs(logs) {
    const groups = [];
    for (const log of logs) {
      const previous = groups.at(-1)?.[0];
      const error = log.data?.error;
      if (recoveryRetryTypes.has(log.type) && typeof error === 'string' && error &&
          !hasRetryCount(log) && log.type === previous?.type &&
          error === previous.data?.error && !hasRetryCount(previous)) {
        groups.at(-1).push(log);
      } else {
        groups.push([log]);
      }
    }
    return groups;
  }

  function renderLogGroup(group) {
    const log = group[0];
    const oldest = group.at(-1);
    const data = log.data || {};
    const aggregated = recoveryRetryTypes.has(log.type) && hasRetryCount(log);
    const legacyGroup = group.length > 1;
    const lastFailure = logDisplayTime(log);
    const message = aggregated && (data.resolved_at_ms || data.interrupted_at_ms)
      ? log.message.replace(/，\d+\s*秒后自动重试$/, '') : log.message;
    const hasSummary = aggregated || legacyGroup;
    const summary = hasSummary ? [
      data.error ? `原因 ${data.error}` : '',
      `失败 ${aggregated ? data.retry_count : group.length} 次`,
      `首次失败 ${fullDate(aggregated ? data.first_failure_ms ?? oldest.time_ms : oldest.time_ms)}`,
      `最近失败 ${fullDate(lastFailure)}`,
      data.checkpoint_ms ? `补算断点 ${fullDate(data.checkpoint_ms)}` : '',
      data.resolved_at_ms ? `已恢复 ${fullDate(data.resolved_at_ms)}` : '',
      data.interrupted_at_ms ? `已中断 ${fullDate(data.interrupted_at_ms)}` : '',
    ].filter(Boolean).join(' · ') : '';
    const details = legacyGroup
      ? `<summary>查看 ${group.length} 条原始记录</summary>${group.map(event =>
          `<div class="gap-small"><time>${fullDate(event.time_ms)}</time><p>${esc(event.message)}</p>
            <pre class="json-block" data-ui-key="${esc(logUiKey(event))}-data">${esc(JSON.stringify(event.data, null, 2))}</pre></div>`).join('')}`
      : Object.keys(data).length ? `<summary>事件数据</summary>${jsonBlock(data)}` : '';
    return `<article class="log-item"><time>${msDate(lastFailure)}</time><span class="log-type">${esc(log.type)}</span>
      <p>${esc(message)}${summary ? `<br><span class="muted">${esc(summary)}</span>` : ''}</p>
      ${details ? `<details data-ui-key="${esc(logUiKey(oldest))}">${details}</details>` : ''}</article>`;
  }

  function renderLogs(container) {
    const logs = state.detail.logs || [];
    const groups = groupRecoveryLogs(logs);
    const shown = groups.length === logs.length ? `最近 ${logs.length} 条` : `最近 ${logs.length} 条，合并显示 ${groups.length} 条`;
    container.innerHTML = `<div class="row"><h3>本任务运行日志</h3><span class="muted" style="font-size:11px">${shown}</span></div>
      <div class="log-list gap-small">${groups.length ? groups.map(renderLogGroup).join('') :
        '<div class="empty">当前没有运行日志。启动后的行情、信号与订单事件将显示在这里。</div>'}</div>`;
  }

  function renderLibrary() {
    leaveTaskView('library'); renderSidebar();
    main.innerHTML = `<div class="eyebrow">策略库 / 可复用规则</div><div class="row"><h1>保存规则，独立验证</h1><button class="button button-primary" data-action="new-strategy">＋ 创建简单策略</button></div><p class="subtitle">手动策略用普通表单编排；复杂策略通过代码接入。每次运行固定自己的规则快照。</p><div class="library-grid gap">${strategies().map(strategy => `<section class="panel strategy-card"><div><span class="pill">${strategy.kind === 'manual' ? '手动策略' : '代码部署'} · v${esc(strategy.version)}</span></div><h3>${esc(strategy.name)}</h3><p>${esc(strategy.description || (strategy.kind === 'manual' ? manualSummary(strategy.definition) : '已接入的代码策略，在创建任务时配置公开参数。'))}</p><div class="actions"><button class="button button-primary" data-use-strategy="${esc(strategy.id)}">创建模拟任务</button>${strategy.kind === 'manual' ? `<button class="button" data-edit-strategy="${esc(strategy.id)}">${strategy.id.startsWith('builtin_') ? '编辑并另存' : '编辑为新版本'}</button>` : ''}<button class="button button-small" data-inspect-strategy="${esc(strategy.id)}">规则详情</button></div><div id="strategy-detail-${esc(strategy.id)}" hidden></div></section>`).join('') || '<div class="panel empty">策略库暂时没有已保存的策略。可以先创建简单策略。</div>'}</div><section class="notice gap">“同向交叉关键K”保留交叉前连续同向、交叉后等待关键K及分阶段退出，使用代码模板。手动编辑器中的同根交叉条件不是这套复杂策略的替代品。</section>`;
  }

  function leaveTaskView(view) {
    if (state.view === 'live' && view !== 'live') {
      state.live.request++;
      state.live.loading = false;
      clearLiveChart();
    }
    state.view = view;
    if (view !== 'live') main.setAttribute('aria-label', '模拟交易工作区');
    document.getElementById('workspace-footer').textContent = view === 'live'
      ? '币安 U 本位永续 · 北京时间 UTC+8' : '公开行情 · 独立模拟资金 · 北京时间 UTC+8';
    state.taskRequest++;
    state.taskBusy = false;
    state.shellTaskId = null;
    destroyCharts();
  }

  function eligibleLiveSource(task) {
    return task?.interval === '1h' && taskStrategy(task).id === KELTNER_DMI_STRATEGY && task.status !== 'draft';
  }

  function openLive(id = state.live.taskId) {
    main.setAttribute('aria-label', `${liveEnvironment()}工作区`);
    if (state.view !== 'live') {
      leaveTaskView('live');
      main.innerHTML = `
        <section id="live-account"></section>
        <section id="live-task-detail" aria-label="实盘任务详情"></section>`;
    }
    if (id !== state.live.taskId) {
      clearLiveChart();
      state.live.detail = null;
    }
    state.live.taskId = id;
    renderLive();
    loadLive(true);
  }

  function switchLiveEnvironment(environment, id) {
    if (!Object.hasOwn(liveEnvironments, environment)) return;
    if (id) liveSessions[environment].showArchived = false;
    if (environment === state.liveEnvironment) {
      if (state.view !== 'live' || id !== undefined) openLive(id);
      return;
    }
    state.live.request++;
    state.live.loading = false;
    clearLiveChart();
    document.getElementById('live-task-detail')?.replaceChildren();
    state.liveEnvironment = environment;
    openLive(id);
  }

  async function loadLive(force = false) {
    const environment = state.liveEnvironment;
    const live = state.live;
    if (state.view !== 'live' || (!force && (live.loading || live.action))) return;
    const request = ++live.request;
    const id = live.taskId;
    live.loading = true;
    const current = () => request === live.request && state.view === 'live' && state.liveEnvironment === environment;
    try {
      const overview = await liveApi('', undefined, environment);
      if (!current()) return;
      if (overview.environment !== environment) throw new Error('后台返回的执行环境与当前选择不符，请刷新或重启服务。');
      const tasks = visibleLiveTasks(live, overview);
      const selected = tasks.some(task => task.id === id) ? id : tasks[0]?.id || null;
      if (selected !== live.taskId) {
        clearLiveChart();
        live.detail = null;
        live.taskId = selected;
      }
      live.overview = overview;
      live.error = '';
      renderLive();
      if (liveConnection.dialog.open) renderLiveConnection();
      if (wecom.dialog.open && state.wecomEnvironment === environment) updateWecomDialog();
      if (!selected) return;
      const detail = await liveApi(`/tasks/${encodeURIComponent(selected)}`, undefined, environment);
      if (!current() || live.taskId !== selected) return;
      live.detail = detail;
      renderLive();
    } catch (error) {
      if (!current()) return;
      live.error = error.message;
      renderLive();
    } finally {
      if (request === live.request) live.loading = false;
    }
  }

  function liveEnvironment(environment = state.liveEnvironment) {
    return `币安${liveEnvironments[environment]}`;
  }

  const connectionStatuses = {
    unconfigured: ['API 未配置', ''],
    available: ['API 可用', 'positive'],
    unavailable: ['API 不可用', 'negative'],
    unchecked: ['API 待验证', 'warning-text'],
  };

  function connectionInfo(environment = state.liveEnvironment) {
    const overview = state.live.overview;
    return overview?.api_connections?.[environment] ||
      (environment === overview?.environment ? overview?.api_connection : null);
  }

  function clearLiveConnectionFields() {
    liveConnection.key.value = '';
    liveConnection.secret.value = '';
  }

  function renderLiveConnection() {
    const info = connectionInfo(liveConnection.environment.value);
    const canConfigure = info?.can_configure === true;
    const busy = Boolean(liveConnection.operation);
    const [label, tone] = connectionStatuses[info?.status] || ['正在读取 API 状态', ''];
    const source = {keychain: '系统钥匙串', environment: '服务端环境变量'}[info?.source];
    const parts = [
      label,
      info?.message,
      source ? `凭据来源 ${source}` : '',
      info?.checked_ms ? `上次验证 ${fullDate(info.checked_ms)}` : '',
    ].filter(Boolean);
    liveConnection.status.textContent = parts.join(' · ');
    liveConnection.status.className = `notice gap-small ${tone === 'negative' ? 'error' : tone === 'warning-text' ? 'warning' : ''}`;
    liveConnection.environment.disabled = liveConnection.close.disabled = busy;
    liveConnection.fields.hidden = !canConfigure;
    liveConnection.key.disabled = liveConnection.secret.disabled = busy || !canConfigure;
    liveConnection.save.hidden = !canConfigure;
    liveConnection.save.disabled = busy || !canConfigure;
    liveConnection.save.textContent = liveConnection.operation === 'save' ? '正在验证并保存…' : '验证并保存';
    liveConnection.check.disabled = busy || !info || info.status === 'unconfigured';
    liveConnection.check.textContent = liveConnection.operation === 'check' ? '正在验证…' : '验证已保存凭据';
  }

  function openLiveConnection() {
    if (liveConnection.dialog.open) return;
    liveConnection.environment.value = state.liveEnvironment;
    liveConnection.error.hidden = true;
    clearLiveConnectionFields();
    renderLiveConnection();
    liveConnection.dialog.showModal();
  }

  async function submitLiveConnection(operation) {
    if (liveConnection.operation) return;
    const environment = liveConnection.environment.value;
    const info = connectionInfo(environment);
    const saving = operation === 'save';
    if (saving ? info?.can_configure !== true : !info || info.status === 'unconfigured') return;
    const body = {environment};
    if (saving) {
      body.api_key = liveConnection.key.value.trim();
      body.api_secret = liveConnection.secret.value.trim();
    }
    clearLiveConnectionFields();
    if (saving && (!body.api_key || !body.api_secret)) {
      liveConnection.error.textContent = '请输入 API Key 和 API Secret。';
      liveConnection.error.hidden = false;
      return;
    }
    liveConnection.operation = operation;
    liveConnection.error.hidden = true;
    renderLiveConnection();
    const showError = message => {
      const containsCredential = saving && [body.api_key, body.api_secret].some(value => message.includes(value));
      liveConnection.error.textContent = containsCredential ? '验证失败，请检查 API 凭据和权限。' : message;
      liveConnection.error.hidden = false;
    };
    try {
      const updated = await liveApi(saving ? '/connection' : '/connection/check', {
        method: 'POST', body: JSON.stringify(body),
      }, environment);
      if (saving && updated.status !== 'available') {
        showError(updated.message || '验证失败，请检查 API 凭据和权限。');
        return;
      }
      state.live.request++;
      state.live.loading = false;
      const overview = state.live.overview;
      if (overview) {
        overview.api_connections = {...overview.api_connections, [environment]: updated};
        if (environment === overview.environment) overview.api_connection = updated;
      }
      renderLive();
    } catch (error) {
      showError(error.message);
    } finally {
      liveConnection.operation = null;
      renderLiveConnection();
      loadLive(true);
    }
  }

  liveConnection.form.addEventListener('submit', event => {
    event.preventDefault();
    submitLiveConnection('save');
  });
  liveConnection.check.addEventListener('click', () => submitLiveConnection('check'));
  liveConnection.close.addEventListener('click', () => liveConnection.dialog.close());
  liveConnection.environment.addEventListener('change', () => {
    liveConnection.error.hidden = true;
    clearLiveConnectionFields();
    renderLiveConnection();
  });
  liveConnection.dialog.addEventListener('cancel', event => {
    if (liveConnection.operation) event.preventDefault();
  });
  liveConnection.dialog.addEventListener('close', clearLiveConnectionFields);

  function liveButton(action, label, options = {}) {
    const {id = '', disabled = false, style = ''} = options;
    return `<button class="button ${style}" type="button" data-action="live-${action}"${id ? ` data-live-id="${esc(id)}"` : ''}${disabled || state.live.action ? ' disabled' : ''}>${label}</button>`;
  }

  function liveSetMarkup(container, markup) {
    if (container?.dataset.lastMarkup === markup) return;
    const focused = container.contains(document.activeElement) && document.activeElement;
    const key = focused ? [focused.dataset.action, focused.dataset.liveId] : null;
    container.innerHTML = markup;
    container.dataset.lastMarkup = markup;
    if (key) {
      [...container.querySelectorAll('[data-action]')].find(button =>
        button.dataset.action === key[0] && button.dataset.liveId === key[1])?.focus({preventScroll: true});
    }
  }

  function requestWeightSummary(quota) {
    if (!quota) return '';
    const format = value => Number.isInteger(value) ? value.toLocaleString('zh-CN') : '—';
    const used = Number.isInteger(quota.exchange_used)
      ? format(quota.exchange_used) + ' / ' + format(quota.exchange_limit) : '待回报';
    const live = Number.isInteger(quota.exchange_remaining);
    const reserve = quota.reserve ? ' · 保护与退出预留 ' + format(quota.reserve) : '';
    const paper = quota.paper_used ? '（含模拟行情 ' + format(quota.paper_used) + '）' : '';
    const warning = quota.cooldown_until_ms || quota.retry_at_ms;
    const reason = quota.cooldown_until_ms
      ? (quota.status === 418 ? 'HTTP 418 · IP 暂时封禁' : quota.status === 429 ? 'HTTP 429 · 请求限流' : '请求冷却中')
      : '对账未完成';
    const speed = quota.factor > 1 ? ' · 普通巡检间隔 ×' + format(quota.factor) : '';
    return `<div class="live-weight tabular">
      <p>币安 IP 权重 / 分钟 · ${used}${live ? ' · 余 ' + format(quota.exchange_remaining) : ''}
        ${quota.observed_ms ? ' · ' + (live ? '更新于 ' : '上次回报 ') + esc(msDate(quota.observed_ms)) : ''}</p>
      <p>本地近 60 秒 · ${format(quota.used)} / ${format(quota.capacity)}${paper} · 普通可用 ${format(quota.regular_available)}${reserve}${speed}</p>
      ${warning ? `<p class="warning-text">${reason} · <span data-retry-at="${Number(warning)}"></span> · 预计 ${esc(fullDate(warning))} 重新核对</p>` : ''}
    </div>`;
  }

  function updateRetryClock(now) {
    const node = document.querySelector('#live-account [data-retry-at]');
    if (!node) return;
    const seconds = Math.ceil((Number(node.dataset.retryAt) - now) / 1000);
    node.textContent = seconds > 0 ? '剩余 ' + seconds + ' 秒' : '等待对账结果';
  }

  function renderLive() {
    const accountPane = document.getElementById('live-account');
    if (!accountPane || state.view !== 'live') return;
    renderSidebar();
    const live = state.live;
    const overview = live.overview;
    const errors = live.error ? `<p class="notice error gap-small" role="alert">${esc(live.error)}</p>` : '';
    if (!overview) {
      liveSetMarkup(accountPane, errors || '<p class="notice gap">正在读取交易执行服务。</p>');
      return;
    }
    const account = overview.account || {};
    const limits = overview.limits || {};
    const limitsReady = Number(limits.max_notional) > 0 && Number(limits.daily_loss) > 0;
    const positionMode = livePositionModes[overview.position_mode] || '待核对';
    const expectedMode = livePositionModes[limits.position_mode || 'follow'];
    let connection = '执行服务已启用';
    if (!overview.configured) connection = '等待服务端配置子账户凭据';
    else if (!overview.enabled) connection = '执行服务当前停用';
    else if (overview.execution_health?.stalled) connection = '交易执行停顿 · 暂停新开仓';
    else if (overview.request_weight?.cooldown_until_ms) connection = '限流冷却中 · 暂停新开仓';
    else if (overview.paused) connection = '全账户暂停开仓';
    else if (overview.connected === false) connection = overview.message || '等待币安连接';
    const [apiStatus, apiTone] = connectionStatuses[connectionInfo()?.status] || [];
    const streams = overview.market_streams;
    const production = overview.environment === 'production' && overview.production_market;
    const sharedSummary = production && production.shared.length + production.extra.length
      ? '模拟盘复用 ' + production.shared.length + ' 组 K 线' +
        (production.extra.length ? ' · 补充订阅 ' + production.extra.join('、') : '') +
        ' · 聚合成交 ' + production.trade_streams + ' 路' : '';
    const transport = overview.entry_transport;
    const auto = transport?.mode === 'auto';
    const transportState = {
      off: '未连接', connecting: '连接中', reconnecting: '重连中', stale: '心跳过期',
      slow: '心跳延迟偏高', ready: '就绪', auth_failed: '认证失败',
    }[transport?.state];
    const entryChannel = transport?.state === 'auth_failed' ? '暂停开仓 · 请重新验证 API' :
      auto ? `自动 · 当前 ${transport.route} · 下单 WS ${transportState || '待核验'}` +
        (Number.isFinite(transport.ping_ms) ? ` · 心跳往返 ${transport.ping_ms} ms` : '') : 'REST 长连接';
    const accountStream = overview.account_stream;
    const demoRestRoute = overview.environment === 'demo' && {
      primary: '主接口 · demo-fapi.binance.com',
      backup: '备用接口 · testnet.binancefuture.com',
    }[overview.rest_route];
    const accountStreamLabel = {
      connected: 'WebSocket 已连接',
      connecting: '连接中 · REST 核对中',
      fallback: '正在重连 · 已切回 REST',
    }[accountStream?.state];
    const marketSummary = streams?.streams > 0
      ? `实时行情 · WebSocket ${streams.fresh}/${streams.streams} 路 · ${streams.symbols} 个合约` +
        (Number.isInteger(streams.verified_marks) ? ` · 逐秒标记价核验通过 ${streams.verified_marks}/${streams.symbols}` : '') +
        (streams.fresh < streams.streams ? ' · 推送缺失时用 REST 核验' : '')
      : '';
    const reconciliationTime = fullDate(overview.last_reconciled_ms);
    const hasReconciled = reconciliationTime !== '—';
    let reconciliationStatus = hasReconciled ? '' : '等待首次成功对账';
    let reconciliationTone = '';
    if (overview.shutting_down) {
      reconciliationStatus = '执行服务正在停止';
    } else if (overview.execution_health?.stalled) {
      reconciliationStatus = '执行心跳已停顿 ' + overview.execution_health.age_seconds + ' 秒，仓位和保护单待重新核对';
      reconciliationTone = 'warning-text';
    } else if (overview.request_weight?.cooldown_until_ms || overview.request_weight?.retry_at_ms) {
      reconciliationStatus = hasReconciled ? '等待重新核对 · 当前显示上次成功的数据' : '等待首次成功对账';
      reconciliationTone = 'warning-text';
    } else if (overview.connected === false) {
      reconciliationStatus = overview.reconciling ? '对账失败，正在重试' : '对账失败';
      if (hasReconciled) reconciliationStatus += ' · 当前显示上次成功的数据';
      reconciliationTone = 'warning-text';
    } else if (overview.reconciling) {
      reconciliationStatus = hasReconciled ? '正在更新' : '正在进行首次对账';
    }
    liveSetMarkup(accountPane, `
      <div class="live-environment ${overview.environment === 'production' ? 'is-production' : ''}">
        <div>
          <h1>${liveEnvironment()}<span class="funds-label">${overview.environment === 'production' ? '真实资金' : '测试资金'}</span></h1>
          <p>${esc(connection)}${apiStatus ? ` · <span class="${apiTone}">${apiStatus}</span>` : ''}</p>
          ${demoRestRoute ? `<p>REST · ${esc(demoRestRoute)}</p>` : ''}
          ${transport ? `<p>开仓通道 · <span class="${transport.state === 'auth_failed' ? 'warning-text' : ''}">${esc(entryChannel)}</span></p>` : ''}
          ${marketSummary ? `<p>${esc(marketSummary)}</p>` : ''}
          ${sharedSummary ? `<p title="${esc(production.shared.join('、'))}">${esc(sharedSummary)}</p>` : ''}
          ${accountStreamLabel ? `<p>账户推送 · <span class="${accountStream.state === 'fallback' ? 'warning-text' : ''}">${accountStreamLabel}</span>${accountStream.last_event_ms ? ` · 最近事件 ${msDate(accountStream.last_event_ms)}` : ''}</p>` : ''}
          ${requestWeightSummary(overview.request_weight)}
          <p>币安最近成功对账 · <time class="tabular">${reconciliationTime}</time>${reconciliationStatus ?
            ` · <span class="${reconciliationTone}">${reconciliationStatus}</span>` : ''}</p>
        </div>
        <div class="actions">
          ${liveButton('connection', '币安 API 设置')}
          ${liveButton('limits', '账户风控')}
          ${transport ? liveButton(auto ? 'entry-rest' : 'entry-auto', auto ? '切回 REST 开仓' : '启用自动通道',
            {disabled: overview.shutting_down || (!auto && (!overview.enabled || transport.state === 'auth_failed'))}) : ''}
          ${liveButton(overview.paused ? 'resume-all' : 'pause-all', overview.paused ? '恢复账户开仓' : '暂停账户开仓',
            {disabled: overview.paused && (!overview.enabled || !limitsReady), style: overview.paused ? '' : 'button-danger'})}
        </div>
      </div>
      ${errors}
      <div class="kpis" aria-label="子账户摘要">
        ${[['账户权益', account.equity], ['可用保证金', account.available], ['总敞口', account.notional],
           ['今日净盈亏', account.daily_pnl]].map(([label, value]) => `
          <div class="kpi"><span class="kpi-label">${label} · USDT</span>
          <strong class="kpi-value ${label === '今日净盈亏' ? pnlClass(value) : ''}">${label === '今日净盈亏' ? signed(value) : number(value)}</strong>
          ${label === '今日净盈亏' && account.daily_checked_ms ? `<small class="muted">流水核对 ${msDate(account.daily_checked_ms)}</small>` : ''}</div>`).join('')}
      </div>
      <p class="subtitle">持仓模式 ${positionMode}${overview.supports_position_mode ? `（风控要求 · ${expectedMode}）` : ''} · 账户总敞口上限 ${number(limits.max_notional)} USDT · 单日亏损上限 ${number(limits.daily_loss)} USDT</p>
      ${overview.tasks?.length ? '' : '<p class="notice gap">在已验证的 1 小时双肯特纳 + DMI 模拟任务中选择「部署到实盘」。</p>'}`);
    updateRetryClock(Date.now());
    const task = visibleLiveTasks(live).find(item => item.id === live.taskId);
    renderLiveTask(task, limitsReady);
  }

  function renderLiveTask(task, limitsReady) {
    const live = state.live;
    const pane = document.getElementById('live-task-detail');
    if (!task) {
      clearLiveChart();
      pane.replaceChildren();
      return;
    }
    if (pane.dataset.taskId !== task.id || !pane.firstChild) {
      clearLiveChart();
      pane.dataset.taskId = task.id;
      pane.innerHTML = `
        <section id="live-task-summary" class="panel section-gap"></section>
        <section id="live-task-operations" class="panel gap live-task-operations" aria-labelledby="live-task-operations-title"></section>
        <section id="live-chart-panel" class="panel chart-panel gap" hidden>
          <h3>${esc(task.symbol)} · ${esc(task.interval)}</h3>
          <div id="live-chart-legend" class="chart-legend"></div>
          <div id="live-price-chart" class="live-price-chart"></div>
          <div id="live-oscillator-chart" class="live-oscillator-chart" hidden></div>
          <p class="chart-note">同一根 K 线的成交标记可能重合，实际时点和成交价以交易明细为准。</p>
        </section>
        <section id="live-trade-list" class="gap"></section>
        <section id="live-event-list" class="gap"></section>`;
    }
    const config = task.config || {};
    const marginMode = config.margin_mode ?? 'ISOLATED';
    const position = task.position;
    const signal = task.signal;
    const control = liveTaskControl(task);
    const {configured, enabled, paused} = live.overview;
    const blockers = [];
    if (!limitsReady) blockers.push('在「账户风控」保存账户总敞口上限和账户单日亏损上限');
    if (!configured) blockers.push('在「币安 API 设置」配置当前环境的凭据');
    else if (!enabled) blockers.push('启用当前环境的执行服务');
    if (paused) blockers.push('恢复账户开仓');
    const canRun = blockers.length === 0;
    const showBlockers = !canRun && ['draft', 'paused', 'takeover', 'blocked', 'stopped'].includes(control);
    const legacyPositionBlock = task.status === 'blocked' && (
      task.message === '合约须为单向持仓、逐仓，且关闭自动追加保证金'
      || task.message?.startsWith('账户须切换为单向持仓')
    );
    const taskMessage = legacyPositionBlock ? '恢复自动管理后将重新核对币安的保证金模式' : task.message;
    const message = showBlockers ? `启动或恢复任务前请${blockers.join('，并')}` : taskMessage;
    const silverSetup = task.symbol === 'XAGUSDT' && state.liveEnvironment === 'production'
      && live.detail?.task?.id === task.id && live.detail.trades?.length === 0
      && !task.has_open_trade && !position && !['stopped', 'archived'].includes(control);
    const source = state.tasks.find(item => item.id === task.source_task_id);
    const strategy = task.strategy || taskStrategy(source);
    liveSetMarkup(document.getElementById('live-task-summary'), `
      <div class="row">
        <div>
          <div class="actions"><h2>${esc(task.name)}</h2>${liveStatusBadge(task.status)}</div>
          <p class="subtitle">${esc(task.symbol)} · ${esc(task.interval)}</p>
        </div>
        <div class="actions">
          ${source ? liveButton('source', '查看模拟来源', {id: source.id}) : ''}
          ${control !== 'archived' && Array.isArray(live.overview.folders) ? liveButton('move-folder', '移动到文件夹', {id: task.id}) : ''}
          ${control !== 'archived' ? liveButton('edit', '调整资金参数', {id: task.id}) : ''}
        </div>
      </div>
      ${strategy.id === KELTNER_DMI_STRATEGY && strategy.params ? `<p class="subtitle">${esc(codeRuleSummary(strategy))}</p>` : ''}
      ${message ? `<p class="notice gap-small${showBlockers ? ' warning' : ''}">${esc(message)}</p>` : ''}
      ${silverSetup ? `<p class="notice gap-small">首次交易白银前，请在对应的正式子账户核对 TradFi-Perps 协议。
        若币安拒单码为 -4411，请查看 <a href="https://www.binance.com/zh-CN/futures/XAGUSDT" target="_blank" rel="noopener noreferrer">白银永续合约页面</a> 的协议提示。运行中的任务仅等待新信号。</p>` : ''}
      <div class="detail-grid">
        ${detailItem('保证金模式', liveMarginModes[marginMode] || '—')}
        ${marginMode === 'ISOLATED' ? detailItem('自动追加保证金', config.auto_add_margin === true ? '开启' : '关闭') : ''}
        ${detailItem('每笔保证金 · USDT', number(config.margin))}
        ${detailItem('杠杆', finite(config.leverage) ? `${config.leverage} 倍` : '—')}
        ${detailItem('开仓价格容忍度', basisPoints(config.entry_tolerance_bps ?? 0))}
        ${detailItem('最大允许滑点', basisPoints(config.slippage_bps))}
        ${detailItem('单笔计划亏损上限 · USDT', number(config.max_loss))}
        ${live.overview.new_entry_triggers?.target === 'CONTRACT_PRICE' ? detailItem('新开仓触发依据', '止盈按最新成交价，止损按标记价') : ''}
        ${detailItem('任务更新时间', fullDate(task.updated_ms))}
      </div>
      ${position ? `<div class="live-trade-summary gap">
        <div class="row"><h3>当前持仓</h3><span class="${position.protection_pair_active ? 'positive' : 'warning-text'}">${position.protection_pair_active ? '止盈止损已确认' : position.protected ? '止损已确认，止盈待核对' : '待核对保护单'}</span></div>
        <div class="detail-grid">
          ${detailItem('方向', liveSide(position.side))}${detailItem('数量', price(position.quantity))}${detailItem('实际入场均价', price(position.entry_price))}
          ${detailItem('标记价格', price(position.mark_price))}${detailItem(position.estimated ? '浮动盈亏估算 · USDT' : '浮动盈亏 · USDT', signed(position.unrealized_pnl), pnlClass(position.unrealized_pnl))}
          ${detailItem('预计强平价', price(position.liquidation_price))}${detailItem('止损 · 标记价', price(position.stop))}
          ${detailItem(position.target_working_type === 'CONTRACT_PRICE' ? '止盈 · 最新成交价' : position.target_working_type === 'MARK_PRICE' ? '止盈 · 标记价' : '止盈', price(position.target))}
        </div>
      </div>` : ''}
      ${signal ? `<div class="live-trade-summary gap">
        <div class="row"><h3>最近开仓信号</h3><time class="muted">${fullDate(signal.close_ms)}</time></div>
        <div class="detail-grid">
          ${detailItem('方向', liveSide(signal.side))}${detailItem('进场参考价', price(signal.reference))}
          ${detailItem('策略止损', price(signal.stop))}${detailItem('策略止盈', price(signal.target))}
          ${detailItem('本信号开仓价格容忍度', basisPoints(signal.config?.entry_tolerance_bps ?? 0))}
          ${detailItem('本信号最大允许滑点', basisPoints(signal.config?.slippage_bps))}
        </div>
      </div>` : ''}`);
    renderLiveTaskOperations(task, canRun, enabled);
    if (live.detail?.task?.id !== task.id) {
      liveSetMarkup(document.getElementById('live-trade-list'), '<p class="notice">正在读取该任务的成交与事件。</p>');
      return;
    }
    renderLiveTrades(live.detail.trades, live.detail.events);
    renderLiveEvents(live.detail.events);
    renderLiveChart(live.detail);
  }

  function renderLiveTaskOperations(task, canRun, enabled) {
    const control = liveTaskControl(task);
    const hasExposure = task.position || task.has_open_trade || task.has_pending_order;
    const button = (action, label, options = {}) => liveButton(action, label, {id: task.id, ...options});
    const buttons = [];
    if (control === 'draft') {
      buttons.push(button('start', '启动执行', {style: 'button-primary', disabled: !canRun}));
      if (task.control) buttons.push(button('delete', '删除草稿', {style: 'button-danger', disabled: Boolean(hasExposure)}));
    } else if (control === 'archived') {
      buttons.push(button('restore', '恢复归档'));
    } else if (control === 'stopped') {
      buttons.push(button('resume', '重新启动', {style: 'button-primary', disabled: !canRun}));
      buttons.push(button('archive', '归档任务', {disabled: Boolean(hasExposure)}));
    } else if (control === 'stopping') {
      if (hasExposure) buttons.push(button('close', '立即平仓并停止', {style: 'button-danger', disabled: !enabled}));
    } else if (control === 'closing') {
      if (task.can_retry_close) buttons.push(button('close', '重试平仓', {style: 'button-danger', disabled: !enabled}));
    } else {
      if (['paused', 'takeover', 'blocked'].includes(control)) {
        buttons.push(button('resume', '恢复自动管理', {style: 'button-primary', disabled: !canRun}));
      } else {
        buttons.push(button('pause', '暂停开仓'));
      }
      if (control !== 'takeover') buttons.push(button('takeover', '人工接管'));
      if (task.control) {
        buttons.push(button('stop', '停止任务'));
        if (hasExposure) buttons.push(button('close', '立即平仓并停止', {style: 'button-danger', disabled: !enabled}));
      }
    }
    const hint = {
      stopping: '已有仓位按原止盈止损退出，工作台随后核对仓位和委托。',
      closing: '工作台正在核对该任务的平仓结果和相关委托。',
    }[control];
    liveSetMarkup(document.getElementById('live-task-operations'), `
      <div class="row">
        <h3 id="live-task-operations-title">任务操作</h3>
        ${buttons.length ? `<div class="actions">${buttons.join('')}</div>` : ''}
      </div>
      ${hint ? `<p class="subtitle">${hint}</p>` : ''}`);
  }

  function liveSide(side) {
    if (side === 'long' || side === 'BUY' || side === 1) return '做多';
    if (side === 'short' || side === 'SELL' || side === -1) return '做空';
    return '—';
  }

  function liveTradeAmounts(trade) {
    if (trade.status !== 'closed') return '<td>—</td>'.repeat(4);
    const pending = '<td class="warning-text">待核算</td>';
    function amount(value, {note = '', fee = false} = {}) {
      if (!finite(value)) return pending;
      const sign = !fee && Number(value) > 0 ? '+' : '';
      const exact = sign + price(value);
      const display = Number(value) && Math.abs(value) < 0.0001 ? exact : sign + number(value, 4);
      const breakdown = fee ? `（开仓 ${price(trade.entry_fee)}，平仓 ${price(trade.exit_fee)}）` : '';
      return `<td class="${fee ? '' : pnlClass(value)}" title="${esc(exact + ' USDT' + breakdown)}">${display}${note ? `<span class="table-subtext">${esc(note)}</span>` : ''}</td>`;
    }

    const feesKnown = (trade.fee_complete ?? (finite(trade.net_pnl) || trade.funding_unallocated)) &&
      finite(trade.entry_fee) && finite(trade.exit_fee);
    const fees = feesKnown ? Number(trade.entry_fee) + Number(trade.exit_fee) : null;
    const fundingKnown = !trade.funding_unallocated && finite(trade.funding);
    let net = pending;
    if (feesKnown && fundingKnown) {
      net = amount(trade.net_pnl);
    } else if (feesKnown) {
      // Older records saved both commissions but no subtotal. Never override an explicit null.
      const legacy = trade.pnl_before_funding === undefined && trade.funding_unallocated && finite(trade.gross_pnl);
      const subtotal = legacy ? Number(trade.gross_pnl) - fees : trade.pnl_before_funding;
      net = amount(subtotal, {note: '扣费后 · 未含资金费'});
    }
    const funding = fundingKnown ? amount(trade.funding, {note: trade.funding_source === 'rate' ? '按费率核算' : ''}) : pending;
    return amount(trade.gross_pnl) + amount(fees, {fee: true}) + funding + net;
  }

  function renderLiveTrades(trades = [], events = []) {
    // A backfill can arrive while the previous execution service is still running.
    const corrections = new Map(events.filter(e => e.type === 'pnl_reconciled')
      .map(({data}) => [data.trade_id, data]));
    const rows = [...trades].reverse().map(trade => {
      const correction = corrections.get(trade.id);
      if (trade.funding_unallocated && correction?.exit_time_ms === trade.exit_time_ms && correction?.amounts) {
        trade = {...trade, ...correction.amounts};
      }
      return `<tr>
      <td>${liveSide(trade.side)}</td><td>${fullDate(trade.entry_time_ms)}</td>
      <td>${price(trade.entry_reference)}</td><td>${price(trade.entry_fill)}</td><td>${price(trade.quantity)}</td>
      <td>${price(trade.initial_stop ?? trade.stop)}<span class="table-subtext">标记价</span></td>
      <td>${price(trade.target)}<span class="table-subtext">${trade.target_working_type === 'CONTRACT_PRICE' ? '最新成交价' : '标记价'}</span></td>
      <td>${fullDate(trade.exit_time_ms)}</td><td>${price(trade.exit_fill)}</td>
      ${liveTradeAmounts(trade)}</tr>`;
    }).join('');
    const content = rows ? `<div class="table-wrap gap-small"><table><thead><tr>
      <th>方向</th><th>开仓时间</th><th>参考价</th><th>开仓均价</th><th>数量</th><th>止损</th><th>止盈</th>
      <th>平仓时间</th><th>平仓均价</th><th>毛盈亏</th><th>双边手续费</th><th>资金费</th><th>净盈亏</th>
    </tr></thead><tbody>${rows}</tbody></table></div>
    <p class="form-note">金额单位为 USDT。净盈亏 = 毛盈亏 − 双边手续费 + 资金费。资金费为正表示收取，为负表示支付。</p>` :
      '<p class="notice gap-small">该任务暂无实际成交。</p>';
    liveSetMarkup(document.getElementById('live-trade-list'), `<h3>交易明细</h3>${content}`);
  }

  const liveConnectionBadges = new Map([
    ['log', statusBadge('draft', '仅本地记录')], ['warning', statusBadge('recovering', '一般告警')],
    ['critical', statusBadge('error', '严重告警')], ['recovered', statusBadge('running', '已恢复')],
  ]);
  const liveRequestErrors = {
    timeout: '请求超时', connection_reset: '连接被重置', dns: '域名解析失败', tls: 'TLS 连接失败',
    connection_refused: '连接被拒绝', network: '网络异常', protocol: '通信协议异常',
    http: 'HTTP 请求失败', binance: '币安接口报错', invalid_json: '响应无法解析',
    response_too_large: '响应过大', invalid_response: '响应数据异常',
  };

  function liveConnectionSummary(data) {
    const diag = data.diagnostics || {};
    const reason = Object.hasOwn(liveRequestErrors, diag.error_type) ? liveRequestErrors[diag.error_type] : '';
    const detail = String(data.detail ?? '');
    return [
      finite(data.elapsed_seconds) ? `异常持续 ${data.elapsed_seconds} 秒` : '',
      data.risk_reason, reason, reason && detail === '币安请求失败' ? '' : detail,
      diag.endpoint ? [diag.method, String(diag.endpoint).split(/[?#]/)[0]].filter(Boolean).join(' ') : '',
      finite(diag.elapsed_ms) ? `耗时 ${diag.elapsed_ms} 毫秒` : '',
      finite(diag.http_status) && !detail.includes(`HTTP ${diag.http_status}`) ? `HTTP ${diag.http_status}` : '',
      finite(diag.binance_code) && !detail.includes(`代码 ${diag.binance_code}`) ? `币安代码 ${diag.binance_code}` : '',
    ].filter(Boolean).join(' · ');
  }

  function entryTimingSummary(data) {
    const timing = data?.timing;
    const close = data?.signal_time_ms;
    if (!timing || !Number.isFinite(close)) return '';
    const phases = [];
    function elapsed(label, start, end) {
      if (Number.isFinite(start) && Number.isFinite(end) && end >= start) {
        const ms = end - start;
        phases.push(`${label} ${ms >= 1000 ? (ms / 1000).toFixed(3) + ' 秒' : ms + ' ms'}`);
      }
    }
    const risk = {REST: '现场核对', memory: '短时快照', income_mode: '重查余额'}[timing.risk_source];
    elapsed(`收盘→信号 ${timing.candle_source || ''}`, close, timing.signal_ms);
    elapsed('收盘→首次盘口', close, timing.first_book_ms);
    elapsed('信号→本次尝试', timing.signal_ms, timing.attempt_ms);
    elapsed(`本次→标记价核验 ${timing.mark_source || ''}`, timing.attempt_ms, timing.mark_checked_ms);
    elapsed(`本次→盘口判断 ${timing.book_source || ''}`, timing.attempt_ms, timing.book_checked_ms);
    elapsed(`本次→风控完成 ${risk || ''}`, timing.attempt_ms, timing.risk_checked_ms);
    elapsed('风控→额度落库', timing.risk_checked_ms, timing.reserved_ms);
    elapsed(`收盘→发单 ${timing.transport || ''}`, close, timing.submit_ms);
    elapsed('发单→响应', timing.submit_ms, timing.response_ms);
    elapsed('发单→查单确认', timing.submit_ms, timing.reconciled_ms);
    elapsed('收盘→成交', close, timing.fill_ms);
    if (Number.isFinite(data.deadline_ms)) {
      phases.push(`数据时龄（账户 / 盘口 / 标记价） ${data.account_age_ms} / ${data.book_age_ms} / ${data.mark_age_ms} ms`);
    }
    return phases.join(' · ');
  }

  function renderLiveEvents(events = []) {
    const rows = [...events].sort((a, b) => Number(b.time_ms) - Number(a.time_ms)).map(event => {
      const connection = event.type === 'connection' ? event.data : null;
      const badge = connection && liveConnectionBadges.get(connection.severity);
      const summary = connection ? liveConnectionSummary(connection) : entryTimingSummary(event.data);
      const message = event.type === 'rejected' && event.message?.startsWith('币安请求失败（代码 -4411）')
        ? event.message.replace('币安请求失败', '币安要求当前账户签署 TradFi 永续合约协议') : event.message;
      return `<article class="log-item"><time>${fullDate(event.time_ms)}</time>
        <span class="log-type">${badge || esc(event.type)}</span>
        <p>${esc(message)}${summary ? `<br><span class="muted">${esc(summary)}</span>` : ''}</p></article>`;
    }).join('');
    liveSetMarkup(document.getElementById('live-event-list'), `<h3>执行事件</h3>${rows ?
      `<div class="log-list gap-small">${rows}</div>` : '<p class="notice gap-small">暂无执行事件。</p>'}`);
  }

  const liveIndicatorLines = [
    ['kc_middle', '橙色中轨', '#f2a444'], ['kc_inner_upper', '橙色上轨', '#f2a444'],
    ['kc_inner_lower', '橙色下轨', '#f2a444'], ['kc_outer_upper', '蓝色上轨', '#539cf6'],
    ['kc_outer_lower', '蓝色下轨', '#539cf6'], ['dmi_plus', '+DI', '#4fcba0', true],
    ['dmi_minus', '−DI', '#f28d8d', true], ['adx', 'ADX', '#c2a2ff', true],
  ];

  function clearLiveChart() {
    const chart = state.live.chart;
    if (!chart) return;
    chart.resize?.disconnect();
    chart.main.remove();
    chart.oscillator?.remove();
    state.live.chart = null;
  }

  function renderLiveChart(detail) {
    const panel = document.getElementById('live-chart-panel');
    const bars = cleanPoints((detail.bars || detail.chart?.candles || []).map(bar =>
      ({...bar, time: bar.time ?? Number(bar.open_time_ms) / 1000})), true);
    panel.hidden = !bars.length || !window.LightweightCharts;
    if (panel.hidden) {
      clearLiveChart();
      return;
    }
    const priceContainer = document.getElementById('live-price-chart');
    const oscillatorContainer = document.getElementById('live-oscillator-chart');
    const legend = document.getElementById('live-chart-legend');
    const priceFormat = chartPriceFormat(detail);
    const indicatorData = new Map((detail.indicators || detail.chart?.indicators || []).map(indicator => [indicator.id, indicator.data]));
    const lines = liveIndicatorLines.map(([id, title, color, isOscillator]) => ({
      id, title, color, isOscillator,
      points: cleanPoints(indicatorData.get(id) || bars.map(bar => ({time: bar.time, value: bar.indicators?.[id] ?? bar[id]}))),
    })).filter(line => line.points.length);
    const hasOscillator = lines.some(line => line.isOscillator);
    oscillatorContainer.hidden = !hasOscillator;
    if (state.live.chart && Boolean(state.live.chart.oscillator) !== hasOscillator) clearLiveChart();
    if (!state.live.chart) {
      const mainChart = LightweightCharts.createChart(priceContainer, chartOptions(priceContainer, priceContainer.clientHeight));
      const candles = mainChart.addCandlestickSeries({
        upColor: '#12ad8b', downColor: '#e25e70', borderVisible: false, wickUpColor: '#12ad8b', wickDownColor: '#e25e70', priceFormat,
      });
      const oscillator = hasOscillator ?
        LightweightCharts.createChart(oscillatorContainer, chartOptions(oscillatorContainer, oscillatorContainer.clientHeight)) : null;
      const context = {main: mainChart, candles, oscillator, lines: new Map(), exits: []};
      if (window.ResizeObserver) {
        context.resize = new ResizeObserver(() => {
          mainChart.resize(priceContainer.clientWidth, priceContainer.clientHeight);
          oscillator?.resize(oscillatorContainer.clientWidth, oscillatorContainer.clientHeight);
        });
        context.resize.observe(priceContainer);
        if (oscillator) context.resize.observe(oscillatorContainer);
      }
      const showLegend = event => {
        const time = typeof event?.time === 'number' ? event.time : context.latest;
        const labels = [...context.lines.values()].map(line =>
          `<span><i style="background:${line.color}"></i>${line.title} ${price(line.values.get(time))}</span>`);
        legend.innerHTML = `<span>${event?.time ? 'K 线' : '最新'} · ${msDate(time * 1000)}</span>${labels.join('')}`;
      };
      context.showLegend = showLegend;
      mainChart.subscribeCrosshairMove(showLegend);
      oscillator?.subscribeCrosshairMove(showLegend);
      if (oscillator) {
        mainChart.timeScale().subscribeVisibleLogicalRangeChange(range => {
          if (!range || context.syncing) return;
          context.syncing = true;
          oscillator.timeScale().setVisibleLogicalRange(range);
          context.syncing = false;
        });
        oscillator.timeScale().subscribeVisibleLogicalRangeChange(range => {
          if (!range || context.syncing) return;
          context.syncing = true;
          mainChart.timeScale().setVisibleLogicalRange(range);
          context.syncing = false;
        });
      }
      state.live.chart = context;
    }
    const context = state.live.chart;
    const levels = detail.task.position;
    const signature = JSON.stringify([bars, lines, detail.trades, detail.task.signal, levels?.entry_price, levels?.stop, levels?.target]);
    if (context.signature === signature) return;
    const first = !context.signature;
    context.signature = signature;
    context.latest = bars.at(-1).time;
    context.candles.setData(bars);
    for (const line of lines) {
      const target = line.isOscillator ? context.oscillator : context.main;
      let existing = context.lines.get(line.id);
      if (!existing) {
        const series = target.addLineSeries({color: line.color, lineWidth: 1, priceLineVisible: false, lastValueVisible: false,
          ...(line.isOscillator ? {} : {priceFormat})});
        existing = {...line, series, target};
        context.lines.set(line.id, existing);
      }
      existing.values = new Map(line.points.map(point => [point.time, point.value]));
      existing.series.setData(bars.map(bar =>
        existing.values.has(bar.time) ? {time: bar.time, value: existing.values.get(bar.time)} : {time: bar.time}));
    }
    for (const [id, line] of context.lines) {
      if (lines.some(item => item.id === id)) continue;
      line.target.removeSeries(line.series);
      context.lines.delete(id);
    }
    const barTimes = new Set(bars.map(bar => bar.time));
    const markers = [];
    const addMarker = (ms, text, side, forced = false) => {
      const time = Math.floor((Number(ms) - (forced ? 1 : 0)) / 3600000) * 3600;
      if (!ms || !barTimes.has(time)) return;
      const long = liveSide(side) === '做多';
      markers.push({time, text, position: long ? 'belowBar' : 'aboveBar',
        color: forced ? '#539cf6' : long ? '#12ad8b' : '#e25e70', shape: forced ? 'circle' : long ? 'arrowUp' : 'arrowDown'});
    };
    addMarker(detail.task.signal?.close_ms, '信号', detail.task.signal?.side, true);
    for (const trade of detail.trades || []) {
      addMarker(trade.entry_time_ms, liveSide(trade.side), trade.side);
      addMarker(trade.exit_time_ms, '平仓', liveSide(trade.side) === '做多' ? 'short' : 'long');
    }
    context.candles.setMarkers(markers.sort((a, b) => a.time - b.time));
    for (const line of context.exits) context.candles.removePriceLine(line);
    context.exits = [['入场', levels?.entry_price, '#539cf6'], ['止损', levels?.stop, '#e25e70'], ['止盈', levels?.target, '#12ad8b']]
      .filter(([, value]) => finite(value)).map(([title, value, color]) =>
        context.candles.createPriceLine({price: Number(value), title, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true}));
    if (first) context.main.timeScale().fitContent();
    context.showLegend();
  }

  const liveMarginModes = {ISOLATED: '逐仓', CROSSED: '全仓'};
  const livePositionModes = {follow: '跟随币安', one_way: '单向持仓', hedge: '双向持仓'};
  const liveFields = {
    margin: ['每笔保证金 · USDT', 'min="0.01" step="any"', ''],
    leverage: ['杠杆 · 倍', 'min="1" max="5" step="1"', '1–5'],
    entry_tolerance_bps: ['开仓价格容忍度 · 基点', 'min="0" max="500" step="any"', '相对关键 K 收盘价，做多最多买贵、做空最多卖低的幅度。0 表示只接受原价或更优。'],
    slippage_bps: ['最大允许滑点 · 基点', 'min="0" max="500" step="any"', '相对盘口最优报价。开仓限价须同时满足两项限制，基点不叠加。'],
    max_loss: ['单笔计划亏损上限 · USDT', 'min="0.01" step="any"', ''],
    signal_ttl_seconds: ['信号有效期 · 秒', 'min="1" max="86400" step="1"', '从关键 K 线确认起算，最长 24 小时'],
    max_notional: ['账户总敞口上限 · USDT', 'min="0.01" step="any"', '所有实盘任务共用'],
    daily_loss: ['账户单日亏损上限 · USDT', 'min="0.01" step="any"', '达到上限后暂停新开仓'],
  };
  const liveTaskFields = ['margin_mode', 'auto_add_margin', 'margin', 'leverage', 'entry_tolerance_bps', 'slippage_bps', 'max_loss', 'signal_ttl_seconds'];

  function openLiveConfig(kind, task = null) {
    if (liveDialog.open) return;
    const limits = state.live.overview?.limits || {};
    const source = kind === 'deploy' ? task : state.tasks.find(item => item.id === task?.source_task_id);
    const strategy = taskStrategy(source);
    const config = {kind, task, environment: state.liveEnvironment,
      fields: kind === 'limits' ? ['max_notional', 'daily_loss'] : liveTaskFields, busy: false};
    if (kind === 'limits' && state.live.overview?.supports_position_mode) {
      config.fields.push('position_mode');
      config.originalMode = limits.position_mode || 'follow';
    }
    state.liveConfig = config;
    document.getElementById('live-config-environment-field').hidden = kind !== 'deploy';
    liveConfigEnvironment.value = config.environment;
    document.getElementById('live-config-heading').textContent = {
      deploy: '从模拟任务部署到实盘', edit: '调整实盘任务资金参数', limits: '子账户风控',
    }[kind];
    document.getElementById('live-config-summary').textContent = kind === 'limits' ? liveEnvironment() :
      `${task.name} · ${task.symbol} · ${task.interval}${strategy.id === KELTNER_DMI_STRATEGY && strategy.params ? ` · v${strategy.version} · ${codeRuleSummary(strategy)}` : ''}`;
    const values = kind === 'limits' ? limits : {entry_tolerance_bps: 0, ...(kind === 'edit' ? task.config : {})};
    document.getElementById('live-config-fields').innerHTML = config.fields.map(name => {
      if (name === 'position_mode') {
        const actual = livePositionModes[state.live.overview?.position_mode] || '待核对';
        return `<label class="field"><span>账户持仓模式</span><select name="position_mode" required>
          ${selectedOptions(Object.entries(livePositionModes), config.originalMode)}</select>
          <small>币安当前 · ${actual}。设置适用于本账户全部合约。</small></label>`;
      }
      if (name === 'margin_mode') {
        return `<label class="field"><span>保证金模式</span><select name="margin_mode" required>
          ${selectedOptions(Object.entries(liveMarginModes), values.margin_mode ?? 'ISOLATED')}</select>
          <small id="live-margin-mode-hint">需与币安该合约的设置一致</small></label>`;
      }
      if (name === 'auto_add_margin') {
        return `<div class="field">
          <label id="live-auto-add-margin-label" class="checkbox-label"><input type="checkbox" name="auto_add_margin"
            aria-describedby="live-auto-add-margin-hint"${values.auto_add_margin === true ? ' checked' : ''}>自动追加保证金</label>
          <small id="live-auto-add-margin-hint"></small></div>`;
      }
      const [label, bounds, hint] = liveFields[name];
      return `<label class="field"><span>${label}</span><input name="${name}" type="number" ${bounds} value="${esc(values[name])}" required>
        ${hint ? `<small>${hint}</small>` : ''}</label>`;
    }).join('');
    document.getElementById('live-config-error').hidden = true;
    updateLiveConfigNote();
    document.getElementById('live-config-save').textContent = kind === 'deploy' ? '创建待启动任务' : '保存';
    liveDialog.showModal();
  }

  function updateLiveConfigNote() {
    const config = state.liveConfig;
    if (!config) return;
    const values = new FormData(liveForm);
    const marginHint = document.getElementById('live-margin-mode-hint');
    const env = config.kind === 'deploy' ? liveConfigEnvironment.value : config.environment;
    if (marginHint) marginHint.textContent = env === 'demo' && state.live.overview?.supports_position_mode ?
      '测试账户启动或恢复时，空仓且无挂单才会自动同步保证金模式与杠杆。' : '请先在币安调整为相同的保证金模式。';
    const autoAddMargin = liveForm.elements.namedItem('auto_add_margin');
    if (autoAddMargin) {
      const isolated = values.get('margin_mode') === 'ISOLATED';
      autoAddMargin.disabled = !isolated || config.busy;
      document.getElementById('live-auto-add-margin-label').hidden = !isolated;
      document.getElementById('live-auto-add-margin-hint').textContent = isolated ?
        '需与币安设置一致。开启后币安可使用合约钱包的可用余额补充保证金。' : '自动追加保证金适用于逐仓。';
    }
    const amount = Number(values.get('margin')) * Number(values.get('leverage'));
    let preview = amount > 0 ? `预计名义仓位 ${number(amount)} USDT。` : '';
    const tolerance = values.get('entry_tolerance_bps');
    if (finite(tolerance) && tolerance >= 0 && tolerance <= 500) {
      preview += `开仓价格容忍度 ${basisPoints(tolerance)}。`;
      if (amount > 0 && tolerance > 0) {
        preview += `按此名义仓位估算，若按容忍边界成交，入场价差成本约 ${price(amount * Number(tolerance) / 10000)} USDT。`;
      }
    }
    const note = {
      deploy: '保存策略快照和实盘参数。创建后可在实盘面板核对账户和风控限额，再启动。',
      edit: '新参数从下一条信号生效，等待中的信号和已有持仓沿用原设置。',
      limits: values.get('position_mode') === 'follow' || !values.has('position_mode') ?
        '保存限额不会切换币安持仓模式。跟随币安时沿用交易所当前设置。' :
        env === 'demo' ? '切换前会检查整个测试账户。须无持仓、挂单和待开仓信号，确认后通过 API 修改并回读。' :
          '正式子账户须先在币安手动切换。工作台只核验，实际持仓模式不符时拦截新开仓。',
    }[config.kind];
    document.getElementById('live-config-note').textContent = `${preview}${note}`;
  }

  async function saveLiveConfig(event) {
    event.preventDefault();
    const config = state.liveConfig;
    if (!config || config.busy) return;
    const input = new FormData(liveForm);
    const body = Object.fromEntries(config.fields.map(name => {
      if (name === 'position_mode') return [name, input.get(name)];
      if (name === 'margin_mode') return [name, input.get(name)];
      if (name === 'auto_add_margin') return [name, input.get('margin_mode') === 'ISOLATED' && input.has(name)];
      return [name, Number(input.get(name))];
    }));
    const errorNode = document.getElementById('live-config-error');
    const existing = config.kind === 'edit';
    const environment = config.kind === 'deploy' ? liveConfigEnvironment.value : config.environment;
    if (body.position_mode) {
      body.environment = environment;
      const desired = body.position_mode;
      const mismatch = state.live.overview?.position_mode && desired !== state.live.overview.position_mode;
      if (desired === config.originalMode && (desired === 'follow' || !mismatch)) {
        delete body.position_mode;
        delete body.environment;
      } else if (desired !== 'follow') {
        const action = environment === 'demo' ? '如与当前模式不同，将通过 API 切换整个测试账户的持仓模式。' :
          '只核验正式子账户的持仓模式，不修改币安设置。';
        if (!window.confirm(`确认在${liveEnvironment(environment)}设置${livePositionModes[desired]}？${action}`)) return;
        body.confirm_mode_change = true;
      }
    }
    const path = config.kind === 'limits' ? '/limits' : existing ?
      `/tasks/${encodeURIComponent(config.task.id)}` : '/tasks';
    if (config.kind === 'deploy') body.source_task_id = config.task.id;
    config.busy = true;
    errorNode.hidden = true;
    for (const element of liveForm.elements) element.disabled = true;
    try {
      if (config.kind === 'deploy' || body.entry_tolerance_bps > 0) {
        const overview = await liveApi('', undefined, environment);
        if (overview.environment !== environment) {
          throw new Error('后台返回的执行环境与部署选择不符，请刷新或重启服务。');
        }
        if (body.entry_tolerance_bps > 0 && !overview.supports_entry_tolerance) {
          throw new Error('当前后台尚未启用开仓价格容忍度，请重启工作台后再保存。');
        }
      }
      const result = await liveApi(path, {method: existing ? 'PATCH' : 'POST', body: JSON.stringify(body)}, environment);
      liveDialog.close();
      if (config.kind === 'deploy') {
        switchLiveEnvironment(environment, result.task?.id || result.id || null);
      } else if (state.liveEnvironment === environment) {
        loadLive(true);
      }
      notify(config.kind === 'deploy' ? '已创建实盘任务草稿。' : '配置已更新。');
    } catch (error) {
      errorNode.textContent = error.message;
      errorNode.hidden = false;
    } finally {
      config.busy = false;
      for (const element of liveForm.elements) element.disabled = false;
      if (liveDialog.open) updateLiveConfigNote();
    }
  }

  async function submitLiveAction(action, id = null) {
    const live = state.live;
    const environment = state.liveEnvironment;
    if (live.action || live.overview?.environment !== environment) return;
    const liveTask = live.overview?.tasks?.find(task => task.id === id);
    if (id && !liveTask) return;
    const production = live.overview?.environment === 'production';
    const mode = {'entry-rest': 'rest', 'entry-auto': 'auto'}[action];
    if (mode && (id || !live.overview.entry_transport)) return;
    if (mode === 'auto' && production && !window.confirm('为币安正式子账户启用自动开仓通道？后续真实开仓会优先使用健康的 WebSocket，发送前不可用则使用 REST。风控、止盈止损和在途委托保持原规则。')) return;
    if (action === 'start' && production && !window.confirm(`在币安正式环境启动「${liveTask?.name || id}」？启动后，符合条件的实时信号会提交真实委托。`)) return;
    if (action === 'resume' && id && production && !window.confirm(`恢复「${liveTask?.name || id}」的自动管理？对账成功后会按策略提交真实委托。`)) return;
    if (action === 'resume' && !id && production && !window.confirm('恢复币安正式环境的账户开仓？')) return;
    if (action === 'takeover' && !window.confirm('接管后暂停本任务自动开仓，你可以在币安管理现有仓位和止盈止损。确认接管？')) return;
    const name = liveTask?.name || id;
    const positionSide = liveTask?.position?.side;
    const closeLabel = positionSide ? `「${name}」的${positionSide === 'long' ? '多仓' : '空仓'}` : `「${name}」的仓位`;
    const confirmation = {
      stop: `停止「${name}」？任务将暂停新开仓，已有仓位按原止盈止损退出。`,
      close: `在${liveEnvironment(environment)}市价平掉${closeLabel}并停止任务？实际成交价以币安回报为准。`,
      archive: `归档「${name}」？成交记录和执行日志可在已归档任务中查看。`,
      delete: `永久删除草稿「${name}」？`,
    }[action];
    if (confirmation && !window.confirm(confirmation)) return;
    const deleting = action === 'delete';
    const path = mode ? '/entry-transport' : id ? `/tasks/${encodeURIComponent(id)}${deleting ? '' : `/${action}`}` : `/${action}`;
    const options = deleting ? {method: 'DELETE'} : {method: 'POST',
      body: mode ? JSON.stringify({mode, environment, confirm_production: production && mode === 'auto'}) : '{}'};
    const refresh = () => state.liveEnvironment === environment && loadLive(true);
    live.action = true;
    renderLive();
    try {
      await liveApi(path, options, environment);
      if (action === 'restore' && state.liveEnvironment === environment) {
        live.showArchived = false;
        live.taskId = id;
      }
      await refresh();
      notify({
        'entry-rest': '后续开仓使用 REST，在途委托继续核对。',
        'entry-auto': '自动通道已启用，下单 WebSocket 就绪后优先使用。',
        stop: '已请求停止，请查看任务状态。',
        close: '已请求平仓并停止，请查看币安对账结果。',
        delete: '草稿已删除。',
        archive: '任务已归档。',
        restore: '任务已恢复到任务列表。',
      }[action] || '操作已提交，请核对任务状态。');
    } catch (error) {
      notify(error.message, true);
      await refresh();
    } finally {
      live.action = false;
      renderLive();
    }
  }

  liveForm.addEventListener('submit', saveLiveConfig);
  liveForm.addEventListener('input', updateLiveConfigNote);
  liveDialog.addEventListener('cancel', event => {
    if (state.liveConfig?.busy) event.preventDefault();
  });
  liveDialog.addEventListener('close', () => { state.liveConfig = null; });

  function beginWizard({strategyId, task = null, edit = false} = {}) {
    const config = task?.config || {};
    const strategy = strategyById(strategyId || config.strategy?.id) || strategies()[0];
    state.wizard = {
      step: 0, editId: edit ? task.id : null,
      name: task ? `${task.name}${edit ? '' : ' · 对照'}` : '',
      symbol: task?.symbol || (state.bootstrap?.market?.symbols || []).find(item => item.symbol === 'ETHUSDT')?.symbol || state.bootstrap?.market?.symbols?.[0]?.symbol || '',
      interval: task?.interval || wizardDefaultInterval(strategy), strategyId: strategy?.id || '',
      strategySnapshot: config.strategy ? clone(config.strategy) : null,
      intervalCustomized: Boolean(task),
      legacyDmiInterval: edit && config.strategy?.id === KELTNER_DMI_STRATEGY ? task.interval : null,
      params: {...wizardDefaults(strategy), ...clone(config.strategy?.params || {})},
      account: clone(config.account || state.bootstrap?.defaults?.account || {}), error: '', busy: false,
    };
    if (strategy?.id === KELTNER_DMI_STRATEGY && !state.wizard.legacyDmiInterval) {
      state.wizard.interval = wizardDefaultInterval(strategy);
    }
    leaveTaskView('wizard'); renderSidebar(); renderWizard();
  }

  function wizardStrategy() {
    const wizard = state.wizard;
    if (wizard.strategySnapshot?.id === wizard.strategyId) return wizard.strategySnapshot;
    return strategyById(wizard.strategyId);
  }

  function renderWizard() {
    const wizard = state.wizard, labels = ['选择策略', '币种与周期', '资金与成本', '核对并启动'];
    main.innerHTML = `<div class="eyebrow">${wizard.editId ? '继续配置草稿' : '创建模拟任务'} / 独立账户</div><div class="row"><h1>配置一次，独立运行</h1><button class="button" data-action="cancel-wizard" ${wizard.busy ? 'disabled' : ''}>取消</button></div><div class="stepper">${labels.map((label, i) => `<div class="step" ${wizard.step === i ? 'aria-current="step"' : ''}><b>${i + 1}</b>${label}</div>`).join('')}</div><div class="panel wizard-body">${wizardBody()}</div>${wizard.error ? `<div class="form-error" role="alert">${esc(wizard.error)}</div>` : ''}<div class="wizard-footer"><button class="button" data-action="wizard-back" ${wizard.step === 0 || wizard.busy ? 'disabled' : ''}>上一步</button><div class="actions">${wizard.step === 3 ? `<button class="button" data-action="save-draft" ${wizard.busy ? 'disabled' : ''}>保存草稿</button><button class="button button-primary" data-action="start-new" ${wizard.busy ? 'disabled' : ''}>${wizard.busy ? '正在保存…' : '保存并启动模拟'}</button>` : `<button class="button button-primary" data-action="wizard-next">下一步</button>`}</div></div><p class="form-note">策略条件与资金配置分别保存。启动前仅保存草稿，不产生模拟订单。</p>`;
  }

  function wizardCodeFields(strategy, params) {
    if (strategy.id === KELTNER_DMI_STRATEGY) {
      const fields = dmiFields.map(([key, label, bounds]) =>
        `<label class="field"><span>${label}</span><input type="number" ${bounds} data-wizard-param="${key}" value="${esc(params[key])}"></label>`
      );
      return `<div class="field-grid gap">
        ${fields.join('')}
        <div class="field">
          <label class="checkbox-label"><input type="checkbox" data-wizard-param="adx_enabled" aria-controls="wizard-adx-limit" ${params.adx_enabled ? 'checked' : ''}>启用 ADX 过滤</label>
          <label class="field" id="wizard-adx-limit" ${params.adx_enabled ? '' : 'hidden'}><span>ADX 必须低于 · 点</span><input type="number" min="0.01" max="100" step="any" data-wizard-param="adx_max" value="${esc(params.adx_max)}"></label>
        </div>
      </div>
      <p class="form-note">收盘越过蓝轨后，等待关键 K 收回橙轨，再检查 DMI。止损取触发至关键 K 的区间极值，止盈固定为 1R。</p>`;
    }
    return `<div class="field-grid gap">
      <label class="field"><span>交叉前连续同向根数 N</span><select data-wizard-param="prior_bars">${selectedOptions([3, 4, 5, 6, 7, 8, 9, 10], params.prior_bars)}</select><small>含交叉当根实际检查 N+1 次变化；下一根起寻找关键K。</small></label>
      <label class="field"><span>退出方式</span><select data-wizard-param="exit_model">${selectedOptions(Object.entries(exitNames), params.exit_model)}</select><small>四种退出独立运行，保留代码策略完整语义。</small></label>
    </div><p class="form-note">固定指标：橙色 EMA10、白色 SMA10、Wilder RSI14。斜率与等待状态由代码处理。</p>`;
  }

  function validateCodeParameters(strategy, params) {
    if (strategy?.id !== KELTNER_DMI_STRATEGY) return '';
    if (!Number.isInteger(params.length) || params.length < 2 || params.length > 500) return '肯特纳周期须为 2–500 根的整数。';
    if (!Number.isInteger(params.dmi_length) || params.dmi_length < 2 || params.dmi_length > 100) return 'DMI / ADX 周期须为 2–100 根的整数。';
    if (!finite(params.inner_multiplier) || !finite(params.outer_multiplier) ||
        params.inner_multiplier < 0.01 || params.outer_multiplier > 25 || params.outer_multiplier <= params.inner_multiplier) {
      return '橙轨和蓝轨倍数须介于 0.01–25，蓝轨倍数须大于橙轨。';
    }
    if (!finite(params.max_adverse_di_points) || params.max_adverse_di_points < 0 || params.max_adverse_di_points > 100) {
      return '反向 DI 最大领先须介于 0–100 点。';
    }
    if (!finite(params.adx_max) || params.adx_max < 0.01 || params.adx_max > 100) return 'ADX 阈值须介于 0.01–100。';
    return '';
  }

  function wizardBody() {
    const wizard = state.wizard, strategy = wizardStrategy(), account = wizard.account;
    if (wizard.step === 0) return `<h3>选择一个已保存的策略版本</h3><div class="choice-grid">${strategies().map(item => `<button class="choice" data-wizard-strategy="${esc(item.id)}" aria-pressed="${wizard.strategyId === item.id}"><span class="pill">${item.kind === 'manual' ? '网页手动编排' : '代码策略'} · v${esc(item.version)}</span><strong>${esc(item.name)}</strong><p>${esc(item.description || (item.kind === 'manual' ? manualSummary(item.definition) : '使用完整代码规则，公开参数可在下方配置。'))}</p></button>`).join('')}</div>${!strategies().length ? '<p class="form-note">请先到策略库创建一个简单策略。</p><button class="button gap-small" data-action="new-strategy">创建简单策略</button>' : ''}${strategy?.kind === 'code' ? wizardCodeFields(strategy, wizard.params) : strategy ? `<div class="notice gap">${esc(manualSummary(strategy.definition))}</div><p class="form-note">需要改变交易条件时，在策略库保存新版本；资金与币种在后续步骤配置。</p>` : ''}`;
    if (wizard.step === 1) {
      const symbols = state.bootstrap?.market?.symbols || [];
      const isDmi = strategy?.id === KELTNER_DMI_STRATEGY;
      const intervals = isDmi ? [...new Set([wizardDefaultInterval(strategy), wizard.legacyDmiInterval].filter(Boolean))] :
        state.bootstrap?.intervals || ['1m', '5m', '15m', '30m', '1h', '4h', '1d'];
      const intervalHint = isDmi ? '双肯特纳 DMI 逆势的新任务固定使用 1 小时。' : '指标周期按当前 K 线根数计算。';
      return `<h3>选择验证市场</h3><div class="field-grid gap"><label class="field"><span>币种 · Binance USDT 永续</span><input data-wizard="symbol" list="contract-symbols" value="${esc(wizard.symbol)}" placeholder="例如 ETHUSDT" autocomplete="off" maxlength="30"><datalist id="contract-symbols">${symbols.map(item => `<option value="${esc(item.symbol)}">${esc(item.base_asset || '')}</option>`).join('')}</datalist><small>${symbols.length ? `可搜索 ${symbols.length} 个公开合约；仅做模拟交易。` : '行情目录暂不可用，可填写合约代码，启动时由后台核验。'}</small></label><label class="field"><span>策略运行周期</span><select data-wizard="interval" ${intervals.length === 1 ? 'disabled' : ''}>${selectedOptions(intervals, wizard.interval)}</select><small>${intervalHint}</small></label></div><div class="gap">${inputField('任务名称', 'name', wizard.name, 'maxlength="80" placeholder="例如 ETH · 均线对照A"')}</div>${state.bootstrap?.market?.error ? `<div class="notice warning gap">行情目录状态：${esc(state.bootstrap.market.error)}</div>` : ''}`;
    }
    if (wizard.step === 2) return `<h3>设置这个任务的独立资金</h3><div class="field-grid gap">${inputField('初始本金 · USDT', 'account.initial_capital', account.initial_capital, 'type="number" min="0.01" step="any"')}<label class="field"><span>每笔金额的含义</span><select data-wizard="account.sizing">${selectedOptions([['margin', '每笔保证金'], ['notional', '每笔目标名义金额']], account.sizing || 'margin')}</select><small>保证金 × 杠杆 = 目标名义金额。</small></label>${inputField(`${account.sizing === 'notional' ? '每笔目标名义金额' : '每笔保证金'} · USDT`, 'account.order_amount', account.order_amount, 'type="number" min="0.01" step="any"')}${inputField('杠杆 · 倍', 'account.leverage', account.leverage, 'type="number" min="1" step="1"')}${inputField('单边手续费 · %', 'account.fee_percent', account.fee_percent, 'type="number" min="0" max="99" step="any"', '例如 0.05 表示单边万分之五。')}${inputField('不利滑点 · ticks', 'account.slippage_ticks', account.slippage_ticks, 'type="number" min="0" step="1"', '按当前合约最小价格跳动计算。')}</div><div id="sizing-preview" class="notice gap">${sizingPreview(account)}</div><p class="form-note">每笔金额固定，不随账户盈利自动复利。最终数量按合约步长向下取整；资金不足时记录拒单原因。</p>`;
    return `<h3>核对本次独立实验</h3><dl class="summary-list gap"><dt>任务名称</dt><dd>${esc(wizard.name)}</dd><dt>策略 / 版本</dt><dd>${esc(strategy?.name || '')} · v${esc(strategy?.version || '')} · ${strategy?.kind === 'manual' ? '手动编排' : '代码部署'}</dd><dt>市场 / 周期</dt><dd>${esc(wizard.symbol)} / ${esc(wizard.interval)}</dd><dt>交易规则</dt><dd>${esc(strategy?.kind === 'code' ? codeRuleSummary(strategy, wizard.params) : manualSummary(strategy?.definition))}</dd><dt>独立本金</dt><dd>${number(account.initial_capital)} USDT</dd><dt>每笔配置</dt><dd>${account.sizing === 'notional' ? '名义金额' : '保证金'} ${number(account.order_amount)} USDT · ${price(account.leverage)} 倍杠杆</dd><dt>实际资金含义</dt><dd>${sizingPreview(account)}</dd><dt>单边费用</dt><dd>手续费 ${price(account.fee_percent)}% · 不利滑点 ${price(account.slippage_ticks)} ticks</dd></dl><div class="notice gap">${esc(state.bootstrap?.app?.execution_note || '启动后接入实时行情，历史仅做预热；收盘信号在下一笔有效报价模拟成交。')} 当前不计资金费、标记价触发和强平。</div><p class="form-note">保存草稿仅记录设置；启动后后台独立运行。关闭网页不会停止仍在运行的后台。</p>`;
  }

  function sizingPreview(account) {
    const amount = Number(account.order_amount), leverage = Number(account.leverage);
    const notional = account.sizing === 'notional' ? amount : amount * leverage;
    const margin = account.sizing === 'notional' ? amount / leverage : amount;
    return `目标保证金 ${number(margin)} U · 目标名义金额 ${number(notional)} U（数量取整前）`;
  }

  function validateWizard(step = state.wizard.step) {
    const wizard = state.wizard, account = wizard.account;
    const strategy = wizardStrategy();
    if (!strategy) return '请选择一个已保存的策略。';
    const paramError = validateCodeParameters(strategy, wizard.params);
    if (paramError) return paramError;
    if (step >= 1) {
      if (!wizard.name.trim()) return '请填写任务名称。';
      if (!/^[A-Z0-9]+USDT$/.test(wizard.symbol)) return '请填写大写的 USDT 永续合约代码，例如 ETHUSDT。';
      if (!(state.bootstrap?.intervals || []).includes(wizard.interval)) return '请选择支持的K线周期。';
      if (strategy.id === KELTNER_DMI_STRATEGY && wizard.interval !== wizardDefaultInterval(strategy) &&
          wizard.interval !== wizard.legacyDmiInterval) return '双肯特纳 DMI 逆势任务的周期须为 1h。';
    }
    if (step >= 2) {
      for (const key of ['initial_capital', 'order_amount', 'leverage']) if (!finite(account[key]) || Number(account[key]) <= 0) return '本金、每笔金额和杠杆必须大于0。';
      if (!finite(account.fee_percent) || Number(account.fee_percent) < 0 || Number(account.fee_percent) >= 100) return '手续费须介于0%（含）与100%之间。';
      if (!Number.isInteger(Number(account.slippage_ticks)) || Number(account.slippage_ticks) < 0) return '滑点须为大于等于0的整数 ticks。';
    }
    return '';
  }

  async function saveTask(start) {
    const wizard = state.wizard, error = validateWizard(3);
    if (error) { wizard.error = error; renderWizard(); return; }
    const selected = wizardStrategy();
    const strategy = {id: selected.id, kind: selected.kind, name: selected.name, version: selected.version, params: selected.kind === 'code' ? clone(wizard.params) : {}};
    if (selected.kind === 'manual') strategy.definition = clone(selected.definition);
    const body = {name: wizard.name.trim(), symbol: wizard.symbol, interval: wizard.interval, strategy, account: clone(wizard.account), start: start && !wizard.editId};
    wizard.busy = true; wizard.error = ''; renderWizard();
    try {
      const result = await api(wizard.editId ? `/api/tasks/${encodeURIComponent(wizard.editId)}` : '/api/tasks', {method: wizard.editId ? 'PUT' : 'POST', body: JSON.stringify(body)});
      const id = result.id || result.task?.id || wizard.editId;
      if (!id) throw new Error('后台未返回任务编号。');
      if (start && wizard.editId) await api(`/api/tasks/${encodeURIComponent(id)}/action`, {method: 'POST', body: JSON.stringify({action: 'start'})});
      await refreshTaskList(); openTask(id); notify(start ? '任务已提交启动。行情与订单状态将在任务面板显示。' : '草稿已保存，尚未启动模拟交易。');
    } catch (failure) { wizard.busy = false; wizard.error = failure.message; if (state.view === 'wizard') renderWizard(); }
  }

  function defaultDefinition() {
    return {
      indicators: [{id: 'ema', type: 'EMA', length: 10, source: 'close'}, {id: 'sma', type: 'SMA', length: 10, source: 'close'}, {id: 'rsi', type: 'RSI', length: 14, source: 'close'}],
      long: {enabled: true, logic: 'all', conditions: [{left: 'ema', op: 'cross_up', right: 'sma'}, {left: 'rsi', op: 'gt', right: 50}]},
      short: {enabled: true, logic: 'all', conditions: [{left: 'ema', op: 'cross_down', right: 'sma'}, {left: 'rsi', op: 'lt', right: 50}]},
      long_exit: {enabled: false, logic: 'all', conditions: []}, short_exit: {enabled: false, logic: 'all', conditions: []},
      exit: {stop_type: 'percent', stop_percent: 1, stop_indicator: 'ema', reward_risk: 1.5},
    };
  }

  function beginEditor(id = null) {
    const existing = id ? strategyById(id) : null;
    const builtin = Boolean(existing?.id?.startsWith('builtin_'));
    state.editor = {id: builtin ? null : existing?.id || null, name: existing ? `${existing.name}${builtin ? ' · 自定义' : ''}` : '我的双均线策略', definition: clone(existing?.definition || defaultDefinition()), error: '', busy: false};
    const definition = state.editor.definition;
    for (const key of ['long', 'short', 'long_exit', 'short_exit']) if (!definition[key]) definition[key] = {enabled: false, logic: 'all', conditions: []};
    leaveTaskView('editor'); renderSidebar(); renderEditor();
  }

  function indicatorLabel(indicator) { return `${indicator.type}${indicator.length} · ${sourceNames[indicator.source] || indicator.source}`; }
  function references(definition = state.editor?.definition) { return [...Object.entries(sourceNames), ...(definition?.indicators || []).map(item => [item.id, indicatorLabel(item)])]; }
  function refLabel(ref, definition) { return typeof ref === 'number' ? String(ref) : references(definition).find(([id]) => id === ref)?.[1] || String(ref ?? ''); }
  function conditionText(condition, definition) {
    if (condition.op === 'bullish') return 'K线收涨（收盘价 > 开盘价）';
    if (condition.op === 'bearish') return 'K线收跌（收盘价 < 开盘价）';
    if (condition.op === 'wick_above' || condition.op === 'wick_below') return `整根K${condition.op === 'wick_above' ? '严格高于' : '严格低于'} ${refLabel(condition.right, definition)}（含影线，触线不合格）`;
    if (condition.op === 'between') return `${refLabel(condition.left, definition)} 位于 ${condition.include_lower === false ? '(' : '['}${condition.right}, ${condition.upper}${condition.include_upper === false ? ')' : ']'}`;
    return `${refLabel(condition.left, definition)} ${opNames[condition.op] || condition.op} ${refLabel(condition.right, definition)}`;
  }
  function manualSummary(definition) {
    if (!definition) return '简单指标条件策略。';
    const names = (definition.indicators || []).map(item => `${item.type}${item.length}`).join(' / ');
    return `${names}；多单 ${definition.long?.enabled ? definition.long.conditions?.length || 0 : 0} 条、空单 ${definition.short?.enabled ? definition.short.conditions?.length || 0 : 0} 条开仓条件；${definition.exit?.stop_type === 'indicator' ? '指标止损' : `${definition.exit?.stop_percent ?? '—'}% 止损`}、${definition.exit?.reward_risk ?? '—'}R 止盈。`;
  }

  function ruleGroup(key, title) {
    const definition = state.editor.definition, group = definition[key], refs = references(definition);
    return `<section class="panel"><div class="rule-group-heading"><label class="checkbox-label"><input type="checkbox" data-group-enabled="${key}" ${group.enabled ? 'checked' : ''}>${title}</label><select aria-label="${title}组合方式" data-group-logic="${key}">${selectedOptions([['all', '全部满足 AND'], ['any', '任意满足 OR']], group.logic)}</select></div><div class="${!group.enabled ? 'disabled-group' : ''}">${group.conditions.map((condition, index) => {
      const attrs = `data-condition-group="${key}" data-condition-index="${index}"`;
      const unary = ['bullish', 'bearish'].includes(condition.op), wick = ['wick_above', 'wick_below'].includes(condition.op);
      let right = '';
      if (condition.op === 'between') right = `<div class="range-fields"><input type="number" step="any" aria-label="区间下界" ${attrs} data-condition-field="right" value="${esc(condition.right)}"><input type="number" step="any" aria-label="区间上界" ${attrs} data-condition-field="upper" value="${esc(condition.upper)}"><div class="range-options"><label class="checkbox-label"><input type="checkbox" ${attrs} data-condition-field="include_lower" ${condition.include_lower !== false ? 'checked' : ''}>含下界</label><label class="checkbox-label"><input type="checkbox" ${attrs} data-condition-field="include_upper" ${condition.include_upper !== false ? 'checked' : ''}>含上界</label></div></div>`;
      else if (!unary) right = `<div class="condition-right"><select aria-label="条件右值来源" ${attrs} data-condition-field="right_source">${selectedOptions([['__number', '数值'], ...refs], typeof condition.right === 'number' ? '__number' : condition.right)}</select>${typeof condition.right === 'number' ? `<input type="number" step="any" aria-label="条件数值" ${attrs} data-condition-field="right" value="${esc(condition.right)}">` : ''}</div>`;
      else right = '<span class="condition-hint">收盘确认</span>';
      return `<div class="condition-row">${unary || wick ? '<span class="condition-hint">当前整根K线</span>' : `<select aria-label="条件左值" ${attrs} data-condition-field="left">${selectedOptions(refs, condition.left)}</select>`}<select aria-label="条件关系" ${attrs} data-condition-field="op">${selectedOptions(Object.entries(opNames), condition.op)}</select>${right}<button class="button" aria-label="移除此条件" data-remove-condition="${key}:${index}">×</button></div>`;
    }).join('')}<button class="button button-small gap-small" data-add-condition="${key}">＋ 添加条件</button></div></section>`;
  }

  function renderEditor() {
    const editor = state.editor, definition = editor.definition;
    main.innerHTML = `<div class="eyebrow">策略库 / ${editor.id ? '保存新版本' : '创建手动策略'}</div><div class="row"><h1>简单策略编辑器</h1><button class="button" data-action="library" ${editor.busy ? 'disabled' : ''}>返回策略库</button></div><p class="subtitle">通过指标和条件行定义简单规则。所有条件按同一根已确认K线判断；不包含连续同向或交叉后等待状态。</p><label class="field editor-title-field gap"><span>策略名称</span><input data-editor-name value="${esc(editor.name)}" maxlength="80"></label><div class="editor-layout"><section class="panel"><h3>使用的指标</h3><div class="indicator-head"><span>指标</span><span>周期 / 根</span><span>价格来源</span><span></span></div>${definition.indicators.map((indicator, index) => `<div class="indicator-row"><select data-indicator-index="${index}" data-indicator-field="type" aria-label="指标类型">${selectedOptions(['EMA', 'SMA', 'RSI'], indicator.type)}</select><input type="number" min="1" max="500" step="1" data-indicator-index="${index}" data-indicator-field="length" value="${esc(indicator.length)}" aria-label="指标周期"><select data-indicator-index="${index}" data-indicator-field="source" aria-label="指标价格来源">${selectedOptions(Object.entries(sourceNames).filter(([id]) => id !== 'volume'), indicator.source)}</select><button class="button button-small" data-remove-indicator="${index}" aria-label="移除指标">×</button></div>`).join('')}<button class="button button-small gap-small" data-action="add-indicator">＋ 添加指标</button><p class="form-note">OHLC及成交量可直接用于条件。首版提供EMA、SMA、RSI；名称随周期显示，条件引用保持关联。</p></section><section class="panel"><h3>止损与固定止盈</h3><div class="field-grid gap-small"><label class="field"><span>初始止损方式</span><select data-exit-field="stop_type">${selectedOptions([['percent', '距开仓价固定百分比'], ['indicator', '信号K的指标价位']], definition.exit.stop_type)}</select></label>${definition.exit.stop_type === 'indicator' ? `<label class="field"><span>止损参考指标</span><select data-exit-field="stop_indicator">${selectedOptions(definition.indicators.filter(item => item.type !== 'RSI').map(item => [item.id, indicatorLabel(item)]), definition.exit.stop_indicator)}</select></label>` : `<label class="field"><span>止损距离 · %</span><input type="number" min="0.001" step="any" data-exit-field="stop_percent" value="${esc(definition.exit.stop_percent)}"></label>`}<label class="field"><span>固定止盈 · R</span><input type="number" min="0.01" step="any" data-exit-field="reward_risk" value="${esc(definition.exit.reward_risk)}"></label></div><p class="form-note">初始止损在开仓时固定；止盈按初始风险R计算。每个任务同时只持一笔。复杂分阶段退出使用代码策略。</p></section></div><div class="editor-layout">${ruleGroup('long', '做多开仓')}${ruleGroup('short', '做空开仓')}${ruleGroup('long_exit', '多单条件平仓（可选）')}${ruleGroup('short_exit', '空单条件平仓（可选）')}</div><section class="notice gap">条件组采用单层“全部满足 / 任意满足”。“整根K在线上方”比较最低价，“整根K在线下方”比较最高价，均为严格比较且包含影线。</section><section class="panel gap"><h3>规则预览</h3><div id="rule-preview" class="editor-preview gap-small"></div></section>${editor.error ? `<div class="form-error" role="alert">${esc(editor.error)}</div>` : ''}<div class="wizard-footer"><p class="form-note">保存形成策略版本，已有任务继续使用启动时的快照。</p><button class="button button-primary" data-action="save-strategy" ${editor.busy ? 'disabled' : ''}>${editor.busy ? '正在保存…' : editor.id ? '保存为新版本' : '保存策略'}</button></div>`;
    updateRulePreview();
  }

  function updateRulePreview() {
    const target = document.getElementById('rule-preview'); if (!target) return;
    const definition = state.editor.definition;
    target.textContent = [['long', '做多开仓'], ['short', '做空开仓'], ['long_exit', '多单条件平仓'], ['short_exit', '空单条件平仓']].map(([key, title]) => `${title}：${definition[key].enabled ? definition[key].conditions.length ? definition[key].conditions.map(condition => conditionText(condition, definition)).join(definition[key].logic === 'all' ? '，并且 ' : '，或者 ') : '请添加至少一个条件' : '未启用'}`).join('\n');
  }

  async function saveStrategy() {
    const editor = state.editor, definition = editor.definition;
    if (!editor.name.trim()) { editor.error = '请填写策略名称。'; renderEditor(); return; }
    if (!definition.long.enabled && !definition.short.enabled) { editor.error = '请至少启用一个开仓方向。'; renderEditor(); return; }
    for (const key of ['long', 'short', 'long_exit', 'short_exit']) if (definition[key].enabled && !definition[key].conditions.length) { editor.error = '已启用的条件组至少需要一个条件。'; renderEditor(); return; }
    for (const item of definition.indicators) if (!Number.isInteger(Number(item.length)) || Number(item.length) < 1 || Number(item.length) > 500) { editor.error = '指标周期必须为1～500的整数。'; renderEditor(); return; }
    if (!finite(definition.exit.stop_percent) || Number(definition.exit.stop_percent) <= 0 || Number(definition.exit.stop_percent) >= 100 || !finite(definition.exit.reward_risk) || Number(definition.exit.reward_risk) <= 0) { editor.error = '止损百分比须大于0且小于100，止盈R须大于0。'; renderEditor(); return; }
    if (definition.exit.stop_type === 'indicator' && !definition.indicators.some(item => item.id === definition.exit.stop_indicator && ['EMA', 'SMA'].includes(item.type))) { editor.error = '指标止损需要选择一个EMA或SMA价格指标。'; renderEditor(); return; }
    editor.busy = true; editor.error = ''; renderEditor();
    try {
      const result = await api(editor.id ? `/api/strategies/${encodeURIComponent(editor.id)}` : '/api/strategies', {method: 'POST', body: JSON.stringify({name: editor.name.trim(), definition})});
      await bootstrap(); renderLibrary(); notify(`已保存策略${result.version ? ` v${result.version}` : ''}，可以创建独立模拟任务。`);
    } catch (error) { editor.busy = false; editor.error = error.message; if (state.view === 'editor') renderEditor(); }
  }

  function safeColor(value) { return typeof value === 'string' && /^(#[\da-f]{3,8}|[a-z]+|rgba?\([\d\s.,%]+\))$/i.test(value) ? value : '#b894e7'; }
  function indicatorColor(indicator) { return !chartTheme().dark && ['#d8e2f0', '#ffffff', '#fff', 'white'].includes(String(indicator.color).toLowerCase()) ? '#77859d' : safeColor(indicator.color); }
  function chartTheme() {
    const style = getComputedStyle(document.documentElement);
    const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
    return {background: dark ? '#181f2b' : '#ffffff', text: dark ? '#9fadc2' : '#65748b', grid: dark ? '#2a3547' : '#edf0f5', border: dark ? '#303d51' : '#dfe5ef', dark, style};
  }

  function chartOptions(container, height) {
    const theme = chartTheme();
    return {width: container.clientWidth || 600, height, layout: {background: {type: 'solid', color: theme.background}, textColor: theme.text, fontSize: 10, attributionLogo: false}, grid: {vertLines: {color: theme.grid}, horzLines: {color: theme.grid}}, rightPriceScale: {borderColor: theme.border, minimumWidth: 64}, timeScale: {borderColor: theme.border, timeVisible: true, secondsVisible: false, rightOffset: 5, tickMarkFormatter: time => new Intl.DateTimeFormat('zh-CN', {timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}).format(new Date(Number(time) * 1000))}, localization: {locale: 'zh-CN', timeFormatter: time => fullDate(Number(time) * 1000)}, crosshair: {mode: 0}, handleScroll: {vertTouchDrag: false}};
  }

  function chartPriceFormat(data) {
    const symbol = state.bootstrap?.market?.symbols?.find(item => item.symbol === data?.task?.symbol);
    const tick = Number(data?.metadata?.price_tick_size ?? symbol?.tick_size);
    if (!Number.isFinite(tick) || tick <= 0) return {type: 'price', precision: 2, minMove: 0.01};
    // Number() removes trailing zeroes; account for tiny ticks written as 1e-8.
    const [coefficient, exponent = '0'] = String(tick).toLowerCase().split('e');
    const precision = Math.max(0, (coefficient.split('.')[1]?.length || 0) - Number(exponent));
    return {type: 'price', precision, minMove: tick};
  }

  function renderChartLegend(context = state.charts) {
    const node = document.getElementById('chart-legend'), cache = state.history;
    if (!node || !context || state.charts !== context || cache?.taskId !== context.taskId) return;
    if (context.hoverTime !== null && !cache.candles.has(context.hoverTime)) {
      context.hoverTime = null; context.hoverPane = null;
    }
    const hovered = context.hoverTime !== null;
    let time = hovered ? context.hoverTime : undefined;
    if (!hovered) for (let index = context.candleData.length - 1; index >= 0; index--) {
      if (!context.candleData[index].context_only) { time = context.candleData[index].time; break; }
    }
    const label = time === undefined ? '' : `<span>${hovered ? 'K线' : '最新'} · ${esc(msDate(time * 1000))}</span>`;
    const markup = label + context.indicators.map(item => {
      const saved = cache.indicators.get(item.id), value = saved?.values.get(time);
      const preview = finite(value) && saved?.previewTimes?.has(time);
      return `<span><i style="background:${indicatorColor(item)}"></i>${esc(item.name || item.id)} ${price(value)}${preview ? '<small class="indicator-preview-badge">盘中</small>' : ''}</span>`;
    }).join('');
    if (node.innerHTML !== markup) node.innerHTML = markup;
  }

  function chartCrosshairMove(context, pane, event) {
    if (state.charts !== context || state.history?.taskId !== context.taskId || context.sync || context.updating) return;
    const time = typeof event.time === 'number' && Number.isFinite(event.time) ? event.time : null;
    const candle = time === null ? null : state.history?.candles.get(time);
    context.hoverTime = candle && event.point && event.point.x >= 0 && event.point.y >= 0 ? time : null;
    context.hoverPane = context.hoverTime === null ? null : pane;
    renderChartLegend(context);
    context.sync = true;
    try {
      if (context.hoverTime === null) {
        context.chart.clearCrosshairPosition(); context.rsiChart.clearCrosshairPosition();
      } else if (pane === 'main') {
        const entry = [...context.lines].find(([, line]) => line.pane === 'rsi');
        const value = entry && state.history?.indicators.get(entry[0])?.values.get(context.hoverTime);
        if (entry && context.hoverTime !== null && finite(value)) context.rsiChart.setCrosshairPosition(Number(value), context.hoverTime, entry[1].series);
        else context.rsiChart.clearCrosshairPosition();
      } else context.chart.setCrosshairPosition(candle.close, context.hoverTime, context.candles);
    } finally { context.sync = false; }
  }

  function selectedTradeAutoscale(original) {
    const base = original();
    const trade = state.detail && allChartTrades(state.detail).find(item => item.id === state.selectedTrade);
    if (!trade || !state.showPositions) return base;
    const extra = [trade.entry_fill, trade.entry_reference, trade.exit_fill, trade.initial_stop, trade.stop, trade.target, trade.activation_level, ...(trade.stop_history || []).map(item => item.stop)].filter(finite).map(Number);
    if (!extra.length) return base;
    const low = Math.min(...extra, ...(base ? [base.priceRange.minValue] : []));
    const high = Math.max(...extra, ...(base ? [base.priceRange.maxValue] : []));
    return {...(base || {}), priceRange: {minValue: low, maxValue: high > low ? high : low * 1.001}};
  }

  function createCharts() {
    if (!window.LightweightCharts) { document.getElementById('chart-empty').innerHTML = '<strong>图表组件加载失败</strong><span>请刷新页面，或检查本地图表资源。</span>'; return; }
    const priceContainer = document.getElementById('price-chart'), rsiContainer = document.getElementById('rsi-chart');
    const chart = LightweightCharts.createChart(priceContainer, chartOptions(priceContainer, priceContainer.clientHeight || 360));
    const priceFormat = chartPriceFormat(state.detail);
    const candles = chart.addCandlestickSeries({priceFormat, upColor: '#12ad8b', downColor: '#e25e70', borderVisible: false, wickUpColor: '#12ad8b', wickDownColor: '#e25e70', priceLineVisible: true, lastValueVisible: true, autoscaleInfoProvider: selectedTradeAutoscale});
    const volume = chart.addHistogramSeries({priceFormat: {type: 'volume'}, priceScaleId: 'volume', lastValueVisible: false, priceLineVisible: false});
    chart.priceScale('volume').applyOptions({scaleMargins: {top: 0.85, bottom: 0}});
    const rsiChart = LightweightCharts.createChart(rsiContainer, {...chartOptions(rsiContainer, 125), rightPriceScale: {...chartOptions(rsiContainer, 125).rightPriceScale, scaleMargins: {top: 0.12, bottom: 0.12}}});
    const context = {taskId: state.detail.task.id, chart, candles, volume, rsiChart, lines: new Map(), indicators: [], hoverTime: null, hoverPane: null, updating: false, priceFormatKey: JSON.stringify(priceFormat), candleData: [], firstData: true, sync: false, equityChart: null, equitySeries: null, equityContainer: null, hitBoxes: [], resizeObserver: null};
    state.charts = context;
    chart.timeScale().subscribeVisibleLogicalRangeChange(range => { if (range && !context.sync) { context.sync = true; rsiChart.timeScale().setVisibleLogicalRange(range); context.sync = false; } scheduleOverlay(); });
    rsiChart.timeScale().subscribeVisibleLogicalRangeChange(range => { if (range && !context.sync) { context.sync = true; chart.timeScale().setVisibleLogicalRange(range); context.sync = false; } scheduleOverlay(); });
    const resize = () => {
      if (state.charts !== context) return;
      chart.resize(priceContainer.clientWidth || 600, priceContainer.clientHeight || 360);
      rsiChart.resize(rsiContainer.clientWidth || priceContainer.clientWidth || 600, 125);
      scheduleOverlay();
    };
    if (window.ResizeObserver) { context.resizeObserver = new ResizeObserver(resize); context.resizeObserver.observe(priceContainer); }
    priceContainer.addEventListener('pointermove', event => { if (event.buttons) scheduleOverlay(); });
    priceContainer.addEventListener('wheel', scheduleOverlay, {passive: true});
    chart.subscribeClick(event => { if (!event.point) return; const hit = [...context.hitBoxes].reverse().find(box => event.point.x >= box.x1 && event.point.x <= box.x2 && event.point.y >= box.y1 && event.point.y <= box.y2); if (hit) focusTrade(hit.id); });
    chart.subscribeCrosshairMove(event => chartCrosshairMove(context, 'main', event));
    rsiChart.subscribeCrosshairMove(event => chartCrosshairMove(context, 'rsi', event));
    const priceWrap = document.getElementById('price-wrap');
    for (const [container, pane] of [[priceWrap, 'main'], [rsiContainer, 'rsi']]) container.addEventListener('pointerleave', () => {
      if (context.hoverPane === pane) chartCrosshairMove(context, pane, {});
    });
    // Position drawings sit above the canvas; keep their candles inspectable.
    document.getElementById('trade-overlay').addEventListener('pointermove', event => {
      if (state.charts !== context || context.sync || context.updating) return;
      const bounds = priceWrap.getBoundingClientRect(), point = {x: event.clientX - bounds.left, y: event.clientY - bounds.top};
      const time = point.x < chart.timeScale().width() ? chart.timeScale().coordinateToTime(point.x) : null;
      chartCrosshairMove(context, 'main', {time, point});
      const candle = state.history?.candles.get(context.hoverTime);
      if (candle) {
        context.sync = true;
        try { chart.setCrosshairPosition(candle.close, context.hoverTime, candles); }
        finally { context.sync = false; }
      }
    });
  }

  function destroyCharts() {
    const context = state.charts; if (!context) return;
    context.resizeObserver?.disconnect(); context.equityChart?.remove(); context.chart.remove(); context.rsiChart.remove(); state.charts = null;
  }

  function cleanPoints(points, ohlc = false) {
    const byTime = new Map();
    for (const point of points || []) {
      if (!finite(point.time)) continue;
      if (ohlc ? !['open', 'high', 'low', 'close'].every(key => finite(point[key])) : !finite(point.value)) continue;
      byTime.set(Number(point.time), ohlc ? {...point, time: Number(point.time), open: Number(point.open), high: Number(point.high), low: Number(point.low), close: Number(point.close)} : {...point, time: Number(point.time), value: Number(point.value)});
    }
    return [...byTime.values()].sort((a, b) => a.time - b.time);
  }

  function newHistory(taskId) {
    return {taskId, candles: new Map(), indicators: new Map(), hasMore: null, busy: false, promise: null, message: '', error: ''};
  }

  function mergeChartHistory(chart, cache = state.history, replacePreview = false, previewMetadata = null) {
    if (!cache || cache.taskId !== state.taskId) return {candles: [], indicators: []};
    if (replacePreview) {
      for (const [time, candle] of cache.candles) if (candle.closed === false) cache.candles.delete(time);
      for (const saved of cache.indicators.values()) {
        for (const time of saved.previewTimes || []) saved.values.delete(time);
        saved.previewTimes = new Set();
        delete saved.preview;
      }
    }
    for (const candle of cleanPoints(chart?.candles, true)) {
      const old = cache.candles.get(candle.time);
      if (!(old?.closed && candle.closed === false)) cache.candles.set(candle.time, candle);
    }
    for (const indicator of chart?.indicators || []) {
      let saved = cache.indicators.get(indicator.id);
      if (!saved) { saved = {...indicator, values: new Map(), previewTimes: new Set()}; cache.indicators.set(indicator.id, saved); }
      if (!saved.previewTimes) saved.previewTimes = new Set();
      Object.assign(saved, {name: indicator.name, type: indicator.type, pane: indicator.pane, color: indicator.color});
      const points = [...(indicator.data || [])];
      if (indicator.preview?.confirmed === false) points.push({...indicator.preview, preview: true});
      else if (previewMetadata?.confirmed === false && finite(previewMetadata.values?.[indicator.id])) points.push({time: previewMetadata.time, value: previewMetadata.values[indicator.id], preview: true});
      for (const point of cleanPoints(points)) {
        if (point.preview === true || point.confirmed === false) {
          // A known confirmed value must never regress to a late preview.
          if (saved.values.has(point.time) && !saved.previewTimes.has(point.time)) continue;
          saved.values.set(point.time, point.value); saved.previewTimes.add(point.time);
        } else { saved.values.set(point.time, point.value); saved.previewTimes.delete(point.time); }
      }
    }
    return {candles: [...cache.candles.values()].sort((a, b) => a.time - b.time), indicators: [...cache.indicators.values()].map(indicator => ({...indicator, data: [...indicator.values].map(([time, value]) => ({time, value, ...(indicator.previewTimes.has(time) ? {preview: true} : {})})).sort((a, b) => a.time - b.time)}))};
  }

  function updateHistoryControls() {
    const button = document.getElementById('history-button'), label = document.getElementById('history-status'), cache = state.history;
    if (!button || !label || !cache || cache.taskId !== state.taskId) return;
    button.disabled = cache.busy || !cache.candles.size || cache.hasMore === false;
    button.textContent = cache.busy ? '正在加载历史…' : cache.hasMore === false ? '已到已保存的最早K线' : '加载更早K线';
    label.textContent = cache.error || cache.message;
    label.classList.toggle('negative', Boolean(cache.error));
  }

  async function loadChartHistory(around = null) {
    const cache = state.history, taskId = state.taskId;
    if (!cache || cache.taskId !== taskId || state.view !== 'task') return false;
    if (cache.busy) {
      await cache.promise;
      if (state.history !== cache || state.taskId !== taskId || state.view !== 'task') return false;
      if (around !== null && !cache.candles.has(Number(around))) return loadChartHistory(around);
      return true;
    }
    if (around === null && (!cache.candles.size || cache.hasMore === false)) return false;
    const earliest = cache.candles.size ? Math.min(...cache.candles.keys()) : null;
    const query = new URLSearchParams({limit: '500', ...(around !== null ? {around: String(Math.floor(around))} : {before: String(earliest)})});
    cache.busy = true; cache.error = ''; updateHistoryControls();
    cache.promise = (async () => {
      try {
        const payload = await api(`/api/tasks/${encodeURIComponent(taskId)}/chart?${query}`);
        if (state.history !== cache || state.taskId !== taskId || state.view !== 'task') return false;
        const previousCount = cache.candles.size;
        mergeChartHistory(payload, cache);
        if (around === null || (payload.candles?.[0]?.time < earliest)) cache.hasMore = Boolean(payload.has_more);
        const added = cache.candles.size - previousCount;
        cache.message = added ? `已加载 ${added} 根已保存K线；可继续拖动查看。` : around !== null ? '已定位该交易附近的已保存行情。' : '已到该任务已保存的最早K线。';
        updateCharts(state.detail);
        return true;
      } catch (error) {
        if (state.history === cache && state.taskId === taskId && state.view === 'task') { cache.error = `历史行情加载失败：${error.message}`; notify(cache.error, true); }
        return false;
      } finally {
        cache.busy = false;
        if (state.history === cache && state.taskId === taskId && state.view === 'task') updateHistoryControls();
      }
    })();
    return cache.promise;
  }

  function updateCharts(data) {
    const context = state.charts; if (!context) return;
    context.updating = true;
    try {
      const priceFormat = chartPriceFormat(data), priceFormatKey = JSON.stringify(priceFormat);
      if (context.priceFormatKey !== priceFormatKey) {
        context.candles.applyOptions({priceFormat});
        for (const line of context.lines.values()) if (line.pane === 'main') line.series.applyOptions({priceFormat});
        context.priceFormatKey = priceFormatKey;
      }
      if (!state.history || state.history.taskId !== data.task.id) state.history = newHistory(data.task.id);
      const cached = mergeChartHistory(data.chart, state.history, true, data.metadata?.indicator_preview);
      context.indicators = cached.indicators;
      const points = cached.candles, previousFirstTime = context.candleData[0]?.time;
      const previousRange = previousFirstTime !== undefined ? context.chart.timeScale().getVisibleRange() : null;
      context.candleData = points; context.candles.setData(points);
      context.volume.setData(points.map(point => ({time: point.time, value: Number(point.volume) || 0, color: point.close >= point.open ? '#12ad8b33' : '#e25e7033'})));
      document.getElementById('chart-empty').hidden = points.length > 0;
      if (!points.length) document.getElementById('chart-empty').innerHTML = `<strong>${data.task.status === 'draft' ? '草稿尚未启动' : '等待真实行情'}</strong><span>${data.task.status === 'draft' ? '启动后显示真实预热K线与实时行情。' : esc(data.task.connection?.message || '行情到达后自动更新，不显示合成数据。')}</span>`;
      const alive = new Set();
      for (const indicator of cached.indicators) {
        alive.add(indicator.id); const pane = indicator.pane === 'rsi' ? 'rsi' : 'main';
        let line = context.lines.get(indicator.id);
        if (!line) {
          const target = pane === 'rsi' ? context.rsiChart : context.chart;
          const momentum = pane === 'rsi' && ['DMI', 'ADX'].includes(indicator.type);
          const series = target.addLineSeries({
            priceFormat: pane === 'rsi' ? {type: 'price', precision: 2, minMove: 0.01} : priceFormat,
            color: indicatorColor(indicator), lineWidth: 2, title: indicator.name || indicator.id,
            priceLineVisible: false, lastValueVisible: false,
            ...(momentum ? {autoscaleInfoProvider: () => ({priceRange: {minValue: 0, maxValue: 100}})} : {}),
          });
          line = {series, pane, target, data: []}; context.lines.set(indicator.id, line);
          const params = taskStrategy(data.task).params || {};
          const levels = pane !== 'rsi' ? [] : indicator.type === 'RSI' ? [30, 50, 70] :
            indicator.type === 'ADX' && params.adx_enabled && finite(params.adx_max) ? [Number(params.adx_max)] : [];
          for (const level of levels) series.createPriceLine({
            price: level, color: indicator.type === 'ADX' ? indicatorColor(indicator) : chartTheme().grid,
            lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: '',
          });
        }
        line.data = cleanPoints(indicator.data);
        const values = new Map(line.data.map(point => [point.time, point.value]));
        line.series.setData(pane === 'rsi' ? points.map(point => values.has(point.time) ? {time: point.time, value: values.get(point.time)} : {time: point.time}) : line.data);
      }
      for (const [id, line] of context.lines) if (!alive.has(id)) { line.target.removeSeries(line.series); context.lines.delete(id); }
      const oscillators = cached.indicators.filter(indicator => indicator.pane === 'rsi');
      const hasAdx = oscillators.some(indicator => indicator.type === 'ADX');
      const hasDmi = oscillators.some(indicator => indicator.type === 'DMI');
      const oscillatorName = hasAdx ? (hasDmi ? 'DMI / ADX' : 'ADX') : hasDmi ? 'DMI' : 'RSI';
      const oscillatorToggle = document.getElementById('oscillator-toggle');
      oscillatorToggle.hidden = !oscillators.length;
      oscillatorToggle.querySelector('span').textContent = oscillatorName;
      const showOscillator = state.showOscillator && oscillators.length > 0;
      if (!showOscillator && context.hoverPane === 'rsi') { context.hoverTime = null; context.hoverPane = null; }
      document.getElementById('rsi-wrap').hidden = !showOscillator;
      document.getElementById('rsi-chart').setAttribute('aria-label', oscillatorName);
      context.chart.applyOptions({timeScale: {visible: !showOscillator}});
      const markers = [];
      const pointTimes = new Set(points.map(point => point.time));
      for (const trade of allChartTrades(data)) {
        const entry = candleTime(trade.entry_time_ms, data.task.interval);
        const exit = candleTime(trade.exit_time_ms, data.task.interval);
        const signal = candleTime(Number(trade.signal_time_ms) - 1, data.task.interval);
        if (pointTimes.has(signal)) markers.push({time: signal, position: trade.side === 'long' ? 'belowBar' : 'aboveBar', color: '#728bea', shape: 'square', text: '信号'});
        if (pointTimes.has(entry)) markers.push({time: entry, position: trade.side === 'long' ? 'belowBar' : 'aboveBar', color: trade.side === 'long' ? '#12ad8b' : '#e25e70', shape: trade.side === 'long' ? 'arrowUp' : 'arrowDown', text: `${replayOrigin(trade.entry_origin) ? '补算' : ''}成交${trade.side === 'long' ? '多' : '空'}`});
        if (trade.exit_time_ms && pointTimes.has(exit)) markers.push({time: exit, position: trade.side === 'long' ? 'aboveBar' : 'belowBar', color: '#b38ce6', shape: 'circle', text: replayOrigin(trade.exit_origin) ? '补算平' : '平'});
      }
      context.candles.setMarkers(state.showPositions ? markers.sort((a, b) => a.time - b.time) : []);
      if (context.firstData && points.length) { context.chart.timeScale().fitContent(); context.firstData = false; }
      else if (previousRange && previousFirstTime !== points[0]?.time) context.chart.timeScale().setVisibleRange(previousRange);
      updateHistoryControls();
      scheduleOverlay();
    } finally { context.updating = false; renderChartLegend(context); }
  }

  function intervalSeconds(interval) { const match = /^(\d+)([mhdw])$/.exec(interval || ''); return match ? Number(match[1]) * ({m: 60, h: 3600, d: 86400, w: 604800}[match[2]]) : 14400; }
  function candleTime(ms, interval) { return finite(ms) && Number(ms) > 0 ? Math.floor(Number(ms) / 1000 / intervalSeconds(interval)) * intervalSeconds(interval) : null; }
  function allChartTrades(data) { const trades = [...(data.trades || [])]; if (data.position && !trades.some(trade => trade.id === data.position.id)) trades.push(data.position); return trades; }
  function stopTime(item, fallback) {
    const value = item.effective_from_ms ?? item.time_ms ?? item.updated_at_ms ?? item.effective_from ?? item.updated_at;
    return finite(value) ? Number(value) < 100000000000 ? Number(value) * 1000 : Number(value) : fallback;
  }
  let overlayFrame;
  function scheduleOverlay() { cancelAnimationFrame(overlayFrame); overlayFrame = requestAnimationFrame(drawOverlay); }

  function drawOverlay() {
    const context = state.charts, data = state.detail, svg = document.getElementById('trade-overlay');
    if (!context || !data || !svg) return;
    context.hitBoxes = [];
    if (!state.showPositions || !context.candleData.length) { svg.innerHTML = ''; return; }
    const width = document.getElementById('price-wrap').clientWidth, height = document.getElementById('price-wrap').clientHeight;
    const rightWidth = Number(context.chart.priceScale('right').width()) || 0;
    const leftWidth = context.chart.options().leftPriceScale.visible ? Number(context.chart.priceScale('left').width()) || 0 : 0;
    const plotWidth = Math.max(1, width - rightWidth - leftWidth), plotHeight = height - (document.getElementById('rsi-wrap').hidden ? 25 : 0);
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    const interval = intervalSeconds(data.task.interval);
    const timeX = ms => {
      if (!finite(ms)) return null;
      const aligned = candleTime(ms, data.task.interval);
      const coordinate = context.chart.timeScale().timeToCoordinate(aligned);
      if (coordinate !== null) return coordinate;
      const times = context.candleData;
      let lower = 0, upper = times.length;
      while (lower < upper) { const middle = (lower + upper) >> 1; if (times[middle].time < aligned) lower = middle + 1; else upper = middle; }
      let index;
      if (lower === 0) index = (aligned - times[0].time) / interval;
      else if (lower === times.length) index = times.length - 1 + (aligned - times[times.length - 1].time) / interval;
      else index = lower - 1 + (aligned - times[lower - 1].time) / (times[lower].time - times[lower - 1].time);
      return context.chart.timeScale().logicalToCoordinate(index);
    };
    const yPrice = value => finite(value) ? context.candles.priceToCoordinate(Number(value)) : null;
    let markup = `<defs><clipPath id="trade-plot-clip"><rect width="${plotWidth}" height="${plotHeight}"/></clipPath></defs><g clip-path="url(#trade-plot-clip)">`;
    for (const trade of allChartTrades(data)) {
      let x1 = timeX(trade.entry_time_ms), x2 = timeX(trade.exit_time_ms || data.task.last_quote_time_ms || (context.candleData[context.candleData.length - 1].time + interval) * 1000);
      const entry = yPrice(trade.entry_fill), stop = yPrice(trade.initial_stop), target = yPrice(trade.target ?? trade.activation_level);
      if ([x1, x2, entry].some(value => value === null || !Number.isFinite(value))) continue;
      if (x2 < 0 || x1 > plotWidth) continue;
      x2 = Math.max(x2, x1 + 12);
      context.hitBoxes.push({id: trade.id, x1, x2, y1: Math.min(entry, stop ?? entry, target ?? entry) - 4, y2: Math.max(entry, stop ?? entry, target ?? entry) + 4});
      const selected = state.selectedTrade === trade.id, opacity = selected ? 0.19 : 0.08;
      markup += `<g data-trade-id="${esc(trade.id)}"><title>#${esc(shortId(trade.id))} ${trade.side === 'long' ? '多单' : '空单'} · 开仓 ${price(trade.entry_fill)} · ${trade.exit_time_ms ? '已平仓' : '持仓中'}</title>`;
      if (target !== null) markup += `<rect x="${x1}" y="${Math.min(entry, target)}" width="${x2 - x1}" height="${Math.max(1, Math.abs(entry - target))}" fill="#12ad8b" fill-opacity="${opacity}"/>`;
      if (stop !== null) markup += `<rect x="${x1}" y="${Math.min(entry, stop)}" width="${x2 - x1}" height="${Math.max(1, Math.abs(entry - stop))}" fill="#e25e70" fill-opacity="${opacity}"/>`;
      markup += `<line x1="${x1}" y1="${entry}" x2="${x2}" y2="${entry}" stroke="${selected ? '#849cff' : '#8292b1'}" stroke-width="${selected ? 1.5 : 1}"/>`;
      if (stop !== null) markup += `<line x1="${x1}" y1="${stop}" x2="${x2}" y2="${stop}" stroke="#e25e70" stroke-dasharray="4 3" opacity=".65"/>`;
      if (target !== null) markup += `<line x1="${x1}" y1="${target}" x2="${x2}" y2="${target}" stroke="#12ad8b" stroke-dasharray="4 3" opacity=".7"/>`;
      const history = [...(trade.stop_history || [])].sort((a, b) => stopTime(a, trade.entry_time_ms) - stopTime(b, trade.entry_time_ms));
      let previousX = x1, previousY = stop, stepPath = previousY === null ? '' : `M ${x1} ${previousY}`;
      for (const item of history) {
        const nextX = timeX(stopTime(item, trade.entry_time_ms)), nextY = yPrice(item.stop);
        if (nextX === null || nextY === null || nextX < x1 || nextX > x2) continue;
        if (!stepPath) stepPath = `M ${nextX} ${nextY}`; else stepPath += ` H ${nextX} V ${nextY}`;
        previousX = nextX; previousY = nextY;
      }
      if (stepPath && previousY !== null && previousX <= x2) markup += `<path d="${stepPath} H ${x2}" fill="none" stroke="#e25e70" stroke-width="${selected ? 1.8 : 1.2}" opacity=".9"/>`;
      if (selected) markup += `<text x="${Math.max(4, x1 + 5)}" y="${Math.max(13, Math.min(plotHeight - 5, Math.min(entry, target ?? entry, stop ?? entry) - 7))}">#${esc(shortId(trade.id))} ${trade.side === 'long' ? '多头仓位' : '空头仓位'}${trade.target == null ? ' · 激活位' : ''}</text>`;
      markup += '</g>';
    }
    svg.innerHTML = `${markup}</g>`;
  }

  async function focusTrade(id = state.selectedTrade) {
    const data = state.detail; if (!state.charts || !data) return;
    const trade = allChartTrades(data).find(item => item.id === id); if (!trade) return;
    const request = ++state.focusRequest, taskId = data.task.id;
    state.selectedTrade = id; state.tab = 'trades'; renderTab();
    const step = intervalSeconds(data.task.interval), entry = candleTime(trade.entry_time_ms, data.task.interval), exit = candleTime(trade.exit_time_ms || data.task.last_quote_time_ms, data.task.interval) || entry + 5 * step;
    if (!state.history?.candles.has(entry)) await loadChartHistory(entry);
    if (request !== state.focusRequest || state.taskId !== taskId || state.view !== 'task' || state.selectedTrade !== id || !state.charts) return;
    const context = state.charts;
    if (!context.candleData.some(point => point.time === entry)) { notify('该交易附近的已保存K线暂不可用，请查看历史行情状态。', true); return; }
    context.candles.applyOptions({autoscaleInfoProvider: selectedTradeAutoscale});
    context.chart.priceScale('right').applyOptions({autoScale: true});
    context.chart.timeScale().setVisibleRange({from: entry - step * 9, to: Math.max(entry + step * 9, exit + step * 7)});
    scheduleOverlay();
  }

  function drawEquity() {
    const context = state.charts, container = document.getElementById('equity-chart'); if (!context || !container || !window.LightweightCharts) return;
    if (context.equityContainer !== container) {
      context.equityChart?.remove(); context.equityContainer = container; context.equityFirstData = true;
      context.equityChart = LightweightCharts.createChart(container, chartOptions(container, 190));
      context.equitySeries = context.equityChart.addAreaSeries({lineColor: '#718feb', topColor: '#718feb33', bottomColor: '#718feb00', lineWidth: 2, priceLineVisible: false});
    }
    const points = cleanPoints((state.detail.equity || []).map(point => ({time: point.time, value: point.equity})));
    context.equitySeries.setData(points);
    if (context.equityFirstData && points.length) { context.equityChart.timeScale().fitContent(); context.equityFirstData = false; }
  }

  async function taskAction(action) {
    if (state.actionBusy || !state.detail) return;
    const task = state.detail.task, id = task.id;
    if (action === 'stop' && !window.confirm('结束任务将停止开新仓。已有持仓继续执行退出规则，平仓后停止行情订阅。确认结束？')) return;
    if (action === 'close' && !window.confirm('将请求在下一笔有效实时报价平仓，并结束任务。最终成交价格由当时报价决定。确认？')) return;
    if (action === 'force_stop' && !window.confirm('立即结束模拟并保存账户、持仓和策略状态。重新启动后会从保存的计算位置补算至今。确认强制结束？')) return;
    state.actionBusy = true; updateTaskView();
    try {
      await api(`/api/tasks/${encodeURIComponent(id)}/action`, {method: 'POST', body: JSON.stringify({action})});
      if (state.taskId === id && state.view === 'task') await loadTask(true);
      await refreshTaskList();
      notify({
        start: '已提交启动，请查看行情状态。',
        pause: '已暂停模拟；账户和策略保留在暂停位置，恢复后补算期间交易。',
        resume: '已提交恢复模拟，将先补算暂停期间的交易和账户。',
        stop: '已提交结束任务；已有持仓按退出规则处理。',
        close: '已请求下一笔有效报价平仓并结束。',
        force_stop: '已强制结束模拟，保存账户、持仓和策略状态。',
        restart: '已提交重新启动，将从上次计算位置补算至今。',
      }[action] || '操作已提交。');
    } catch (error) { notify(error.message, true); }
    finally { state.actionBusy = false; if (state.view === 'task' && state.detail && state.taskId === id) updateTaskView(); }
  }

  function openTaskRename() {
    if (state.actionBusy || !state.detail || renameDialog.open) return;
    const task = state.detail.task;
    renameDialog.dataset.taskId = task.id;
    renameDialog.dataset.originalName = task.name;
    renameInput.value = task.name;
    renameError.hidden = true;
    renameDialog.showModal();
    renameInput.select();
  }

  function wecomForm(channel, title, description) {
    const id = channel ? `wecom-${channel}` : 'wecom';
    return `<form id="${id}-form" data-channel="${channel}" autocomplete="off">
      <div class="row"><h3>${title}</h3><span id="${id}-config-status" role="status"></span></div>
      ${description ? `<p class="form-note">${description}</p>` : ''}
      <label class="field gap-small">
        <span>群机器人 Webhook 地址</span>
        <input id="${id}-webhook" name="webhook" type="password" aria-label="${title} Webhook 地址"
          autocomplete="new-password" spellcheck="false" required>
      </label>
      <div class="actions gap-small">
        <button id="${id}-test" data-test type="button" class="button">发送测试消息</button>
        <button id="${id}-save" type="submit" class="button button-primary">保存地址</button>
      </div>
      <p class="wecom-result" role="status" hidden></p>
    </form>`;
  }

  function wecomStatus(channel) {
    const environment = state.wecomEnvironment;
    if (!environment) return state.wecomConfigured ? 'configured' : 'unconfigured';
    const overview = liveSessions[environment].overview;
    if (!overview) return 'loading';
    if (channel) return overview.notifications?.wecom_channels?.[channel] || 'unsupported';
    return overview.notifications?.wecom_configured ? 'configured' : 'unconfigured';
  }

  function updateWecomDialog() {
    const busy = state.wecomOperation;
    wecom.close.disabled = Boolean(busy);
    for (const form of wecom.forms.querySelectorAll('form')) {
      const status = wecomStatus(form.dataset.channel);
      const available = status !== 'loading' && status !== 'unsupported';
      const configured = status === 'legacy' || status === 'configured';
      const badge = form.querySelector('.row span');
      badge.className = `wecom-status ${configured ? 'positive' : 'warning-text'}`;
      badge.textContent = {legacy: '沿用原机器人', configured: '已配置', unconfigured: '未配置',
        loading: '读取中…', unsupported: '请重启工作台以启用分组'}[status];
      const input = form.elements.webhook;
      const save = form.querySelector('[type="submit"]');
      const test = form.querySelector('[data-test]');
      input.placeholder = configured ? '粘贴新地址可替换' : '粘贴机器人 Webhook 地址';
      input.disabled = save.disabled = Boolean(busy) || !available;
      test.disabled = Boolean(busy) || !configured || Boolean(input.value.trim());
      save.textContent = busy?.form === form && busy.saving ? '正在保存…' : '保存地址';
      test.textContent = busy?.form === form && !busy.saving ? '正在发送…' : '发送测试消息';
    }
  }

  function openWecomSettings() {
    if (wecom.dialog.open) return;
    state.wecomEnvironment = state.view === 'live' ? state.liveEnvironment : null;
    const split = state.wecomEnvironment === 'production';
    document.getElementById('wecom-heading').textContent =
      `${state.wecomEnvironment ? liveEnvironment(state.wecomEnvironment) : '模拟交易'} · 企微机器人`;
    wecom.dialog.classList.toggle('is-split', split);
    wecom.forms.innerHTML = split
      ? wecomForm('trades', '开仓与平仓通知', '开仓成交、保护单确认、平仓成交。') +
        wecomForm('alerts', '其他通知与告警', '拒单、保护单异常、剩余仓位、连接异常与恢复等。')
      : wecomForm('', '群机器人', '');
    updateWecomDialog();
    wecom.dialog.showModal();
    wecom.forms.querySelector('input')?.focus();
  }

  async function submitWecom(form, saving) {
    const environment = state.wecomEnvironment;
    const channel = form.dataset.channel;
    const input = form.elements.webhook;
    const feedback = form.querySelector('.wecom-result');
    const webhook = input.value.trim();
    if (state.wecomOperation || input.disabled || (!saving && form.querySelector('[data-test]').disabled)) return;
    if (saving && !webhook) {
      input.value = '';
      input.reportValidity();
      return;
    }
    state.wecomOperation = {form, saving};
    feedback.hidden = true;
    updateWecomDialog();
    try {
      const path = saving ? '/notifications/wecom' : '/notifications/wecom/test';
      const payload = channel ? {channel} : {};
      if (saving) payload.webhook = webhook;
      const options = {method: 'POST', body: JSON.stringify(payload)};
      const result = await (environment ? liveApi(path, options, environment) : api(`/api${path}`, options));
      if (saving) {
        if (result.wecom_configured !== true || (channel && result.wecom_channels?.[channel] !== 'configured')) {
          throw new Error('Robot not configured');
        }
        if (environment) {
          const live = liveSessions[environment];
          live.request++;
          live.loading = false;
          live.overview.notifications = {...live.overview.notifications, ...result};
          if (state.liveEnvironment === environment) loadLive(true);
        } else {
          state.wecomRevision++;
          state.wecomConfigured = true;
          if (state.view === 'task' && state.detail) renderTab();
        }
        input.value = '';
        feedback.textContent = '机器人地址已保存。';
      } else {
        if (result.sent !== true) throw new Error('Test not sent');
        feedback.textContent = '测试消息已发送。';
      }
      feedback.className = 'wecom-result positive';
    } catch {
      feedback.className = 'wecom-result form-error';
      feedback.textContent = saving ? '保存失败，请检查机器人 Webhook 地址后重试。' :
        '测试消息发送失败，请检查机器人地址和群机器人状态。';
    } finally {
      feedback.hidden = false;
      state.wecomOperation = null;
      updateWecomDialog();
    }
  }

  async function setTaskWecom(enabled) {
    if (state.view !== 'task' || !state.detail) return;
    const id = state.detail.task.id;
    if (state.wecomPending.has(id)) return;
    state.wecomPending.add(id);
    renderTab();
    try {
      const result = await api(`/api/tasks/${encodeURIComponent(id)}/notifications`, {
        method: 'POST', body: JSON.stringify({enabled}),
      });
      if (result.id !== id || typeof result.task?.wecom_enabled !== 'boolean') throw new Error('推送开关保存失败。');
      state.taskListRevision++;
      state.tasks = state.tasks.map(task => task.id === id ? {...task, wecom_enabled: result.task.wecom_enabled} : task);
      if (state.bootstrap) state.bootstrap.tasks = state.tasks;
      if (state.detail?.task.id === id && state.view === 'task') {
        state.taskRequest++;
        state.taskBusy = false;
        state.detail.task.wecom_enabled = result.task.wecom_enabled;
      }
      notify(result.task.wecom_enabled ? '已开启该任务的企微推送。' : '已关闭该任务的企微推送。');
    } catch {
      notify('企微推送开关保存失败，请重试。', true);
    } finally {
      state.wecomPending.delete(id);
      if (state.view === 'task' && state.detail?.task.id === id) {
        renderTab();
        document.querySelector('[data-wecom-task]')?.focus();
      }
    }
  }

  wecom.forms.addEventListener('submit', event => {
    event.preventDefault();
    submitWecom(event.target, true);
  });
  wecom.forms.addEventListener('click', event => {
    const button = event.target.closest('[data-test]');
    if (button) submitWecom(button.form, false);
  });
  wecom.forms.addEventListener('input', event => {
    event.target.form.querySelector('.wecom-result').hidden = true;
    updateWecomDialog();
  });
  wecom.close.addEventListener('click', () => wecom.dialog.close());
  wecom.dialog.addEventListener('close', () => { wecom.forms.replaceChildren(); });
  wecom.dialog.addEventListener('cancel', event => {
    if (state.wecomOperation) event.preventDefault();
  });

  async function saveTaskRename(event) {
    event.preventDefault();
    if (renameSave.disabled) return;
    const {taskId, originalName} = renameDialog.dataset;
    const name = renameInput.value.trim();
    if (!name || [...name].length > 200) {
      renameError.textContent = '请输入 1 至 200 个字符的任务名称。';
      renameError.hidden = false;
      renameInput.focus();
      return;
    }
    if (name === originalName) {
      renameDialog.close();
      return;
    }
    renameError.hidden = true;
    renameSave.disabled = renameCancel.disabled = renameInput.disabled = true;
    renameSave.textContent = '保存中…';
    try {
      const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/rename`, {
        method: 'POST', body: JSON.stringify({name}),
      });
      if (result.id !== taskId || typeof result.task?.name !== 'string') throw new Error('后台未返回已保存的任务名称。');
      const savedName = result.task.name;
      state.taskListRevision++;
      state.tasks = state.tasks.map(task => task.id === taskId ? {...task, name: savedName} : task);
      if (state.bootstrap) state.bootstrap.tasks = state.tasks;
      const isCurrentTask = state.view === 'task' && state.taskId === taskId && state.detail?.task.id === taskId;
      if (isCurrentTask) {
        state.taskRequest++;
        state.taskBusy = false;
        state.detail.task.name = savedName;
        if (state.detail.task.config) state.detail.task.config.name = savedName;
        updateTaskView();
      }
      renderSidebar();
      renameDialog.close();
      if (isCurrentTask) document.querySelector('[data-action="rename-task"]')?.focus();
      notify('任务名称已更新。');
    } catch (error) {
      renameError.textContent = error.message;
      renameError.hidden = false;
    } finally {
      renameSave.disabled = renameCancel.disabled = renameInput.disabled = false;
      renameSave.textContent = '保存';
      if (renameDialog.open) renameInput.focus();
    }
  }

  document.getElementById('rename-task-form').addEventListener('submit', saveTaskRename);
  renameCancel.addEventListener('click', () => renameDialog.close());
  renameDialog.addEventListener('cancel', event => {
    if (renameSave.disabled) event.preventDefault();
  });

  function openFolderDialog(mode, id) {
    const environment = state.view === 'live' ? state.liveEnvironment : null;
    const listing = environment ? state.live.overview : state;
    if (!Array.isArray(listing?.folders) || folderDialog.open) return;
    const folder = listing.folders.find(item => item.id === id);
    const task = listing.tasks.find(item => item.id === id);
    const moving = mode === 'move';
    if ((mode === 'edit' && !folder) || (moving && !task)) return;
    state.folderEdit = {mode, id, environment};
    const title = moving ? '移动到文件夹' : mode === 'edit' ? '编辑文件夹' : '新建文件夹';
    document.getElementById('task-folder-heading').textContent = environment
      ? `${title} · ${liveEnvironments[environment]}` : title;
    document.getElementById('task-folder-name-field').hidden = moving;
    document.getElementById('task-folder-target-field').hidden = !moving;
    folderName.value = folder?.name || '';
    folderName.required = !moving;
    folderDelete.hidden = mode !== 'edit';
    folderError.hidden = true;
    if (moving) {
      const options = [['', '未归类'], ...listing.folders.map(item => [item.id, item.name])];
      folderTarget.innerHTML = selectedOptions(options, task.folder_id || '');
    }
    folderSave.textContent = moving ? '移动' : '保存';
    folderDialog.showModal();
    (moving ? folderTarget : folderName).focus();
  }

  async function saveFolder(remove = false) {
    if (folderSave.disabled || !state.folderEdit) return;
    const {mode, id, environment} = state.folderEdit;
    const name = folderName.value.trim();
    const target = folderTarget.value || null;
    const path = '/task-folders' + (id ? `/${encodeURIComponent(id)}` : '');
    const request = (endpoint, options) => environment
      ? liveApi(endpoint, options, environment) : api(`/api${endpoint}`, options);
    if (mode !== 'move' && !remove && !name) {
      folderError.textContent = '请输入文件夹名称。';
      folderError.hidden = false;
      folderName.focus();
      return;
    }
    folderError.hidden = true;
    folderSave.disabled = folderDelete.disabled = folderCancel.disabled = folderName.disabled = folderTarget.disabled = true;
    try {
      let message, update;
      if (mode === 'move') {
        const result = await request(`/tasks/${encodeURIComponent(id)}/folder`, {
          method: 'POST', body: JSON.stringify({folder_id: target}),
        });
        update = listing => {
          listing.tasks = listing.tasks.map(task => task.id === id ? {...task, folder_id: result.folder_id} : task);
        };
        if (result.folder_id) setFolderCollapsed(result.folder_id, false, environment);
        message = result.folder_id ? '任务已移入文件夹。' : '任务已移到未归类。';
      } else if (remove) {
        await request(path, {method: 'DELETE'});
        update = listing => {
          listing.folders = listing.folders.filter(folder => folder.id !== id);
          listing.tasks = listing.tasks.map(task => task.folder_id === id ? {...task, folder_id: null} : task);
        };
        setFolderCollapsed(id, false, environment);
        message = '文件夹已删除，里面的任务已移到未归类。';
      } else {
        const {folder} = await request(path, {method: id ? 'PUT' : 'POST', body: JSON.stringify({name})});
        update = listing => {
          listing.folders = id ? listing.folders.map(item => item.id === id ? folder : item) : [...listing.folders, folder];
        };
        message = id ? '文件夹已改名。' : '文件夹已创建。';
      }
      if (environment) {
        const live = liveSessions[environment];
        live.request++;
        live.loading = false;
        update(live.overview);
        if (environment === state.liveEnvironment) loadLive(true);
      } else {
        state.taskListRevision++;
        update(state);
        refreshTaskList();
      }
      folderDialog.close();
      renderSidebar();
      notify(message);
    } catch (error) {
      folderError.textContent = error.message;
      folderError.hidden = false;
    } finally {
      folderSave.disabled = folderDelete.disabled = folderCancel.disabled = folderName.disabled = folderTarget.disabled = false;
      if (folderDialog.open) (mode === 'move' ? folderTarget : folderName).focus();
    }
  }

  document.getElementById('task-folder-form').addEventListener('submit', event => {
    event.preventDefault();
    saveFolder();
  });
  folderCancel.addEventListener('click', () => folderDialog.close());
  folderDelete.addEventListener('click', () => {
    if (window.confirm('删除这个文件夹？其中的任务会移到「未归类」。')) saveFolder(true);
  });
  folderDialog.addEventListener('cancel', event => {
    if (folderSave.disabled) event.preventDefault();
  });

  async function deleteTask() {
    if (state.actionBusy || !canDeleteTask(state.detail)) return;
    const task = state.detail.task, id = task.id;
    if (!window.confirm(`删除任务“${task.name}”？\n\n将永久删除此任务及其交易、账户、K线与日志。其他任务和策略库不会受到影响。\n\n建议先在“交易明细”导出CSV保存记录。确认删除？`)) return;
    state.actionBusy = true; state.deletingTaskId = id;
    state.taskRequest++; state.taskBusy = false;
    updateTaskView();
    let deleted = false;
    try {
      const result = await api(`/api/tasks/${encodeURIComponent(id)}`, {method: 'DELETE'});
      if (result.deleted !== true) throw new Error('后台未确认删除，请刷新后核对任务状态。');
      deleted = true; state.deletedTaskIds.add(id);
      state.tasks = state.tasks.filter(item => item.id !== id);
      if (state.bootstrap) state.bootstrap.tasks = (state.bootstrap.tasks || []).filter(item => item.id !== id);
      if (state.taskId === id) {
        const nextId = state.tasks[0]?.id || null, showNext = state.view === 'task';
        state.taskRequest++; state.taskBusy = false; state.focusRequest++;
        state.detail = null; state.history = null; state.selectedTrade = null; state.taskError = '';
        state.tab = 'trades'; state.tabSignature = null; state.tabUi.clear(); state.shellTaskId = null;
        destroyCharts(); state.taskId = null; rememberTask();
        if (showNext && nextId) openTask(nextId);
        else { state.taskId = nextId; rememberTask(); if (showNext) renderEmpty(); }
      }
      renderSidebar(); notify(`已删除任务“${task.name}”，其他任务和策略库保持不变。`);
    } catch (error) { notify(`删除失败：${error.message}`, true); }
    finally {
      state.actionBusy = false; state.deletingTaskId = null;
      if (state.view === 'task' && state.detail?.task.id === state.taskId) updateTaskView();
      if (!deleted && state.view === 'task' && state.taskId === id) loadTask(true);
    }
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('button,[data-trade-id]'); if (!button || button.disabled) return;
    if (button.dataset.taskId) { openTask(button.dataset.taskId); return; }
    if (button.dataset.tab) { state.tab = button.dataset.tab; renderTab(); return; }
    if (button.dataset.tradeId) { focusTrade(button.dataset.tradeId); return; }
    if (button.dataset.useStrategy) { beginWizard({strategyId: button.dataset.useStrategy}); return; }
    if (button.dataset.editStrategy) { beginEditor(button.dataset.editStrategy); return; }
    if (button.dataset.inspectStrategy) {
      const node = document.getElementById(`strategy-detail-${button.dataset.inspectStrategy}`), strategy = strategyById(button.dataset.inspectStrategy);
      if (node && strategy) { node.hidden = !node.hidden; if (!node.hidden) node.innerHTML = jsonBlock(strategy.definition || strategy); }
      return;
    }
    if (button.dataset.wizardStrategy) {
      const wizard = state.wizard;
      const strategy = strategyById(button.dataset.wizardStrategy);
      if (!strategy || wizard.strategyId === strategy.id) return;
      wizard.strategyId = strategy.id;
      wizard.strategySnapshot = null;
      wizard.params = wizardDefaults(strategy);
      if (strategy.id === KELTNER_DMI_STRATEGY || !wizard.intervalCustomized) {
        wizard.interval = wizardDefaultInterval(strategy);
      }
      wizard.error = '';
      renderWizard();
      return;
    }
    if (button.dataset.addCondition) { state.editor.definition[button.dataset.addCondition].conditions.push({left: 'close', op: 'gt', right: state.editor.definition.indicators[0]?.id || 0}); renderEditor(); return; }
    if (button.dataset.removeCondition) { const [key, index] = button.dataset.removeCondition.split(':'); state.editor.definition[key].conditions.splice(Number(index), 1); renderEditor(); return; }
    if (button.dataset.removeIndicator !== undefined) {
      const definition = state.editor.definition, index = Number(button.dataset.removeIndicator), indicator = definition.indicators[index];
      const used = ['long', 'short', 'long_exit', 'short_exit'].some(key => definition[key].conditions.some(condition => condition.left === indicator.id || condition.right === indicator.id)) || (definition.exit.stop_type === 'indicator' && definition.exit.stop_indicator === indicator.id);
      if (used) { notify('该指标仍被交易条件或止损引用，请先调整引用。', true); return; }
      definition.indicators.splice(index, 1); renderEditor(); return;
    }
    const action = button.dataset.action;
    if (action === 'delete-task') { deleteTask(); return; }
    if (action?.startsWith('task-')) { taskAction(action.slice(5)); return; }
    switch (action) {
      case 'theme': {
        const dark = chartTheme().dark; document.documentElement.dataset.theme = dark ? 'light' : 'dark';
        if (state.view === 'task' && state.detail) { const range = state.charts?.chart.timeScale().getVisibleLogicalRange(); taskShell(); updateTaskView(); if (range && state.charts) state.charts.chart.timeScale().setVisibleLogicalRange(range); }
        if (state.view === 'live') { clearLiveChart(); renderLive(); }
        break;
      }
      case 'refresh':
        if (state.view === 'live') loadLive(true);
        else bootstrap(!state.bootstrap).then(ok => { if (ok && state.view === 'task' && state.taskId) loadTask(true); });
        break;
      case 'new-task': if (state.bootstrap) beginWizard(); else notify('请先连接后台。', true); break;
      case 'new-folder': openFolderDialog('create'); break;
      case 'edit-folder': openFolderDialog('edit', button.dataset.folderId); break;
      case 'move-task-folder': openFolderDialog('move', state.taskId); break;
      case 'live-move-folder': openFolderDialog('move', button.dataset.liveId); break;
      case 'toggle-folder':
        setFolderCollapsed(button.dataset.folderId, button.getAttribute('aria-expanded') === 'true');
        renderSidebar();
        break;
      case 'rename-task': openTaskRename(); break;
      case 'wecom-settings': openWecomSettings(); break;
      case 'paper-open': {
        if (state.view !== 'live') break;
        const taskId = state.tasks.find(task => task.id === state.taskId)?.id || state.tasks[0]?.id;
        if (taskId) openTask(taskId);
        else { leaveTaskView('task'); renderSidebar(); renderEmpty(); }
        break;
      }
      case 'live-environment': switchLiveEnvironment(button.dataset.environment); break;
      case 'live-deploy': if (eligibleLiveSource(state.detail?.task)) openLiveConfig('deploy', state.detail.task); break;
      case 'live-select': openLive(button.dataset.liveId); break;
      case 'live-archive-toggle':
        state.live.showArchived = !state.live.showArchived;
        openLive(visibleLiveTasks(state.live)[0]?.id ?? null);
        break;
      case 'live-source': openTask(button.dataset.liveId); break;
      case 'live-edit': {
        const task = state.live.overview?.tasks?.find(item => item.id === button.dataset.liveId);
        if (task) openLiveConfig('edit', task);
        break;
      }
      case 'live-limits': openLiveConfig('limits'); break;
      case 'live-entry-rest': submitLiveAction('entry-rest'); break;
      case 'live-entry-auto': submitLiveAction('entry-auto'); break;
      case 'live-connection': openLiveConnection(); break;
      case 'live-config-cancel': if (!state.liveConfig?.busy) liveDialog.close(); break;
      case 'live-start':
      case 'live-pause':
      case 'live-resume':
      case 'live-stop':
      case 'live-close':
      case 'live-archive':
      case 'live-restore':
      case 'live-delete':
      case 'live-takeover': submitLiveAction(action.slice(5), button.dataset.liveId); break;
      case 'live-pause-all': submitLiveAction('pause'); break;
      case 'live-resume-all': submitLiveAction('resume'); break;
      case 'retry-task': loadTask(true); break;
      case 'library': renderLibrary(); break;
      case 'new-strategy': beginEditor(); break;
      case 'copy-task': if (state.detail) beginWizard({task: state.detail.task}); break;
      case 'edit-draft': if (state.detail) beginWizard({task: state.detail.task, edit: true}); break;
      case 'cancel-wizard': if (state.taskId) openTask(state.taskId); else renderLibrary(); break;
      case 'wizard-back': state.wizard.step = Math.max(0, state.wizard.step - 1); state.wizard.error = ''; renderWizard(); break;
      case 'wizard-next': { const error = validateWizard(); if (error) state.wizard.error = error; else { state.wizard.error = ''; state.wizard.step++; } renderWizard(); break; }
      case 'save-draft': saveTask(false); break;
      case 'start-new': saveTask(true); break;
      case 'save-strategy': saveStrategy(); break;
      case 'add-indicator': { if (state.editor.definition.indicators.length >= 20) { notify('首版最多添加20个指标。', true); break; } let index = 1; while (state.editor.definition.indicators.some(item => item.id === `indicator_${index}`)) index++; state.editor.definition.indicators.push({id: `indicator_${index}`, type: 'EMA', length: 20, source: 'close'}); renderEditor(); break; }
      case 'chart-latest': state.charts?.chart.timeScale().scrollToRealTime(); scheduleOverlay(); break;
      case 'chart-history': loadChartHistory(); break;
      case 'focus-trade': focusTrade(); break;
    }
  });

  function formInput(event, isChange = false) {
    const element = event.target;
    if (element.id === 'task-search') {
      if (state.view === 'live') state.live.search = element.value;
      else state.search = element.value;
      renderSidebar();
      return;
    }
    if (element.hasAttribute('data-wizard')) {
      const key = element.dataset.wizard;
      if (key.startsWith('account.')) { const field = key.slice(8); state.wizard.account[field] = field === 'sizing' ? element.value : element.value === '' ? '' : Number(element.value); }
      else {
        state.wizard[key] = key === 'symbol' ? element.value.trim().toUpperCase() : element.value;
        if (key === 'interval') state.wizard.intervalCustomized = true;
      }
      const preview = document.getElementById('sizing-preview'); if (preview) preview.textContent = sizingPreview(state.wizard.account);
      if (isChange && key === 'account.sizing') renderWizard();
    }
    if (element.hasAttribute('data-wizard-param')) {
      const key = element.dataset.wizardParam;
      if (key === 'adx_enabled') {
        const enabled = element.checked;
        state.wizard.params[key] = enabled;
        const max = state.wizard.params.adx_max;
        if (!enabled && (!finite(max) || max < 0.01 || max > 100)) {
          state.wizard.params.adx_max = wizardDefaults(wizardStrategy()).adx_max;
        }
        if (isChange) renderWizard();
      } else if (key === 'exit_model') {
        state.wizard.params[key] = element.value;
      } else {
        state.wizard.params[key] = element.value === '' ? '' : Number(element.value);
      }
    }
    if (element.hasAttribute('data-editor-name')) state.editor.name = element.value;
    if (element.hasAttribute('data-indicator-index')) {
      const indicator = state.editor.definition.indicators[Number(element.dataset.indicatorIndex)], field = element.dataset.indicatorField;
      indicator[field] = field === 'length' ? Number(element.value) : element.value;
      if (isChange) renderEditor(); else updateRulePreview();
    }
    if (element.hasAttribute('data-group-enabled')) { state.editor.definition[element.dataset.groupEnabled].enabled = element.checked; if (isChange) renderEditor(); }
    if (element.hasAttribute('data-group-logic')) { state.editor.definition[element.dataset.groupLogic].logic = element.value; updateRulePreview(); }
    if (element.hasAttribute('data-exit-field')) {
      const field = element.dataset.exitField; state.editor.definition.exit[field] = ['stop_percent', 'reward_risk'].includes(field) ? element.value === '' ? '' : Number(element.value) : element.value;
      if (field === 'stop_type' && element.value === 'indicator' && !state.editor.definition.indicators.some(item => item.id === state.editor.definition.exit.stop_indicator && item.type !== 'RSI')) state.editor.definition.exit.stop_indicator = state.editor.definition.indicators.find(item => item.type !== 'RSI')?.id || '';
      if (isChange && field === 'stop_type') renderEditor();
    }
    if (element.hasAttribute('data-condition-group')) {
      const condition = state.editor.definition[element.dataset.conditionGroup].conditions[Number(element.dataset.conditionIndex)], field = element.dataset.conditionField;
      if (field === 'right_source') {
        condition.right = element.value === '__number' ? 50 : element.value;
        if (isChange) renderEditor();
      } else if (field === 'op') {
        condition.op = element.value;
        if (!condition.left) condition.left = 'close';
        if (condition.right === undefined) condition.right = state.editor.definition.indicators[0]?.id || 0;
        if (element.value === 'between') { condition.right = typeof condition.right === 'number' ? condition.right : 30; condition.upper = 70; condition.include_lower = true; condition.include_upper = true; }
        if (element.value === 'wick_above' || element.value === 'wick_below') condition.left = element.value === 'wick_above' ? 'low' : 'high';
        if (isChange) renderEditor();
      } else { condition[field] = field.startsWith('include_') ? element.checked : field === 'right' || field === 'upper' ? element.value === '' ? '' : Number(element.value) : element.value; updateRulePreview(); }
    }
    if (isChange && element.hasAttribute('data-trade-filter')) { state.tradeFilter = element.value; renderTab(); }
    if (isChange && element.hasAttribute('data-wecom-task')) setTaskWecom(element.checked);
    if (isChange && element.dataset.toggle) {
      if (element.dataset.toggle === 'oscillator') state.showOscillator = element.checked;
      else state.showPositions = element.checked;
      if (state.detail) updateCharts(state.detail);
    }
  }

  document.addEventListener('input', event => formInput(event));
  document.addEventListener('change', event => formInput(event, true));
  document.addEventListener('keydown', event => { const row = event.target.closest('.trade-row'); if (row && ['Enter', ' '].includes(event.key)) { event.preventDefault(); focusTrade(row.dataset.tradeId); } });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { loadTask(true); loadLive(true); refreshTaskList(); } });
  window.addEventListener('resize', () => { const container = document.getElementById('equity-chart'); if (container && state.charts?.equityChart) state.charts.equityChart.resize(container.clientWidth, 190); scheduleOverlay(); });

  let lastTaskPoll = 0, lastListPoll = 0, lastLivePoll = 0;
  setInterval(() => {
    const now = Date.now(), slow = document.hidden;
    if (!slow && state.view === 'live') updateRetryClock(now);
    if (now - lastTaskPoll >= (slow ? 10000 : 1000)) { lastTaskPoll = now; loadTask(); }
    if (state.bootstrap && now - lastListPoll >= (slow ? 15000 : 3000)) { lastListPoll = now; refreshTaskList(); }
    if (state.view === 'live' && now - lastLivePoll >= (slow ? 15000 : 4000)) { lastLivePoll = now; loadLive(); }
  }, 1000);
  bootstrap(true);
})();
