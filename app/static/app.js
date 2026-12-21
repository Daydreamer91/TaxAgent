/* 慧税通 多 Agent 税务工作台 — 前端逻辑（原生 JS，无外部依赖） */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const DEGRADE_SHORT = { 0: '主源', 1: '重试/备用', 2: '缓存', 3: '关键字' };
  const RISK_LABEL = { low: '低风险', medium: '中风险', high: '高风险' };
  const TYPE_META = {
    filing_submitted: { pill: '已完成 · 已提交', cls: 'sp-completed' },
    filing_rejected: { pill: '已驳回 · 未提交', cls: 'sp-rejected' },
    calculation: { pill: '测算完成', cls: 'sp-completed' },
    tax_qa: { pill: '问答完成', cls: 'sp-completed' },
    clarification: { pill: '需要澄清', cls: 'sp-needs_clarification' },
    error: { pill: '执行失败', cls: 'sp-error' },
  };
  const STATE_LABEL = { running: '执行中', waiting_approval: '待审批', completed: '已完成', rejected: '已驳回', needs_clarification: '待澄清', failed: '失败' };
  const ROLE_FALLBACK = { supervisor: '主管', tax_accountant: '会计' };

  function hasPerm(perm) {
    return !!(state.user && Array.isArray(state.user.permissions) && state.user.permissions.includes(perm));
  }
  function roleText() {
    if (!state.user) return '';
    return state.user.role_label || ROLE_FALLBACK[state.user.role] || state.user.role || '';
  }
  function isSupervisor() { return hasPerm('approval:decide'); }

  const state = {
    token: localStorage.getItem('taxagent_token') || '',
    user: null,
    meta: null,
    enterprises: [],
    threads: [],
    currentThreadId: null,
    currentThread: null,
    busy: false,
    sse: null,
    seenEventIds: new Set(),
    logs: [],
    nodeStatus: {},
    nodeRuns: {},
    nodeLastMsg: {},
    liveMetrics: {},
    invoiceMode: 'enterprise',
  };

  function resetLiveMetrics() {
    state.liveMetrics = {
      intent: null, loadedCount: null, tokensSaved: 0,
      erpLevel: null, invLevel: null, risk: null, loopbacks: 0, totalTax: null,
    };
  }

  // ------------------------------------------------------------------ utils
  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function fmtMoney(v) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return '¥' + Number(v).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function fmtPct(v, digits = 2) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return (Number(v) * 100).toFixed(digits) + '%';
  }
  function fmtTime(ts) {
    if (!ts) return '';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return String(ts).slice(11, 19);
    return d.toLocaleTimeString('zh-CN', { hour12: false });
  }
  function shortTime(ts) {
    if (!ts) return '';
    return String(ts).replace('T', ' ').slice(5, 16);
  }
  function intentLabel(code) {
    return (state.meta && state.meta.pipeline.intent_labels[code]) || code || '—';
  }
  function detailOf(data) {
    if (!data) return '请求失败';
    if (typeof data.detail === 'string') return data.detail;
    if (Array.isArray(data.detail)) return data.detail.map((x) => x.msg || JSON.stringify(x)).join('；');
    return data.message || '请求失败';
  }
  function toast(message, tone = 'blue') {
    const host = $('#toastHost');
    const el = document.createElement('div');
    el.className = `toast ${tone}`;
    el.textContent = message;
    host.appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; setTimeout(() => el.remove(), 320); }, tone === 'red' ? 5200 : 3800);
  }

  // ------------------------------------------------------------------ api
  async function api(path, { method = 'GET', body } = {}) {
    const headers = {};
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let res;
    try {
      res = await fetch(path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined });
    } catch (e) {
      return { ok: false, status: 0, data: { detail: '网络连接失败，请确认后端服务已启动' } };
    }
    let data = null;
    try { data = await res.json(); } catch (_) { /* ignore */ }
    if (res.status === 401 && path !== '/api/auth/login') {
      handleSessionExpired();
    }
    return { ok: res.ok, status: res.status, data };
  }

  function handleSessionExpired() {
    if (!state.token) return;
    state.token = '';
    localStorage.removeItem('taxagent_token');
    closeSSE();
    toast('登录已过期，请重新登录', 'amber');
    showLoginView();
  }

  // ------------------------------------------------------------------ login / session
  function showLoginView() {
    closeSSE();
    $('#appView').classList.add('hidden');
    $('#loginView').classList.remove('hidden');
    $('#loginError').classList.add('hidden');
    $('#loginPassword').value = '';
    setTimeout(() => $('#loginUsername').focus(), 50);
  }

  async function doLogin(username, password) {
    const btn = $('#loginBtn');
    const errEl = $('#loginError');
    errEl.classList.add('hidden');
    btn.disabled = true; btn.textContent = '正在登录…';
    const res = await api('/api/auth/login', { method: 'POST', body: { username, password } });
    btn.disabled = false; btn.textContent = '进入工作台';
    if (!res.ok) {
      errEl.textContent = detailOf(res.data);
      errEl.classList.remove('hidden');
      return;
    }
    state.token = res.data.access_token;
    localStorage.setItem('taxagent_token', state.token);
    $('#loginPassword').value = '';
    const ok = await enterApp();
    if (!ok) { state.token = ''; localStorage.removeItem('taxagent_token'); showLoginView(); }
  }

  async function enterApp() {
    const me = await api('/api/me');
    if (!me.ok) return false;
    state.user = me.data.user;
    state.enterprises = me.data.enterprises || [];
    const meta = await api('/api/meta');
    if (meta.ok) state.meta = meta.data;
    $('#loginView').classList.add('hidden');
    $('#appView').classList.remove('hidden');
    $('#userDisplayName').textContent = state.user.display_name;
    $('#userTenantName').textContent = `${state.user.tenant_name} · ${state.user.username} · ${roleText()}`;
    $('#userAvatar').textContent = (state.user.display_name || '会').slice(-1);
    setupInvoiceUi();
    renderEnterprises();
    renderPromptChips();
    renderPipeline();
    resetLiveMetrics();
    renderMetrics();
    resetPipelineVisual();
    renderResultEmpty();
    $('#currentThreadBadge').textContent = '未选择任务';
    state.currentThreadId = null; state.currentThread = null;
    connectSSE();
    await loadThreads();
    return true;
  }

  function logout() {
    state.token = '';
    localStorage.removeItem('taxagent_token');
    state.user = null; state.currentThreadId = null; state.currentThread = null;
    closeSSE();
    showLoginView();
  }

  // ------------------------------------------------------------------ sidebar
  function renderEnterprises() {
    const host = $('#enterpriseList');
    $('#enterpriseCount').textContent = state.enterprises.length;
    host.innerHTML = state.enterprises.map((e) => `
      <button type="button" class="enterprise-card" data-enterprise="${esc(e.id)}" data-name="${esc(e.name)}">
        <div class="ent-name"><span>${esc(e.name)}</span>${e.alias ? `<span class="ent-alias">${esc(e.alias)}</span>` : ''}</div>
        <div class="ent-meta">
          <span>${esc(e.taxpayer_id)}</span>
          <span class="ent-tag">一般纳税人</span>
          ${e.small_low_profit ? '<span class="ent-tag">小型微利</span>' : ''}
          <span class="ent-tag">${esc(e.tax_period)}</span>
        </div>
        <div class="ent-meta"><span>${esc(e.industry)}</span></div>
      </button>`).join('') || '<div class="thread-empty">当前租户下暂无企业</div>';
  }

  function renderPromptChips() {
    const host = $('#promptChips');
    const ents = state.enterprises;
    if (!ents.length) { host.innerHTML = ''; return; }
    const e0 = ents[0];
    const e2 = ents.length > 1 ? ents[1] : null;
    const chips = [
      { label: '算税并生成申报表', prompt: `帮我算一下${e0.name}这季度的增值税和企业所得税，没问题就直接生成申报表。` },
    ];
    if (e2) chips.push({ label: '触发风控回退重算', prompt: `帮我算一下${e2.name}这季度的增值税和企业所得税，没问题就直接生成申报表。` });
    else chips.push({ label: '缓存降级场景', prompt: `帮我算一下${e0.name}这季度的增值税和企业所得税，没问题就直接生成申报表。` });
    chips.push(
      { label: '只算税，不出表', prompt: `帮我算一下${e0.name}这季度的增值税和企业所得税，先不用生成申报表。` },
      { label: '政策问答', prompt: '业务招待费的进项税额可以抵扣吗？' },
      { label: '申报前风控检查', prompt: `检查一下${e2 ? e2.name : e0.name}本季度的税务风险。` },
    );
    host.innerHTML = chips.map((c) => `<button type="button" class="prompt-chip" data-prompt="${esc(c.prompt)}">${esc(c.label)}</button>`).join('');
  }

  function renderThreads() {
    const host = $('#threadList');
    if (!state.threads.length) { host.innerHTML = '<div class="thread-empty">还没有任务记录，发送一条请求试试。</div>'; return; }
    host.innerHTML = state.threads.map((t) => `
      <button type="button" class="thread-item ${t.thread_id === state.currentThreadId ? 'active' : ''}" data-thread-id="${esc(t.thread_id)}">
        <div class="thread-title">${esc(t.title || t.message || t.thread_id)}</div>
        <div class="thread-meta">
          <span class="thread-status ts-${esc(t.status)}">${esc(STATE_LABEL[t.status] || t.status)}</span>
          <span>${esc(shortTime(t.created_at))}</span>
        </div>
      </button>`).join('');
  }

  async function loadThreads() {
    const res = await api('/api/threads?limit=30');
    if (!res.ok) return;
    state.threads = res.data.threads || [];
    renderThreads();
  }

  // ------------------------------------------------------------------ pipeline
  function nodeMeta(nodeId) {
    if (!state.meta) return { label: nodeId, desc: '' };
    for (const g of state.meta.graph.groups) {
      const n = g.nodes.find((x) => x.id === nodeId);
      if (n) return n;
    }
    return { label: nodeId, desc: '' };
  }
  function nodeLabel(nodeId) { return nodeMeta(nodeId).label || nodeId; }

  function renderPipeline() {
    if (!state.meta) return;
    const groups = state.meta.graph.groups;
    $('#pipelineKicker').textContent = `${state.meta.graph.total_nodes} NODES`;
    $('#pipelineGroups').innerHTML = groups.map((g, idx) => `
      <div class="pipeline-group" data-group="${esc(g.id)}">
        <div class="pg-head">
          <span class="pg-index">${String(idx + 1).padStart(2, '0')}</span>
          <span class="pg-title">${esc(g.name)}</span>
          <span class="pg-tagline">${esc(g.tagline)}</span>
        </div>
        <div class="pg-nodes">
          ${g.nodes.map((n) => `
            <div class="node-chip" data-node="${esc(n.id)}" data-label="${esc(n.label)}" data-desc="${esc(n.desc)}">
              <span class="node-dot"></span>
              <span class="node-name">${esc(n.label)}</span>
              <span class="node-count"></span>
            </div>`).join('')}
        </div>
      </div>`).join('');
  }

  function setNodeStatus(nodeId, status, event) {
    const chip = $(`.node-chip[data-node="${nodeId}"]`);
    if (!chip) return;
    chip.classList.remove('running', 'done', 'error', 'waiting');
    chip.classList.add(status);
    const label = chip.dataset.label || nodeLabel(nodeId);
    const msg = event && event.message ? event.message : (chip.dataset.desc || '');
    chip.title = `${label} · ${msg}`;
    state.nodeStatus[nodeId] = status;
    state.nodeLastMsg[nodeId] = msg;
    if (status === 'done' && event && event.type === 'node_end') {
      state.nodeRuns[nodeId] = (state.nodeRuns[nodeId] || 0) + 1;
      const countEl = $('.node-count', chip);
      countEl.textContent = `×${state.nodeRuns[nodeId]}`;
      countEl.classList.toggle('has', state.nodeRuns[nodeId] > 1);
    }
    refreshActiveGroups();
  }

  function refreshActiveGroups() {
    $$('.pipeline-group').forEach((g) => {
      const anyRunning = !!$('.node-chip.running, .node-chip.waiting', g);
      g.classList.toggle('active', anyRunning);
    });
  }

  function resetPipelineVisual() {
    $$('.node-chip').forEach((chip) => {
      chip.classList.remove('running', 'done', 'error', 'waiting');
      const c = $('.node-count', chip); if (c) { c.textContent = ''; c.classList.remove('has'); }
      chip.title = `${chip.dataset.label || ''} · ${chip.dataset.desc || ''}`;
    });
    state.nodeStatus = {}; state.nodeRuns = {}; state.nodeLastMsg = {};
    clearLogs();
    resetLiveMetrics();
    renderMetrics();
  }

  function showNodeTip(chip) {
    const tip = $('#nodeTip');
    const node = chip.dataset.node;
    const runs = state.nodeRuns[node] || 0;
    const status = state.nodeStatus[node] || 'pending';
    const stLabel = { pending: '未执行', running: '执行中', done: '已完成', error: '异常', waiting: '等待审批' }[status] || status;
    tip.innerHTML = `<b>${esc(chip.dataset.label)}</b>${esc(chip.dataset.desc)}<small>状态：${esc(stLabel)}${runs > 1 ? ` · 已执行 ${runs} 次` : ''}${state.nodeLastMsg[node] ? `<br/>最近事件：${esc(state.nodeLastMsg[node])}` : ''}</small>`;
    const rect = chip.getBoundingClientRect();
    tip.classList.remove('hidden');
    const tipRect = tip.getBoundingClientRect();
    let left = rect.left + rect.width / 2 - tipRect.width / 2;
    left = Math.max(10, Math.min(left, window.innerWidth - tipRect.width - 10));
    let top = rect.bottom + 8;
    if (top + tipRect.height > window.innerHeight - 10) top = rect.top - tipRect.height - 8;
    tip.style.left = `${left}px`; tip.style.top = `${top}px`;
    clearTimeout(showNodeTip._t);
    showNodeTip._t = setTimeout(() => tip.classList.add('hidden'), 4200);
  }

  // ------------------------------------------------------------------ metrics
  function renderMetrics() {
    const lm = state.liveMetrics;
    const model = (state.meta && state.meta.intent_model) || {};
    const cards = [
      {
        label: '意图识别', value: lm.intent ? intentLabel(lm.intent.intent) : '—',
        sub: lm.intent ? `置信度 ${(lm.intent.confidence * 100).toFixed(1)}% · ${Number(lm.intent.latency_ms).toFixed(2)} ms` : '等待分流',
        tone: 'blue',
      },
      {
        label: 'Skills 按需加载', value: lm.loadedCount != null ? `${lm.loadedCount}/4 个` : '—',
        sub: lm.loadedCount != null ? `Calculate 阶段估算节省 ~${lm.tokensSaved || 0} tokens` : '渐进式披露',
        tone: 'purple',
      },
      {
        label: '数据源降级', value: (lm.erpLevel != null || lm.invLevel != null)
          ? `ERP ${DEGRADE_SHORT[lm.erpLevel] ?? '—'} · 发票 ${DEGRADE_SHORT[lm.invLevel] ?? '—'}` : '—',
        sub: '重试 → 备用源 → 缓存 → 关键字',
        tone: Math.max(lm.erpLevel ?? 0, lm.invLevel ?? 0) >= 2 ? 'amber' : 'green',
      },
      {
        label: '风控 / 回退', value: lm.risk ? (RISK_LABEL[lm.risk.risk_level] || lm.risk.risk_level) : '—',
        sub: lm.risk ? `评分 ${lm.risk.risk_score ?? 0} · 已回退 ${lm.loopbacks || 0} 次` : '等待风控扫描',
        tone: lm.risk && lm.risk.risk_level === 'high' ? 'red' : lm.risk && lm.risk.risk_level === 'medium' ? 'amber' : 'green',
      },
      {
        label: '应纳税费合计', value: lm.totalTax != null ? fmtMoney(lm.totalTax) : '—',
        sub: '增值税 + 附加税费 + 企业所得税', tone: 'blue',
      },
      {
        label: '轻量意图模型', value: model.file_size_kb ? `${model.file_size_kb} KB · INT8` : 'INT8',
        sub: '哈希 n-gram + 线性分类器（演示替身）', tone: 'purple',
      },
    ];
    $('#metricsGrid').innerHTML = cards.map((c) => `
      <div class="metric-card tone-${c.tone}">
        <span class="m-label">${esc(c.label)}</span>
        <span class="m-value">${esc(c.value)}</span>
        <span class="m-sub">${esc(c.sub)}</span>
      </div>`).join('');
  }

  function updateMetricsFromEvent(ev) {
    const lm = state.liveMetrics;
    const d = ev.data || {};
    if (ev.type === 'node_end' && ev.phase !== 'error') {
      if (ev.node === 'classify_intent' && d.intent) {
        lm.intent = { intent: d.intent, confidence: d.confidence, latency_ms: d.latency_ms };
      }
      if (ev.node === 'load_skill_packs') {
        if (Array.isArray(d.loaded)) lm.loadedCount = d.loaded.length;
        if (d.skill_metrics && d.skill_metrics.tokens_saved_this_stage != null) {
          const prev = lm.tokensSaved || 0;
          lm.tokensSaved = Math.max(prev, d.skill_metrics.tokens_saved_this_stage);
        }
      }
      if (ev.node === 'fetch_erp' && d.degrade_level != null) lm.erpLevel = d.degrade_level;
      if (ev.node === 'fetch_invoice' && d.degrade_level != null) lm.invLevel = d.degrade_level;
      if (ev.node === 'check_metrics' && d.risk_level) lm.risk = { risk_level: d.risk_level, risk_score: d.risk_score };
      if (ev.node === 'risk_decision' && d.loopback) {
        lm.loopbacks = (lm.loopbacks || 0) + 1;
        lm.risk = { risk_level: d.loopback.risk_level_before || 'high', risk_score: d.loopback.risk_score_before };
      }
      if (ev.node === 'calc_surtax' && d.total_tax != null) lm.totalTax = d.total_tax;
      if (ev.node === 'compose_response') { /* final response will fill exact values */ }
    }
    renderMetrics();
  }

  // ------------------------------------------------------------------ logs
  function clearLogs() {
    state.logs = [];
    const host = $('#logList');
    if (host) host.innerHTML = '<div class="log-empty">等待事件…</div>';
    $('#logCount').textContent = '0 EVENTS';
  }

  function pushLog(entry) {
    state.logs.push(entry);
    if (state.logs.length > 400) state.logs.shift();
    const host = $('#logList');
    const empty = $('.log-empty', host);
    if (empty) empty.remove();
    const el = document.createElement('div');
    el.className = `log-item ${entry.cls || 'l-info'}`;
    el.innerHTML = `<span class="log-time">${esc(entry.time)}</span><div class="log-body"><span class="log-node">${esc(entry.node)}</span><span class="log-msg">${esc(entry.msg)}</span></div>`;
    host.appendChild(el);
    while (host.children.length > 400) host.removeChild(host.firstChild);
    host.scrollTop = host.scrollHeight;
    $('#logCount').textContent = `${state.logs.length} EVENTS`;
  }

  function logClassFor(ev) {
    if (ev.type === 'node_end') {
      if (ev.phase === 'error') return 'l-error';
      if (ev.data && ev.data.loopback) return 'l-loop';
      return 'l-info';
    }
    if (ev.type === 'approval_required' || ev.type === 'approval_resolved') return 'l-approval';
    if (ev.type === 'thread_completed') return 'l-final';
    if (ev.type === 'thread_rejected' || ev.type === 'thread_failed') return 'l-error';
    return 'l-info';
  }

  function describeEvent(ev) {
    const type = ev.type || 'info';
    if (type === 'hello') return null;
    if (type === 'node_start') return null;
    const node = ev.label || nodeLabel(ev.node) || {
      approval_required: '待办通知', approval_resolved: '人工审批', thread_completed: '工作流完成',
      thread_rejected: '工作流驳回', thread_failed: '工作流失败',
    }[type] || '事件';
    let msg = ev.message || '';
    if (!msg && type === 'thread_completed') msg = '任务已完成';
    return { time: fmtTime(ev.ts), node, msg, cls: logClassFor(ev) };
  }

  // ------------------------------------------------------------------ SSE
  function setSseStatus(kind, label) {
    const dot = $('#sseDot');
    dot.classList.remove('connected', 'error');
    if (kind === 'connected') dot.classList.add('connected');
    if (kind === 'error') dot.classList.add('error');
    $('#sseLabel').textContent = label;
  }

  function closeSSE() {
    if (state.sse) { try { state.sse.close(); } catch (_) {} state.sse = null; }
    setSseStatus('idle', '事件流未连接');
  }

  function connectSSE() {
    closeSSE();
    setSseStatus('connecting', '事件流连接中…');
    const es = new EventSource(`/api/events?token=${encodeURIComponent(state.token)}`);
    state.sse = es;
    es.onopen = () => setSseStatus('connected', '事件流已连接（SSE）');
    es.onerror = () => setSseStatus('error', '事件流重连中…');
    const types = ['hello', 'node_start', 'node_end', 'info', 'approval_required', 'approval_resolved', 'thread_completed', 'thread_rejected', 'thread_failed'];
    types.forEach((t) => {
      es.addEventListener(t, (e) => {
        let ev;
        try { ev = JSON.parse(e.data); } catch (_) { return; }
        if (t === 'hello') { setSseStatus('connected', '事件流已连接（SSE）'); return; }
        handleLiveEvent(ev);
      });
    });
  }

  function handleLiveEvent(ev) {
    if (!ev || !ev.thread_id || ev.thread_id !== state.currentThreadId) return;
    if (ev.type === 'approval_resolved') {
      setNodeStatus('approval_gate', 'running', { message: ev.message || '人工审批处理中…' });
    }
    processEvent(ev, { silent: false });
    if (['thread_completed', 'thread_rejected', 'thread_failed'].includes(ev.type)) {
      loadThreads();
    }
  }

  function processEvent(ev, opts = {}) {
    if (ev.id != null) {
      if (state.seenEventIds.has(ev.id)) return;
      state.seenEventIds.add(ev.id);
    }
    const type = ev.type || 'info';
    if (type === 'node_start') {
      setNodeStatus(ev.node, 'running', ev);
      const runningNode = $('#runningNodeText');
      if (runningNode) runningNode.textContent = `${ev.label || nodeLabel(ev.node)} · ${ev.message || ''}`;
      return;
    }
    if (type === 'node_end') {
      setNodeStatus(ev.node, ev.phase === 'error' ? 'error' : 'done', ev);
      updateMetricsFromEvent(ev);
      const entry = describeEvent(ev);
      if (entry) pushLog(entry);
      return;
    }
    if (type === 'approval_required') {
      const runningNode = $('#runningNodeText');
      if (runningNode) runningNode.textContent = 'approval_gate · 已挂起，等待人工审批';
    }
    const entry = describeEvent(ev);
    if (entry) pushLog(entry);
    if (!opts.silent) {
      if (type === 'approval_required') toast(ev.message || '有待审批待办', 'amber');
      if (type === 'thread_completed') toast(ev.message || '任务已完成', 'green');
      if (type === 'thread_rejected') toast(ev.message || '任务已驳回', 'amber');
      if (type === 'thread_failed') toast(ev.message || '任务执行失败', 'red');
    }
  }

  // ------------------------------------------------------------------ result rendering: shared helpers
  function statusPillForResponse(resp) {
    const meta = TYPE_META[resp.type] || { pill: resp.status || '已完成', cls: 'sp-completed' };
    return `<span class="status-pill ${meta.cls}">${esc(meta.pill)}</span>`;
  }

  function metaChips(resp) {
    const ent = resp.enterprise || {};
    const items = [];
    if (ent.name) items.push(`<span class="meta-chip"><b>${esc(ent.name)}</b></span>`);
    if (ent.period) items.push(`<span class="meta-chip">税期 <b>${esc(ent.period)}</b></span>`);
    if (ent.taxpayer_id) items.push(`<span class="meta-chip">${esc(ent.taxpayer_id)}</span>`);
    if (resp.intent && resp.intent.label) items.push(`<span class="meta-chip">意图 <b>${esc(resp.intent.label)}</b>${resp.intent.confidence != null ? ` · ${(resp.intent.confidence * 100).toFixed(0)}%` : ''}</span>`);
    if (resp.metrics && resp.metrics.total_latency_ms != null) items.push(`<span class="meta-chip">总耗时 <b>${(resp.metrics.total_latency_ms / 1000).toFixed(2)} s</b></span>`);
    if (resp.metrics && resp.metrics.calc_round) items.push(`<span class="meta-chip">计算轮次 <b>第 ${resp.metrics.calc_round} 轮</b></span>`);
    if (resp.thread_id) items.push(`<span class="meta-chip" style="font-family:var(--mono)">${esc(resp.thread_id)}</span>`);
    return `<div class="meta-line">${items.join('')}</div>`;
  }

  function renderTaxTiles(ts, opts = {}) {
    if (!ts) return '';
    return `<div class="tax-tiles">
      <div class="tax-tile"><span class="t-label">增值税</span><span class="t-amount">${fmtMoney(ts.vat_payable)}</span><span class="t-note">税负率 ${fmtPct(ts.vat_burden)}${ts.transfer_out ? ` · 转出 ${fmtMoney(ts.transfer_out)}` : ''}</span></div>
      <div class="tax-tile"><span class="t-label">附加税费</span><span class="t-amount">${fmtMoney(ts.surtax_total)}</span><span class="t-note">城建税及两项附加</span></div>
      <div class="tax-tile"><span class="t-label">企业所得税</span><span class="t-amount">${fmtMoney(ts.cit_payable)}</span><span class="t-note">应纳税所得额 ${fmtMoney(ts.taxable_income)}</span></div>
      <div class="tax-tile total"><span class="t-label">应纳税费合计</span><span class="t-amount">${fmtMoney(ts.total_tax)}</span><span class="t-note">${opts.round ? `第 ${opts.round} 轮结果` : '含附加税费与企业所得税'}</span></div>
    </div>`;
  }

  function renderLoopbacks(loopbacks, finalSummary, finalRound) {
    if (!loopbacks || !loopbacks.length) return '';
    const finalVat = finalSummary ? finalSummary.vat_payable : null;
    const finalBurden = finalSummary ? finalSummary.vat_burden : null;
    const finalTotal = finalSummary ? finalSummary.total_tax : null;
    return `<div class="alert alert-amber" style="margin-top:12px">
      <div class="alert-title">⟲ 条件边触发循环回退 ×${loopbacks.length} —— 风控拦截后自动重算</div>
      ${loopbacks.map((l, i) => {
        const afterVat = (i === loopbacks.length - 1 && finalVat != null) ? finalVat : null;
        const afterBurden = (i === loopbacks.length - 1 && finalBurden != null) ? finalBurden : null;
        const afterTotal = (i === loopbacks.length - 1 && finalTotal != null) ? finalTotal : null;
        const before = l.before || {};
        return `<div style="margin-top:6px">
          <b>第 ${l.index} 次回退</b>：${esc(l.reason)}；<b>动作</b>：${esc(l.action_label || l.action || '')}（触发规则：${esc((l.triggered_by || []).join('、'))}）
          <div class="loopback-flow">
            <span class="loopback-pill">应纳增值税 ${fmtMoney(before.vat_payable)}${afterVat != null ? ` → ${fmtMoney(afterVat)}` : ''}</span>
            <span class="loopback-arrow">→</span>
            <span class="loopback-pill">税负率 ${fmtPct(before.vat_burden)}${afterBurden != null ? ` → ${fmtPct(afterBurden)}` : ''}</span>
            <span class="loopback-arrow">→</span>
            <span class="loopback-pill">税费合计 ${fmtMoney(before.total_tax)}${afterTotal != null ? ` → ${fmtMoney(afterTotal)}` : ''}</span>
          </div>
        </div>`;
      }).join('')}
    </div>`;
  }

  function renderRiskList(risks) {
    if (!risks || !risks.length) return '<div class="alert alert-green">✓ 未命中风控规则，未发现需要拦截的异常。</div>';
    return `<div class="risk-list">${risks.map((r) => `
      <div class="risk-item sev-${esc(r.severity)}">
        <div class="risk-head"><span class="sev sev-${esc(r.severity)}">${esc(({ high: '高', medium: '中', low: '低' }[r.severity] || r.severity))}</span><span>${esc(r.title)}</span><span class="info-pill" style="margin-left:auto">+${esc(r.score)} 分</span></div>
        <div class="risk-detail">${esc(r.detail)}</div>
        <div class="risk-suggest">建议：${esc(r.suggestion)}${r.loopback_action ? ' · 可自动回退重算' : ''}</div>
      </div>`).join('')}</div>`;
  }

  function renderReturnTable(rows, highlightLines = []) {
    if (!rows || !rows.length) return '<div class="thread-empty">无表格行</div>';
    return `<div class="table-wrap"><table class="data-table">
      <thead><tr><th>行次</th><th>项目</th><th class="num">金额（元）</th></tr></thead>
      <tbody>${rows.map((r) => `<tr class="${highlightLines.includes(String(r.line)) ? 'highlight' : ''}"><td class="line">${esc(r.line)}</td><td>${esc(r.item)}</td><td class="num">${fmtMoney(r.amount)}</td></tr>`).join('')}</tbody>
    </table></div>`;
  }

  function renderReconChecks(checks) {
    if (!checks || !checks.length) return '';
    return `<div class="pill-list" style="margin-top:8px">${checks.map((c) => `
      <span class="info-pill ${c.status === 'pass' ? 'ok' : 'bad'}" title="${esc(c.name)}：左 ${fmtMoney(c.left)} / 右 ${fmtMoney(c.right)} / 差额 ${fmtMoney(c.diff)}">${c.status === 'pass' ? '✓' : '✕'} ${esc(c.id)} ${esc(c.name)}</span>`).join('')}</div>`;
  }

  function renderDataSources(ds) {
    if (!ds) return '';
    const one = (name, f) => {
      if (!f) return '';
      const tone = (f.degrade_level || 0) >= 2 ? 'warn' : (f.degrade_level || 0) === 1 ? 'blue' : 'ok';
      return `<span class="info-pill ${tone}" title="${esc((f.path || []).join(' → '))}">${name}：${esc(f.degrade_label || '—')}${f.attempts ? `（${f.attempts} 次尝试）` : ''}${f.confidence != null ? ` · 置信度 ${f.confidence}` : ''}</span>`;
    };
    return `<div class="pill-list">${one('ERP', ds.erp)}${one('发票', ds.invoice)}</div>`;
  }

  function renderEvidence(evidence) {
    if (!evidence || !evidence.length) return '';
    return `<div class="pill-list">${evidence.map((e) => `<span class="info-pill blue" title="${esc(e.content || '')}">[${esc(e.id)}] ${esc(e.title || '')}</span>`).join('')}</div>`;
  }

  // ------------------------------------------------------------------ result rendering: main
  function showResultShell(html) {
    $('#resultEmpty').classList.add('hidden');
    const c = $('#resultContent');
    c.classList.remove('hidden');
    c.innerHTML = html;
  }

  function renderResultEmpty() {
    $('#resultContent').classList.add('hidden');
    $('#resultContent').innerHTML = '';
    $('#resultEmpty').classList.remove('hidden');
  }

  function renderRunningCard(threadId, message) {
    showResultShell(`
      <div class="result-header">
        <div class="result-head-row"><span class="status-pill sp-waiting_approval">执行中</span><h3 class="result-title">多 Agent 正在处理请求…</h3></div>
        <p class="result-summary">${esc(message)}</p>
        ${metaChips({ thread_id: threadId })}
      </div>
      <div class="alert alert-blue">
        <div class="alert-title">实时执行进度</div>
        <div id="runningNodeText" style="font-family:var(--mono);font-size:12px">Orchestrator 正在加载三层记忆…</div>
        <div style="margin-top:6px;color:#47618f">右侧流水会随 SSE 事件逐个点亮节点；如命中高风险会自动回退重算，随后在 approval_gate 挂起等待人工审批。</div>
      </div>`);
  }

  function showError(message, resp) {
    showResultShell(`
      <div class="result-header">
        <div class="result-head-row"><span class="status-pill sp-error">执行失败</span><h3 class="result-title">任务未能完成</h3></div>
        <p class="result-summary">${esc(message || '未知错误')}</p>
      </div>
      <div class="alert alert-red"><div class="alert-title">排查建议</div>请确认后端服务运行正常、输入的企业与文本有效，或重新发起一次任务。${resp && resp.answer_text ? `<br/>${esc(resp.answer_text)}` : ''}</div>`);
  }

  function showResponse(resp) {
    if (!resp) { showError('未收到响应数据'); return; }
    // 同步最终指标
    const lm = state.liveMetrics;
    if (resp.tax_summary) lm.totalTax = resp.tax_summary.total_tax;
    if (resp.metrics) {
      if (resp.metrics.loopback_count != null) lm.loopbacks = resp.metrics.loopback_count;
    }
    if (resp.risk_level) lm.risk = { risk_level: resp.risk_level, risk_score: resp.risk_score };
    if (resp.skills && Array.isArray(resp.skills.loaded)) lm.loadedCount = resp.skills.loaded.length;
    if (resp.data_sources) {
      if (resp.data_sources.erp && resp.data_sources.erp.degrade_level != null) lm.erpLevel = resp.data_sources.erp.degrade_level;
      if (resp.data_sources.invoice && resp.data_sources.invoice.degrade_level != null) lm.invLevel = resp.data_sources.invoice.degrade_level;
    }
    if (resp.metrics && resp.metrics.skill_tokens_saved_at_calc != null) lm.tokensSaved = resp.metrics.skill_tokens_saved_at_calc;
    renderMetrics();

    if (resp.type === 'tax_qa') { showTaxQAResponse(resp); return; }
    if (resp.type === 'clarification') { showClarificationResponse(resp); return; }
    if (resp.type === 'error') { showError(resp.summary, resp); return; }

    const ts = resp.tax_summary || {};
    const loopbacks = resp.loopback_history || [];
    const submitted = resp.type === 'filing_submitted' || resp.submission && resp.submission.status === 'accepted';
    const approval = resp.approval || {};
    const submission = resp.submission || {};
    const recon = resp.reconciliation || {};
    const pkg = resp.filing_package || {};
    const dataSources = resp.data_sources || {};
    const skills = resp.skills || {};
    const am = resp.audit_metrics || {};

    let html = `
      <div class="result-header">
        <div class="result-head-row">${statusPillForResponse(resp)}<h3 class="result-title">${esc(resp.title || '任务结果')}</h3></div>
        <p class="result-summary">${esc(resp.summary || '')}</p>
        ${metaChips(resp)}
      </div>`;

    html += `<div class="section"><div class="section-title">税费测算 <small>确定性 Python 公式</small></div>
      ${renderTaxTiles(ts, { round: resp.metrics && resp.metrics.calc_round })}
      ${renderLoopbacks(loopbacks, ts, resp.metrics && resp.metrics.calc_round)}
      <div class="kv-grid" style="margin-top:10px">
        <div class="kv"><span>增值税销项 / 可抵扣进项</span><b>${fmtMoney(ts.output_tax_total)} / ${fmtMoney(ts.input_tax_deductible)}</b></div>
        <div class="kv"><span>进项税额转出（已应用）</span><b>${fmtMoney(ts.transfer_out)}${ts.transfer_out ? '（业务招待类进项）' : ''}</b></div>
        <div class="kv"><span>增值税税负率</span><b>${fmtPct(ts.vat_burden)}（预警阈值 ${fmtPct(am.vat_burden_warn_threshold)}）</b></div>
        <div class="kv"><span>企业所得税实际税负</span><b>${fmtPct(ts.cit_effective_rate, 1)} · ${resp.cit_result && resp.cit_result.qualified_small_low_profit ? '小型微利优惠' : '法定税率'}</b></div>
      </div></div>`;

    if (resp.type !== 'calculation' || resp.risks) {
      const lvl = resp.risk_level || 'low';
      const lvlTone = lvl === 'high' ? 'red' : lvl === 'medium' ? 'amber' : 'green';
      html += `<div class="section"><div class="section-title">风控审核与审批结果 <small>Audit 子图</small></div>
        <div class="alert alert-${lvlTone}" style="margin-bottom:8px">
          <div class="alert-title">风险等级：${esc(RISK_LABEL[lvl] || lvl)} · 评分 ${esc(resp.risk_score ?? 0)}${loopbacks.length ? ` · 自动回退 ${loopbacks.length} 次` : ''}</div>
          ${submitted
            ? `<b>申报提交成功</b>：受理回执 <b>${esc(submission.receipt_no)}</b>${submission.idempotent_replay ? '（幂等重放：复用原回执，未重复提交）' : '（首次提交）'}；审批人 ${esc(approval.approver || '—')}；意见：${esc(approval.comment || '无')}`
            : `<b>申报已驳回，未调用提交接口</b>：审批人 ${esc(approval.approver || '—')}；驳回原因：${esc(approval.comment || '未填写')}`}
        </div>
        ${renderRiskList(resp.risks || [])}
        ${resp.type !== 'calculation' ? `
        <div class="kv-grid" style="margin-top:9px">
          <div class="kv"><span>幂等键（重复确认不会重复申报）</span><b style="font-family:var(--mono);font-size:11px">${esc(submission.idempotency_key || '—')}</b></div>
          <div class="kv"><span>申报包 / checksum</span><b>${esc(pkg.package_id || '—')}${pkg.checksum ? ` · ${esc(pkg.checksum)}` : ''}</b></div>
          <div class="kv"><span>表间勾稽</span><b>${esc(recon.passed ?? '—')}/${esc(recon.total ?? '—')} 通过${recon.failed ? ` · 未通过 ${recon.failed}` : ''}</b></div>
          <div class="kv"><span>数据源降级</span><div style="margin-top:3px">${renderDataSources(dataSources)}</div></div>
          <div class="kv"><span>按需加载的规则包（${(skills.loaded || []).length}/4）</span><div class="pill-list" style="margin-top:3px">${(skills.loaded || []).map((s) => `<span class="info-pill ok">${esc(s)}</span>`).join('')}</div></div>
          <div class="kv"><span>审批记录</span><b>${esc(approval.decision === 'approve' ? '同意申报' : '驳回')} · ${esc(approval.decided_at || '—')}</b></div>
        </div>` : ''}
      </div>`;
    }

    if (resp.vat_return && resp.vat_return.rows) {
      html += `<div class="section"><div class="section-title">申报表草稿 <small>Filing 子图产出</small></div>
        <details class="fold" open><summary>增值税及附加税费申报表（演示简表） · ${resp.vat_return.rows.length} 行</summary>
          <div class="fold-body">${renderReturnTable(resp.vat_return.rows, ['6', '11'])}</div></details>
        <details class="fold"><summary>企业所得税月（季）度预缴申报表（A 类·演示简表） · ${resp.cit_return.rows.length} 行</summary>
          <div class="fold-body">${renderReturnTable(resp.cit_return.rows, ['6', '9'])}</div></details>
        <details class="fold"><summary>表间勾稽校验明细（${recon.passed || 0}/${recon.total || 0} 通过）</summary>
          <div class="fold-body">${renderReconChecks(recon.checks)}</div></details>
      </div>`;
    }

    if ((resp.policy_evidence && resp.policy_evidence.length) || (resp.calc_warnings && resp.calc_warnings.length)) {
      html += `<div class="section"><div class="section-title">政策依据与校验 <small>FastMCP 只读检索</small></div>
        ${renderEvidence(resp.policy_evidence)}
        ${resp.calc_warnings && resp.calc_warnings.length ? `<div class="alert alert-amber" style="margin-top:8px"><b>计算校验警告：</b>${esc(resp.calc_warnings.join('；'))}</div>` : ''}
      </div>`;
    }

    html += `<div class="section"><div class="section-title">完整答复 <small>可复制给客户</small></div>
      <div class="answer-box"><pre>${esc(resp.answer_text || resp.summary || '')}</pre>
      <div class="disclaimer">${esc(resp.disclaimer || '')}</div></div></div>`;

    showResultShell(html);
  }

  function showTaxQAResponse(resp) {
    const qa = resp.qa || {};
    const answerHtml = esc(qa.answer || '').replace(/【([A-Z]+-\d+)】/g, '<span class="cite-inline">【$1】</span>');
    const citations = qa.citations || [];
    let html = `
      <div class="result-header">
        <div class="result-head-row">${statusPillForResponse(resp)}<h3 class="result-title">${esc(resp.title || '政策问答')}</h3></div>
        <p class="result-summary">${esc(resp.summary || '')}</p>
        ${metaChips(resp)}
      </div>
      <div class="section"><div class="section-title">回答 <small>${qa.grounded ? '有知识库依据' : '无足够依据，不编造'} · 本地抽取，未接 LLM</small></div>
        <div class="qa-answer"><div class="qa-quote">${answerHtml}</div></div>
      </div>`;
    if (citations.length) {
      html += `<div class="section"><div class="section-title">政策依据 <small>${citations.length} 条可溯源引用</small></div>
        <div class="citation-list">${citations.map((c) => `
          <div class="citation-card">
            <div class="citation-head"><span class="cite-tag">${esc(c.id)}</span><span>${esc(c.title)}</span><span class="info-pill ${c.effective_status.includes('现行') ? 'ok' : 'warn'}" style="margin-left:auto">${esc(c.effective_status)}</span></div>
            <div class="citation-meta">${esc(c.doc_no || '')}<br/>有效期：${esc(c.effective_from || '—')} ~ ${esc(c.effective_to || '长期')} · 标签：${esc((c.tags || []).join('、'))}</div>
          </div>`).join('')}</div>
      </div>`;
    }
    if (qa.docs && qa.docs.length) {
      html += `<div class="section"><details class="fold"><summary>召回并重排的候选文档（${qa.candidate_count ?? qa.docs.length} 篇中保留 ${qa.docs.length} 篇）</summary>
        <div class="fold-body"><div class="citation-list">${qa.docs.map((d) => `
          <div class="citation-card"><div class="citation-head"><span class="cite-tag">${esc(d.id)}</span><span>${esc(d.title)}</span><span class="info-pill" style="margin-left:auto">score ${Number(d.rerank_score || 0).toFixed(3)}</span></div>
          <div class="citation-meta" style="white-space:pre-wrap">${esc(d.content || '')}</div></div>`).join('')}</div></div></details></div>`;
    }
    html += `<div class="section"><div class="alert alert-blue">${esc(qa.caveat || resp.disclaimer || '')}</div></div>`;
    showResultShell(html);
  }

  function showClarificationResponse(resp) {
    const candidates = resp.candidates || [];
    let html = `
      <div class="result-header">
        <div class="result-head-row">${statusPillForResponse(resp)}<h3 class="result-title">${esc(resp.title || '需要补充信息')}</h3></div>
        <p class="result-summary">${esc(resp.summary || '')}</p>
      </div>
      <div class="alert alert-amber">${esc(resp.answer_text || resp.summary || '')}</div>`;
    if (candidates.length) {
      html += `<div class="section"><div class="section-title">您可以办理的企业 <small>仅显示当前租户内主体</small></div>
        <div class="clarify-actions">${candidates.map((c) => `
          <button type="button" class="btn btn-ghost btn-sm" data-send-prompt="${esc(`帮我算一下${c.name}这季度的增值税和企业所得税，没问题就直接生成申报表。`)}">用「${esc(c.name)}」发起算税申报 →</button>`).join('')}</div></div>`;
    }
    html += `<div class="section"><div class="disclaimer" style="color:#8a97ab;font-size:11.5px">${esc(resp.disclaimer || '')}</div></div>`;
    showResultShell(html);
  }

  function showApproval(payload) {
    if (!payload) { showError('缺少审批负载'); return; }
    const ent = payload.enterprise || {};
    const ts = payload.tax_summary || {};
    const risks = payload.risks || [];
    const loopbacks = payload.loopback_history || [];
    const am = payload.audit_metrics || {};
    const filing = payload.filing || {};
    const ds = payload.data_sources || {};
    const lvl = payload.risk_level || 'low';
    const lvlTone = lvl === 'high' ? 'red' : lvl === 'medium' ? 'amber' : 'green';

    const lm = state.liveMetrics;
    lm.totalTax = ts.total_tax; lm.risk = { risk_level: lvl, risk_score: payload.risk_score }; lm.loopbacks = loopbacks.length;
    if (Array.isArray(payload.skills_loaded)) lm.loadedCount = payload.skills_loaded.length;
    if (ds.erp && ds.erp.degrade_level != null) lm.erpLevel = ds.erp.degrade_level;
    if (ds.invoice && ds.invoice.degrade_level != null) lm.invLevel = ds.invoice.degrade_level;
    renderMetrics();

    const html = `
      <div class="result-header">
        <div class="result-head-row"><span class="status-pill sp-waiting_approval">● 待人工审批 · interrupt 挂起</span><h3 class="result-title">申报前人工复核</h3></div>
        <p class="result-summary">${esc(ent.name || '')} · ${esc(ent.period || '')}：税款已测算、申报表草稿已生成，图线程已持久化挂起，等待主管复核审批。</p>
        <div class="meta-line">
          <span class="meta-chip">${esc(ent.taxpayer_id || '')}</span>
          <span class="meta-chip">${esc(ent.industry || '')}</span>
          <span class="meta-chip">第 <b>${esc(payload.calc_round || 1)}</b> 轮计算</span>
          ${ent.small_low_profit ? '<span class="meta-chip">小型微利企业</span>' : ''}
          <span class="meta-chip" style="font-family:var(--mono)">${esc(payload.thread_id || state.currentThreadId || '')}</span>
        </div>
      </div>

      <div class="section"><div class="section-title">税费测算结果 <small>请核对金额</small></div>
        ${renderTaxTiles(ts, { round: payload.calc_round })}
        ${renderLoopbacks(loopbacks, ts, payload.calc_round)}
      </div>

      <div class="section"><div class="section-title">风控风险提示 <small>Audit 子图 · FastMCP + 规则评分</small></div>
        <div class="alert alert-${lvlTone}" style="margin-bottom:8px"><div class="alert-title">风险等级：${esc(RISK_LABEL[lvl] || lvl)} · 评分 ${esc(payload.risk_score ?? 0)}${loopbacks.length ? ` · 回退重算 ${loopbacks.length} 次` : ''}</div>
        增值税税负率 ${fmtPct(am.vat_burden)}（预警阈值 ${fmtPct(am.vat_burden_warn_threshold)}，行业均值 ${fmtPct(am.industry_avg_vat_burden)}）；${am.pending_entertainment_transfer_out ? `仍有待转出业务招待进项 ${fmtMoney(am.pending_entertainment_transfer_out)}` : '进项转出事项已核实'}；数据源降级等级 L${esc(am.data_degrade_level ?? 0)}。</div>
        ${renderRiskList(risks)}
      </div>

      <div class="section"><div class="section-title">申报表与勾稽 <small>Filing 子图产出</small></div>
        <div class="kv-grid">
          <div class="kv"><span>申报包 / checksum</span><b>${esc(filing.package_id || '—')}${filing.checksum ? ` · ${esc(filing.checksum)}` : ''}</b></div>
          <div class="kv"><span>表间勾稽校验</span><b>${esc(filing.reconciliation && filing.reconciliation.passed)}/${esc(filing.reconciliation && filing.reconciliation.total)} 通过${filing.reconciliation && filing.reconciliation.failed_ids && filing.reconciliation.failed_ids.length ? ` · 未通过 ${esc(filing.reconciliation.failed_ids.join(', '))}` : ''}</b></div>
          <div class="kv"><span>数据来源（四级降级）</span><div style="margin-top:3px">${renderDataSources(ds)}</div></div>
          <div class="kv"><span>已按需加载规则包</span><div class="pill-list" style="margin-top:3px">${(payload.skills_loaded || []).map((s) => `<span class="info-pill ok">${esc(s)}</span>`).join('')}</div></div>
        </div>
        <details class="fold"><summary>增值税及附加税费申报表草稿（${(filing.vat_return_rows || []).length} 行）</summary><div class="fold-body">${renderReturnTable(filing.vat_return_rows, ['6', '11'])}</div></details>
        <details class="fold"><summary>企业所得税预缴申报表草稿（${(filing.cit_return_rows || []).length} 行）</summary><div class="fold-body">${renderReturnTable(filing.cit_return_rows, ['6', '9'])}</div></details>
      </div>

      <div class="section"><div class="section-title">政策依据 <small>本次审核引用</small></div>${renderEvidence(payload.policy_evidence)}</div>

      ${isSupervisor() ? `
      <div class="approval-box">
        <h4>请选择审批结论 <span class="inv-role-chip ok">主管 · 可审批</span></h4>
        <p>${esc(payload.hint || '')} 该线程已通过 Checkpoint 持久化，即使服务重启或第二天审批，也会从当前断点继续执行。</p>
        <textarea id="approvalComment" placeholder="审批意见（驳回时建议填写原因，例如：进项数据需人工核对）"></textarea>
        <div class="approval-actions">
          <button type="button" class="btn btn-success" id="approveBtn">✓ 同意申报并幂等提交</button>
          <button type="button" class="btn btn-danger-outline" id="rejectBtn">✕ 驳回</button>
          <span class="approval-tip">同意后仅唤醒 submit_filing → compose_response</span>
        </div>
      </div>` : `
      <div class="approval-box inv-readonly">
        <h4>等待主管审批 <span class="inv-role-chip">当前角色：${esc(roleText())} · 无审批权限</span></h4>
        <p>当前账号为「${esc(roleText())}」，只有发起算税、生成申报表与上传发票的权限，不能同意或驳回申报。请由本租户的主管账号（如 <b>acme_sup</b> / <b>beta_sup</b>）登录后在「待审批」任务中完成复核与审批。</p>
        <p>该线程已通过 Checkpoint 持久化挂起，主管审批后会从断点继续执行，无需重新计算。</p>
      </div>`}
      <div class="section"><div class="disclaimer" style="color:#8a97ab;font-size:11px;line-height:1.6">${esc(payload.disclaimer || '')}</div></div>`;
    showResultShell(html);
  }

  // ------------------------------------------------------------------ thread sync / actions
  async function syncThread(threadId) {
    const res = await api(`/api/threads/${threadId}`);
    if (!res.ok) { showError(detailOf(res.data)); return; }
    if (threadId !== state.currentThreadId) return;
    state.currentThread = res.data.thread;
    const thread = res.data.thread;
    state.seenEventIds = new Set();
    resetPipelineVisual();
    for (const ev of res.data.events || []) processEvent(ev, { silent: true });
    if (thread.status === 'waiting_approval') {
      if (thread.approval_payload_json) showApproval(thread.approval_payload_json);
      else showError('线程处于待审批状态，但缺少审批负载');
      setNodeStatus('approval_gate', 'waiting', { message: '等待人工审批（interrupt 挂起，已持久化 checkpoint）' });
      const runningNode = $('#runningNodeText');
      if (runningNode) runningNode.textContent = 'approval_gate · 等待人工审批';
    } else if (thread.status === 'completed' || thread.status === 'rejected' || thread.status === 'needs_clarification') {
      if (thread.result_json) showResponse(thread.result_json);
      else showError('任务已结束，但未找到结果数据');
    } else if (thread.status === 'failed') {
      if (thread.result_json) showError(thread.result_json.summary || '任务失败', thread.result_json);
      else showError('任务执行失败');
    } else {
      showError('线程仍在执行中，请稍后刷新');
    }
    renderThreads();
  }

  async function loadThread(threadId) {
    if (state.busy) { toast('当前有任务正在执行，请等待完成或审批后再切换', 'amber'); return; }
    state.currentThreadId = threadId;
    state.currentThread = null;
    $('#currentThreadBadge').textContent = `thread: ${threadId}`;
    renderThreads();
    await syncThread(threadId);
  }

  function newThreadId() {
    const rnd = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2)).replace(/-/g, '').slice(0, 16);
    return `th_${rnd}`;
  }

  function setBusy(busy) {
    state.busy = busy;
    const btn = $('#sendBtn');
    btn.disabled = busy;
    $('#sendSpinner').classList.toggle('hidden', !busy);
    $('#sendBtnLabel').textContent = busy ? '执行中…' : '发送并执行';
    $('#sendHint').textContent = busy ? '节点执行中，可查看右侧实时流水…' : 'Ctrl / ⌘ + Enter 快速发送';
  }

  async function sendMessage() {
    if (state.busy) return;
    const input = $('#messageInput');
    const message = input.value.trim();
    if (!message) { toast('请先输入报税需求', 'amber'); input.focus(); return; }
    const threadId = newThreadId();
    state.currentThreadId = threadId;
    state.currentThread = null;
    state.seenEventIds = new Set();
    $('#currentThreadBadge').textContent = `thread: ${threadId}`;
    resetPipelineVisual();
    renderRunningCard(threadId, message);
    renderThreads();
    setBusy(true);
    try {
      const res = await api('/api/chat', { method: 'POST', body: { message, thread_id: threadId } });
      if (!res.ok) {
        showError(detailOf(res.data));
        toast(detailOf(res.data), 'red');
        return;
      }
      await syncThread(threadId);
      await loadThreads();
    } finally {
      setBusy(false);
    }
  }

  async function approveThread(decision) {
    if (state.busy) return;
    if (!isSupervisor()) {
      toast(`当前角色为「${roleText()}」，无审批权限，请由主管账号登录后审批`, 'amber');
      return;
    }
    const threadId = state.currentThreadId;
    if (!threadId) return;
    const commentEl = $('#approvalComment');
    const comment = commentEl ? commentEl.value.trim() : '';
    if (decision === 'reject' && !comment) {
      toast('驳回时请填写原因，方便后续修正后重发', 'amber');
      if (commentEl) commentEl.focus();
      return;
    }
    const approveBtn = $('#approveBtn'); const rejectBtn = $('#rejectBtn');
    if (approveBtn) approveBtn.disabled = true;
    if (rejectBtn) rejectBtn.disabled = true;
    setBusy(true);
    try {
      const res = await api(`/api/threads/${threadId}/approve`, { method: 'POST', body: { decision, comment } });
      if (!res.ok) {
        toast(detailOf(res.data), 'red');
        // 刷新线程状态，避免界面与服务端不一致
        await syncThread(threadId);
        return;
      }
      await syncThread(threadId);
      await loadThreads();
    } finally {
      setBusy(false);
      const b1 = $('#approveBtn'); const b2 = $('#rejectBtn');
      if (b1) b1.disabled = false;
      if (b2) b2.disabled = false;
    }
  }

  // ------------------------------------------------------------------ invoice upload (floating panel)
  function injectInvoiceStyles() {
    if (document.getElementById('invStyle')) return;
    const style = document.createElement('style');
    style.id = 'invStyle';
    style.textContent = `
      .inv-fab{position:fixed;right:24px;bottom:24px;z-index:950;display:inline-flex;align-items:center;gap:8px;padding:11px 18px;border-radius:999px;border:none;cursor:pointer;background:#2563eb;color:#fff;font-size:13.5px;font-weight:600;box-shadow:0 10px 24px rgba(37,99,235,.32);font-family:inherit}
      .inv-fab:hover{background:#1d4ed8}
      .inv-mask{position:fixed;inset:0;z-index:1200;background:rgba(15,23,42,.46);display:flex;align-items:center;justify-content:center;padding:20px}
      .inv-mask.hidden{display:none}
      .inv-dialog{width:min(900px,96vw);max-height:88vh;overflow:auto;background:#ffffff;color:#1f2d3d;border-radius:14px;box-shadow:0 24px 60px rgba(15,23,42,.3);padding:20px 22px 18px;font-size:13px;line-height:1.6}
      .inv-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:6px}
      .inv-head h4{margin:0;font-size:16.5px;color:#16233c}
      .inv-close{border:none;background:#eef2f8;color:#40506b;width:30px;height:30px;border-radius:8px;font-size:17px;cursor:pointer}
      .inv-tip{margin:4px 0 12px;padding:9px 12px;border-radius:9px;background:#f1f6ff;border:1px solid #d6e4ff;color:#2c4a7c;font-size:12.2px}
      .inv-row{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin-bottom:10px}
      .inv-field{display:flex;flex-direction:column;gap:4px;font-size:12px;color:#5a6a82;min-width:180px;flex:1}
      .inv-field select,.inv-field input{height:34px;border:1px solid #d5deec;border-radius:8px;padding:0 10px;font-size:13px;color:#1f2d3d;background:#fff;font-family:inherit}
      .inv-file{flex:1;min-width:220px;font-size:12.5px}
      .inv-btn{height:34px;padding:0 15px;border-radius:8px;border:1px solid #cfdaea;background:#fff;color:#1f2d3d;cursor:pointer;font-size:13px;font-family:inherit}
      .inv-btn:hover{background:#f5f8fd}
      .inv-btn.primary{background:#2563eb;border-color:#2563eb;color:#fff}
      .inv-btn.primary:hover{background:#1d4ed8}
      .inv-btn.danger{color:#b91c1c;border-color:#f0c4c4}
      .inv-btn:disabled{opacity:.55;cursor:not-allowed}
      .inv-msg{margin:8px 0;padding:9px 12px;border-radius:8px;font-size:12.5px;display:none}
      .inv-msg.show{display:block}
      .inv-msg.ok{background:#edf9f1;border:1px solid #b9e6c8;color:#17603a}
      .inv-msg.err{background:#fdf0f0;border:1px solid #f3c0c0;color:#8f1d1d}
      .inv-summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:10px 0}
      .inv-stat{border:1px solid #e2e9f4;border-radius:9px;padding:8px 10px;background:#fafcff}
      .inv-stat span{display:block;font-size:11.5px;color:#6b7a90}
      .inv-stat b{font-size:14px;color:#182a46}
      .inv-table{width:100%;border-collapse:collapse;font-size:12.2px;margin-top:6px}
      .inv-table th,.inv-table td{border-bottom:1px solid #e8eef6;padding:6px 6px;text-align:left;vertical-align:top}
      .inv-table th{color:#5a6a82;font-weight:600;background:#f7f9fd;position:sticky;top:0}
      .inv-empty{color:#8a97ab;font-size:12.3px;padding:10px 2px}
      .inv-actions{display:flex;gap:10px;justify-content:flex-end;margin-top:12px;flex-wrap:wrap}
      .inv-dir{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:600}
      .inv-dir.out{background:#eaf1ff;color:#1d4ed8}
      .inv-dir.in{background:#eafaf1;color:#15803d}
      .inv-role-chip{display:inline-block;margin-left:6px;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:600;background:#fdf2e3;color:#9a5b0c;vertical-align:middle}
      .inv-role-chip.ok{background:#eafaf1;color:#15803d}
      .approval-box.inv-readonly{border-style:dashed}
      .inv-hint{font-size:11.5px;color:#7b8aa1;margin-top:8px}
      .inv-hint-inline{font-size:11.5px;color:#7b8aa1;font-weight:400;margin-left:6px}
      .inv-tabs{display:flex;gap:8px;margin:10px 0 12px;border-bottom:1px solid #e3ebf5;padding-bottom:8px;flex-wrap:wrap}
      .inv-tab{border:1px solid #d5deec;background:#f7f9fd;color:#40506b;border-radius:8px;padding:8px 14px;font-size:12.8px;font-weight:600;cursor:pointer;font-family:inherit}
      .inv-tab:hover{background:#eef4ff}
      .inv-tab.active{background:#2563eb;border-color:#2563eb;color:#fff;box-shadow:0 4px 10px rgba(37,99,235,.2)}
      .inv-standalone-identity{padding:8px 11px;border-radius:8px;background:#f5f8fd;border:1px solid #e0e9f5;color:#33496c;font-size:12.2px;margin:8px 0}
      .inv-calc-total{background:#f0f7ff;border-color:#cfe0ff}
      .inv-calc-total b{color:#1d4ed8}
    `;
    document.head.appendChild(style);
  }

  function injectSupervisorLoginButtons() {
    const existing = $$('.demo-account');
    if (!existing.length || document.querySelector('.demo-account[data-user="acme_sup"]')) return;
    const host = existing[0].parentNode;
    [
      { user: 'acme_sup', pass: 'demo123', label: '主管 · 甲（可审批）' },
      { user: 'beta_sup', pass: 'demo123', label: '主管 · 乙（可审批）' },
    ].forEach((d) => {
      const b = existing[0].cloneNode(true);
      b.dataset.user = d.user;
      b.dataset.pass = d.pass;
      b.textContent = d.label;
      b.classList.remove('active');
      host.appendChild(b);
    });
  }

  function setupInvoiceUi() {
    injectInvoiceStyles();
    if (document.getElementById('invoiceModal')) {
      setInvoiceMode(state.invoiceMode || 'enterprise');
      refreshInvoiceEnterprises();
      return;
    }
    const appView = $('#appView') || document.body;
    const fab = document.createElement('button');
    fab.type = 'button';
    fab.id = 'invoiceFab';
    fab.className = 'inv-fab';
    fab.textContent = '＋ 上传发票 / 独立测算';
    fab.title = '上传 JSON / CSV 发票：可按企业进入算税申报，也可不选企业直接测算发票税额';
    appView.appendChild(fab);

    const modal = document.createElement('div');
    modal.id = 'invoiceModal';
    modal.className = 'inv-mask hidden';
    modal.innerHTML = `
      <div class="inv-dialog" role="dialog" aria-modal="true" aria-label="发票上传与税额测算">
        <div class="inv-head">
          <h4>发票上传与税额测算 <span class="inv-hint-inline">按企业入账，或不选企业独立测算</span></h4>
          <button type="button" class="inv-close" id="invoiceClose" aria-label="关闭">×</button>
        </div>
        <div class="inv-tabs" role="tablist" aria-label="发票使用方式">
          <button type="button" class="inv-tab active" data-inv-mode="enterprise" role="tab">按企业上传（进入算税 / 申报）</button>
          <button type="button" class="inv-tab" data-inv-mode="standalone" role="tab">独立测算（不选企业，只算发票税额）</button>
        </div>

        <div id="invEnterprisePane">
          <div class="inv-tip">支持结构化 <b>.json</b> / <b>.csv</b>（中英文字段名均可，文件内自动判断销项/进项）；不支持 PDF / OFD / 图片版式发票。
          上传后，下一次算税与申报将按上传发票计算：<b>销项、进项都上传</b>则完全采用上传发票；<b>只上传一个方向</b>则覆盖上游同方向发票，另一方向仍取上游（含四级降级）。</div>
          <div class="inv-row">
            <label class="inv-field">企业<select id="invoiceEnterprise"></select></label>
            <label class="inv-field">税款所属期<input id="invoicePeriod" type="text" placeholder="例如 2026Q3" maxlength="16"></label>
          </div>
          <div class="inv-row">
            <input class="inv-file" type="file" id="invoiceFile" accept=".json,.csv,application/json,text/csv">
            <button type="button" class="inv-btn primary" id="invoiceUploadBtn">上传并校验</button>
            <button type="button" class="inv-btn" id="invoiceRefreshBtn">刷新清单</button>
          </div>
          <div class="inv-msg" id="invoiceMsg"></div>
          <div class="inv-summary" id="invoiceSummary"></div>
          <div id="invoiceList" class="inv-empty">选择企业后查看已上传发票。</div>
          <div class="inv-actions">
            <button type="button" class="inv-btn danger" id="invoiceClearBtn">清除该企业该期间已上传发票</button>
          </div>
          <div class="inv-hint">提示：清除后算税会恢复使用上游发票系统数据。上传、查看、清除权限：会计与主管均可；审批权限仅主管拥有。</div>
        </div>

        <div id="invStandalonePane" class="hidden">
          <div class="inv-tip"><b>不绑定任何预设企业</b>，也不要求发票属于申税示例 / 沪盈 / 杭城小铺。上传任意结构化 <b>.json</b> / <b>.csv</b> 发票，直接按发票明细计算销项税额、可抵扣进项税额、应纳增值税及附加税费。
          结果仅用于测算，<b>不写入企业上传发票表或申报数据</b>；仅凭发票无法完整计算企业所得税，结果中会明确标注。</div>
          <div class="inv-row">
            <label class="inv-field">本企业税号（可选）<input id="standaloneTaxId" type="text" placeholder="用于判断购销方，例如 91310000XXXXXXXXXX" maxlength="32"></label>
            <label class="inv-field">本企业名称（可选）<input id="standaloneName" type="text" placeholder="用于判断购销方，例如 某某科技有限公司" maxlength="80"></label>
          </div>
          <div class="inv-row">
            <label class="inv-field">销项 / 进项判定<select id="standaloneDirection">
              <option value="auto">自动：按发票自带进销项或购销方识别</option>
              <option value="output">全部按销项（我方是销售方）</option>
              <option value="input">全部按进项（我方是购买方）</option>
            </select></label>
            <label class="inv-field">附加税费口径<select id="standaloneSmall">
              <option value="false">标准 12%（城建 7% + 教育 3% + 地方教育 2%）</option>
              <option value="true">小型微利减半 6%</option>
            </select></label>
            <label class="inv-field">期间标签（可选）<input id="standalonePeriod" type="text" placeholder="例如 2026Q3" maxlength="16"></label>
          </div>
          <div class="inv-row">
            <input class="inv-file" type="file" id="standaloneFile" accept=".json,.csv,application/json,text/csv">
            <button type="button" class="inv-btn primary" id="standaloneCalcBtn">开始独立测算</button>
          </div>
          <div class="inv-msg" id="standaloneMsg"></div>
          <div id="standaloneResult"></div>
          <div class="inv-hint">自动识别规则：仅当同一税号（或名称）在一批发票中同时作为购买方和销售方出现且唯一时，才自动认定为本企业；否则请填写本企业税号/名称、在发票中填写进销项，或选择“全部按销项/全部按进项”。演示环境，不构成税务意见。</div>
        </div>
      </div>`;
    document.body.appendChild(modal);

    fab.addEventListener('click', openInvoiceModal);
    $('#invoiceClose', modal).addEventListener('click', closeInvoiceModal);
    modal.addEventListener('click', (e) => { if (e.target === modal) closeInvoiceModal(); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeInvoiceModal(); });
    $$('.inv-tab', modal).forEach((tab) => {
      tab.addEventListener('click', () => setInvoiceMode(tab.dataset.invMode));
    });
    $('#invoiceEnterprise', modal).addEventListener('change', () => {
      syncInvoicePeriod(true);
      loadInvoiceList();
    });
    $('#invoicePeriod', modal).addEventListener('change', loadInvoiceList);
    $('#invoiceRefreshBtn', modal).addEventListener('click', loadInvoiceList);
    $('#invoiceUploadBtn', modal).addEventListener('click', uploadInvoice);
    $('#invoiceClearBtn', modal).addEventListener('click', clearInvoices);
    $('#standaloneCalcBtn', modal).addEventListener('click', calcStandaloneInvoices);
    refreshInvoiceEnterprises();
    setInvoiceMode(state.invoiceMode || 'enterprise');
  }

  function setInvoiceMode(mode) {
    state.invoiceMode = mode === 'standalone' ? 'standalone' : 'enterprise';
    $$('.inv-tab').forEach((tab) => {
      const active = tab.dataset.invMode === state.invoiceMode;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    const ep = $('#invEnterprisePane');
    const sp = $('#invStandalonePane');
    if (ep) ep.classList.toggle('hidden', state.invoiceMode !== 'enterprise');
    if (sp) sp.classList.toggle('hidden', state.invoiceMode !== 'standalone');
    if (state.invoiceMode === 'enterprise') {
      refreshInvoiceEnterprises();
    }
  }

  function refreshInvoiceEnterprises() {
    const sel = $('#invoiceEnterprise');
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = (state.enterprises || []).map((e) => `<option value="${esc(e.id)}">${esc(e.name)}（${esc(e.tax_period)}）</option>`).join('');
    if (prev && (state.enterprises || []).some((e) => e.id === prev)) sel.value = prev;
    syncInvoicePeriod(true);
    loadInvoiceList();
  }

  function syncInvoicePeriod(reset) {
    const sel = $('#invoiceEnterprise');
    const input = $('#invoicePeriod');
    if (!sel || !input) return;
    const ent = (state.enterprises || []).find((e) => e.id === sel.value);
    if (!ent) return;
    if (reset || !input.value.trim()) input.value = ent.tax_period || '';
  }

  function openInvoiceModal() {
    const modal = $('#invoiceModal');
    if (!modal) return;
    modal.classList.remove('hidden');
    setInvoiceMode(state.invoiceMode || 'enterprise');
  }

  function closeInvoiceModal() {
    const modal = $('#invoiceModal');
    if (modal) modal.classList.add('hidden');
  }

  function invoiceMsg(text, tone) {
    const el = $('#invoiceMsg');
    if (!el) return;
    el.className = `inv-msg show ${tone}`;
    el.textContent = text;
  }

  function renderInvoiceSummary(summary) {
    const host = $('#invoiceSummary');
    if (!host) return;
    const s = summary || {};
    const stats = [
      ['发票张数', `${s.invoice_count || 0} 张（销项 ${s.output_count || 0} / 进项 ${s.input_count || 0}）`],
      ['销项不含税 / 税额', `${fmtMoney(s.output_amount_total)} / ${fmtMoney(s.output_tax_total)}`],
      ['进项不含税 / 已抵扣税额', `${fmtMoney(s.input_amount_total)} / ${fmtMoney(s.input_tax_claimed)}`],
      ['其中业务招待进项（待转出）', fmtMoney(s.entertainment_input_tax)],
    ];
    host.innerHTML = stats.map(([k, v]) => `<div class="inv-stat"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
  }

  const INVOICE_CAT_LABEL = { goods: '货物', services: '服务', entertainment: '业务招待', property: '不动产', intangible: '无形资产', other: '其他' };

  function invoiceTableHtml(rows) {
    if (!rows || !rows.length) return '<div class="inv-empty">没有可展示的发票明细。</div>';
    return `<table class="inv-table">
      <thead><tr><th>方向</th><th>发票号码</th><th>开票日期</th><th>对方单位</th><th>项目</th><th>分类</th><th>不含税金额</th><th>税率</th><th>税额</th><th>可抵扣</th></tr></thead>
      <tbody>${rows.map((r) => `<tr>
        <td><span class="inv-dir ${r.direction === 'output' ? 'out' : 'in'}">${r.direction === 'output' ? '销项' : '进项'}</span></td>
        <td>${esc(r.invoice_no)}</td>
        <td>${esc(r.invoice_date || '—')}</td>
        <td>${esc(r.counterparty || '—')}</td>
        <td>${esc(r.item || '—')}</td>
        <td>${esc(INVOICE_CAT_LABEL[r.category] || r.category || '—')}</td>
        <td>${esc(fmtMoney(r.amount))}</td>
        <td>${esc(fmtPct(r.rate, 0))}</td>
        <td>${esc(fmtMoney(r.tax))}</td>
        <td>${r.direction === 'output' ? '—' : (r.deductible ? '是' : '否')}</td>
      </tr>`).join('')}</tbody></table>`;
  }

  function renderInvoiceRows(rows) {
    const host = $('#invoiceList');
    if (!host) return;
    if (!rows || !rows.length) {
      host.innerHTML = '<div class="inv-empty">该企业该期间还没有上传发票，当前算税使用上游发票系统数据。</div>';
      return;
    }
    host.innerHTML = invoiceTableHtml(rows);
  }

  function standaloneMsg(text, tone) {
    const el = $('#standaloneMsg');
    if (!el) return;
    el.className = `inv-msg show ${tone}`;
    el.textContent = text;
  }

  function standaloneIdentityLabel(id) {
    const m = id || {};
    if (m.mode === 'auto_detected') {
      return `主体识别：自动识别为「${m.name || '—'}」${m.taxpayer_id ? `（${m.taxpayer_id}）` : ''}`;
    }
    if (m.mode === 'provided') {
      return `主体识别：按填写的本企业信息「${m.name || '—'}」${m.taxpayer_id ? `（${m.taxpayer_id}）` : ''} 判定`;
    }
    if (m.mode === 'default_direction') {
      return `方向判定：全部按${m.default_direction === 'input' ? '进项' : '销项'}（未识别主体）`;
    }
    if (m.mode === 'invoice_direction') {
      return '方向判定：按每张发票自带的进销项字段（未识别主体）';
    }
    return '方向判定：按发票内容';
  }

  function renderStandaloneResult(data) {
    const host = $('#standaloneResult');
    if (!host) return;
    const s = data.summary || {};
    const cit = data.cit || {};
    const stats = [
      ['发票张数', `${s.invoice_count || 0} 张（销项 ${s.output_count || 0} / 进项 ${s.input_count || 0}）`],
      ['销项不含税 / 销项税额', `${fmtMoney(s.output_amount_total)} / ${fmtMoney(s.output_tax_total)}`],
      ['进项不含税 / 进项税额', `${fmtMoney(s.input_amount_total)} / ${fmtMoney(s.input_tax_total)}`],
      ['可抵扣进项（扣除转出后）', `${fmtMoney(s.input_tax_claimed)} − ${fmtMoney(s.input_transfer_out)} = ${fmtMoney(s.input_tax_deductible)}`],
      ['应纳增值税', fmtMoney(s.vat_payable) + (Number(s.carryforward_to_next) > 0 ? `（留抵 ${fmtMoney(s.carryforward_to_next)}）` : '')],
      [`附加税费（${s.small_low_profit_applied ? '小型微利减半 6%' : '标准 12%'}）`, fmtMoney(s.surtax_total)],
      ['增值税及附加合计', fmtMoney(s.total_tax_payable)],
    ];
    host.innerHTML = `
      <div class="inv-standalone-identity">${esc(standaloneIdentityLabel(data.identity))}${data.period ? ` · 期间 ${esc(data.period)}` : ''} · ${esc(data.filename || '')}</div>
      <div class="inv-summary">${stats.map(([k, v], i) => `<div class="inv-stat${i === stats.length - 1 ? ' inv-calc-total' : ''}"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('')}</div>
      <div class="inv-msg show ok">企业所得税：${esc(cit.reason || '仅凭发票无法完整计算，本结果不含企业所得税。')} 本次独立测算不写入企业申报数据。</div>
      <div style="margin-top:10px">${invoiceTableHtml(data.invoices || [])}</div>
      <div class="inv-hint">口径：不可抵扣进项不参与抵扣；业务招待类可抵扣进项按规则自动转出；未提供上期留抵（按 0）与营业收入（不计算税负率）。附加税费标准为 12%，小型微利减半为 6%。</div>`;
  }

  async function calcStandaloneInvoices() {
    const fileEl = $('#standaloneFile');
    const btn = $('#standaloneCalcBtn');
    const resultHost = $('#standaloneResult');
    const file = fileEl && fileEl.files && fileEl.files[0];
    if (!file) { standaloneMsg('请先选择 .json 或 .csv 发票文件', 'err'); return; }
    const fd = new FormData();
    fd.append('file', file);
    const taxId = ($('#standaloneTaxId') && $('#standaloneTaxId').value.trim()) || '';
    const name = ($('#standaloneName') && $('#standaloneName').value.trim()) || '';
    const dir = ($('#standaloneDirection') && $('#standaloneDirection').value) || 'auto';
    const period = ($('#standalonePeriod') && $('#standalonePeriod').value.trim()) || '';
    const small = ($('#standaloneSmall') && $('#standaloneSmall').value) || 'false';
    if (taxId) fd.append('self_tax_id', taxId);
    if (name) fd.append('self_name', name);
    if (dir && dir !== 'auto') fd.append('default_direction', dir);
    if (period) fd.append('period', period);
    fd.append('small_low_profit', small);
    btn.disabled = true; btn.textContent = '测算中…';
    try {
      const headers = {};
      if (state.token) headers.Authorization = `Bearer ${state.token}`;
      const resp = await fetch('/api/invoices/calculate', { method: 'POST', headers, body: fd });
      let data = null;
      try { data = await resp.json(); } catch (_) { /* ignore */ }
      if (resp.status === 401) { handleSessionExpired(); return; }
      if (!resp.ok) {
        standaloneMsg(detailOf(data), 'err');
        if (resultHost) resultHost.innerHTML = '';
        return;
      }
      const s = data.summary || {};
      standaloneMsg(`独立测算完成：${s.invoice_count || 0} 张发票，应纳增值税 ${fmtMoney(s.vat_payable)}，增值税及附加合计 ${fmtMoney(s.total_tax_payable)}（不含企业所得税）。`, 'ok');
      renderStandaloneResult(data);
      toast('发票税额独立测算完成（未绑定企业、未写入申报数据）', 'green');
      if (fileEl) fileEl.value = '';
    } catch (e) {
      standaloneMsg('测算失败：网络连接异常，请确认后端服务已启动', 'err');
    } finally {
      btn.disabled = false; btn.textContent = '开始独立测算';
    }
  }

  async function loadInvoiceList() {
    const sel = $('#invoiceEnterprise');
    const periodEl = $('#invoicePeriod');
    if (!sel || !sel.value) return;
    const period = (periodEl && periodEl.value.trim()) || '';
    const q = `enterprise_id=${encodeURIComponent(sel.value)}${period ? `&period=${encodeURIComponent(period)}` : ''}`;
    const res = await api(`/api/invoices?${q}`);
    if (!res.ok) {
      invoiceMsg(detailOf(res.data), 'err');
      renderInvoiceSummary(null);
      renderInvoiceRows([]);
      return;
    }
    renderInvoiceSummary(res.data.summary);
    renderInvoiceRows(res.data.invoices || []);
  }

  async function uploadInvoice() {
    const sel = $('#invoiceEnterprise');
    const periodEl = $('#invoicePeriod');
    const fileEl = $('#invoiceFile');
    const btn = $('#invoiceUploadBtn');
    if (!sel || !sel.value) { invoiceMsg('请先选择企业', 'err'); return; }
    const file = fileEl && fileEl.files && fileEl.files[0];
    if (!file) { invoiceMsg('请先选择 .json 或 .csv 发票文件', 'err'); return; }
    const period = (periodEl && periodEl.value.trim()) || '';
    const fd = new FormData();
    fd.append('file', file);
    fd.append('enterprise_id', sel.value);
    if (period) fd.append('period', period);
    btn.disabled = true; btn.textContent = '上传校验中…';
    try {
      const headers = {};
      if (state.token) headers.Authorization = `Bearer ${state.token}`;
      const resp = await fetch('/api/invoices/upload', { method: 'POST', headers, body: fd });
      let data = null;
      try { data = await resp.json(); } catch (_) { /* ignore */ }
      if (resp.status === 401) { handleSessionExpired(); return; }
      if (!resp.ok) { invoiceMsg(detailOf(data), 'err'); return; }
      const tu = data.this_upload || {};
      invoiceMsg(`上传成功：本次收到 ${tu.received} 张，新增 ${tu.inserted} 张${tu.duplicates ? `，重复跳过 ${tu.duplicates} 张` : ''}（销项 ${tu.output_count} / 进项 ${tu.input_count}）；接下来发起算税或申报即按这些发票计算。`, 'ok');
      toast('发票上传成功，后续算税与申报将按上传发票计算', 'green');
      if (fileEl) fileEl.value = '';
      renderInvoiceSummary(data.summary);
      await loadInvoiceList();
    } catch (e) {
      invoiceMsg('上传失败：网络连接异常，请确认后端服务已启动', 'err');
    } finally {
      btn.disabled = false; btn.textContent = '上传并校验';
    }
  }

  async function clearInvoices() {
    const sel = $('#invoiceEnterprise');
    const periodEl = $('#invoicePeriod');
    if (!sel || !sel.value) return;
    const period = (periodEl && periodEl.value.trim()) || '';
    if (!window.confirm('确定清除该企业该期间的所有上传发票吗？清除后算税将恢复使用上游发票系统数据。')) return;
    const q = `enterprise_id=${encodeURIComponent(sel.value)}${period ? `&period=${encodeURIComponent(period)}` : ''}`;
    const res = await api(`/api/invoices?${q}`, { method: 'DELETE' });
    if (!res.ok) { invoiceMsg(detailOf(res.data), 'err'); return; }
    invoiceMsg(`已清除 ${res.data.deleted_invoices || 0} 张上传发票，算税将恢复使用上游发票数据。`, 'ok');
    await loadInvoiceList();
  }

  // ------------------------------------------------------------------ event binding
  function bindEvents() {
    injectSupervisorLoginButtons();
    $('#loginForm').addEventListener('submit', (e) => {
      e.preventDefault();
      doLogin($('#loginUsername').value.trim(), $('#loginPassword').value);
    });
    $$('.demo-account').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('#loginUsername').value = btn.dataset.user;
        $('#loginPassword').value = btn.dataset.pass;
        doLogin(btn.dataset.user, btn.dataset.pass);
      });
    });
    $('#logoutBtn').addEventListener('click', logout);
    $('#sendBtn').addEventListener('click', sendMessage);
    $('#messageInput').addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); sendMessage(); }
    });
    $('#refreshThreadsBtn').addEventListener('click', loadThreads);
    $('#promptChips').addEventListener('click', (e) => {
      const chip = e.target.closest('.prompt-chip');
      if (!chip) return;
      const input = $('#messageInput');
      input.value = chip.dataset.prompt || '';
      input.focus();
    });
    $('#enterpriseList').addEventListener('click', (e) => {
      const card = e.target.closest('.enterprise-card');
      if (!card) return;
      $$('.enterprise-card').forEach((c) => c.classList.toggle('active', c === card));
      const input = $('#messageInput');
      input.value = `帮我算一下${card.dataset.name}这季度的增值税和企业所得税，没问题就直接生成申报表。`;
      input.focus();
    });
    $('#threadList').addEventListener('click', (e) => {
      const item = e.target.closest('.thread-item');
      if (!item) return;
      loadThread(item.dataset.threadId);
    });
    $('#pipelineGroups').addEventListener('click', (e) => {
      const chip = e.target.closest('.node-chip');
      if (chip) showNodeTip(chip);
    });
    document.addEventListener('click', (e) => {
      if (!e.target.closest('.node-chip')) $('#nodeTip').classList.add('hidden');
    });
    $('#resultContent').addEventListener('click', (e) => {
      if (e.target.closest('#approveBtn')) { approveThread('approve'); return; }
      if (e.target.closest('#rejectBtn')) { approveThread('reject'); return; }
      const btn = e.target.closest('[data-send-prompt]');
      if (btn) {
        $('#messageInput').value = btn.dataset.sendPrompt || '';
        sendMessage();
      }
    });
    window.addEventListener('beforeunload', closeSSE);
  }

  async function init() {
    bindEvents();
    resetLiveMetrics();
    if (state.token) {
      const ok = await enterApp();
      if (ok) return;
      state.token = '';
      localStorage.removeItem('taxagent_token');
    }
    showLoginView();
  }

  document.addEventListener('DOMContentLoaded', init);
})();
