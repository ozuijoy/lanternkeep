// Lanternkeep front end. Every user-visible string goes through t() (see i18n.js).
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var state = {
    convs: [], conv: null, models: [], settings: null, status: null,
    es: null, genId: null, genStatus: null, lengths: {}, files: [],
    projects: [], skills: [], expanded: {}, pendingProject: null
  };
  try { state.expanded = JSON.parse(localStorage.getItem('lanternkeep.expanded') || '{}') || {}; } catch (e) { state.expanded = {}; }

  // ------------------------------------------------------------------ helpers
  function el(tag, attrs, children) {
    var e = document.createElement(tag);
    if (attrs) Object.keys(attrs).forEach(function (k) {
      if (k === 'text') e.textContent = attrs[k];
      else if (k === 'html') e.innerHTML = attrs[k];
      else if (k === 'class') e.className = attrs[k];
      else if (k.indexOf('on') === 0) e.addEventListener(k.slice(2), attrs[k]);
      else e.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) { if (c) e.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); });
    return e;
  }
  function errText(body) {
    var e = (body && body.error) || {};
    if (!e.code) return t('err.internal');
    var s = t('err.' + e.code, e.params);
    return s === 'err.' + e.code ? (e.message || e.code) : s;
  }
  async function api(method, url, body, isForm) {
    var opts = { method: method, credentials: 'same-origin', headers: {} };
    if (body !== undefined) {
      if (isForm) opts.body = body;
      else { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
    }
    var r;
    try { r = await fetch(url, opts); } catch (e) { throw new Error(t('err.network')); }
    if (r.status === 401) { location.href = '/login'; throw new Error(t('err.auth.required')); }
    var data = null;
    try { data = await r.json(); } catch (e) { data = null; }
    if (!r.ok) { var err = new Error(errText(data)); err.code = data && data.error && data.error.code; throw err; }
    return data;
  }
  var toastTimer = null;
  function toast(msg, kind) {
    var tEl = $('toast');
    tEl.textContent = msg;
    tEl.className = 'toast ' + (kind || '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { tEl.className = 'toast hidden'; }, 4000);
  }
  function fail(e) { toast(e.message || String(e), 'error'); }
  function fmtDate(s) {
    try { return new Date(s).toLocaleString(I18N.state.code); } catch (e) { return s; }
  }
  function fmtSize(n) {
    if (n < 1024) return t('files.size_b', { n: n });
    if (n < 1048576) return t('files.size_kb', { n: (n / 1024).toFixed(1) });
    return t('files.size_mb', { n: (n / 1048576).toFixed(1) });
  }
  function u16(s) { return s.length; } // JS strings are UTF-16: length matches the server's pos
  function show(node, on) { node.classList.toggle('hidden', !on); }

  // ------------------------------------------------------------------ init
  async function init() {
    await I18N.init();
    I18N.fillSwitcher($('lang-select'));
    document.addEventListener('i18n:changed', function () {
      I18N.fillSwitcher($('lang-select'));
      renderConvList(); renderConversation(); renderModelSelect();
      if ($('settings-dialog').open) openTab(currentTab);
    });
    bindUI();
    try {
      state.status = await api('GET', '/api/status');
      await Promise.all([loadModels(), loadSettings(), loadConvs()]);
    } catch (e) { fail(e); }
    renderModelSelect();
    var last = null;
    try { last = localStorage.getItem('lanternkeep.conv'); } catch (e) { last = null; }
    if (last && state.convs.some(function (c) { return c.id === last; })) openConversation(last);
    else renderConversation();
  }

  async function loadModels() { state.models = await api('GET', '/api/models'); }
  async function loadProjects() { state.projects = await api('GET', '/api/projects'); }
  async function loadSkills() { state.skills = await api('GET', '/api/skills'); }
  function projectById(id) { return state.projects.find(function (p) { return p.id === id; }) || null; }
  async function loadSettings() { state.settings = await api('GET', '/api/settings'); }
  async function loadConvs() {
    var q = $('conv-search').value.trim();
    var res = await Promise.all([api('GET', '/api/conversations' + (q ? '?q=' + encodeURIComponent(q) : '')), api('GET', '/api/projects')]);
    state.convs = res[0]; state.projects = res[1];
    renderConvList();
  }

  // ------------------------------------------------------------------ sidebar
  function convItem(c) {
    var li = el('li', { class: 'conv-item' + (state.conv && state.conv.id === c.id ? ' active' : '') });
    var title = el('button', { class: 'conv-title', text: c.title || t('chat.untitled'), title: c.title || '' });
    title.addEventListener('click', function () { openConversation(c.id); closeSidebar(); });
    if (c.active_status) li.appendChild(el('span', { class: 'dot ' + c.active_status, title: t('gen.status_' + c.active_status) }));
    li.appendChild(title);
    li.appendChild(el('button', { class: 'icon-btn small', title: t('common.rename'), 'aria-label': t('common.rename'), text: '\u270E', onclick: function () { renameConv(c); } }));
    li.appendChild(el('button', { class: 'icon-btn small', title: t('common.delete'), 'aria-label': t('common.delete'), text: '\u2715', onclick: function () { deleteConv(c); } }));
    return li;
  }
  function setExpanded(pid, on) {
    state.expanded[pid] = on;
    try { localStorage.setItem('lanternkeep.expanded', JSON.stringify(state.expanded)); } catch (e) { /* ignore */ }
  }
  function renderConvList() {
    var searching = !!$('conv-search').value.trim();
    var byProject = {};
    state.convs.forEach(function (c) { var k = c.project_id || ''; (byProject[k] = byProject[k] || []).push(c); });
    var pl = $('project-list');
    pl.textContent = '';
    show($('project-empty'), state.projects.length === 0 && !searching);
    var activePid = state.conv ? state.conv.project_id : state.pendingProject;
    state.projects.forEach(function (p) {
      var chats = byProject[p.id] || [];
      if (searching && chats.length === 0) return;
      var open = searching || !!state.expanded[p.id] || activePid === p.id;
      var li = el('li', { class: 'project-item' + (open ? ' open' : '') + (activePid === p.id ? ' current' : ''), 'data-project': p.id });
      var head = el('div', { class: 'project-head' });
      var toggle = el('button', { class: 'project-toggle', title: t(open ? 'projects.collapse' : 'projects.expand'), 'aria-expanded': open ? 'true' : 'false' }, [
        el('span', { class: 'caret', text: open ? '\u25BE' : '\u25B8' }),
        el('span', { class: 'project-name', text: p.name }),
        el('span', { class: 'count', text: String(p.conversation_count) })
      ]);
      toggle.addEventListener('click', function () { setExpanded(p.id, !open); renderConvList(); });
      head.appendChild(toggle);
      head.appendChild(el('button', { class: 'icon-btn small', title: t('projects.new_chat_in'), 'aria-label': t('projects.new_chat_in'), text: '+', onclick: function () { newChat(p.id); } }));
      head.appendChild(el('button', { class: 'icon-btn small', title: t('projects.settings'), 'aria-label': t('projects.settings'), text: '\u2699', onclick: function () { openProjectDialog(p); } }));
      li.appendChild(head);
      if (open) {
        var sub = el('ul', { class: 'conv-list nested' });
        chats.forEach(function (c) { sub.appendChild(convItem(c)); });
        if (!chats.length) sub.appendChild(el('li', { class: 'muted small side-note', text: t('projects.no_chats') }));
        li.appendChild(sub);
      }
      pl.appendChild(li);
    });
    var ul = $('conv-list');
    ul.textContent = '';
    var loose = byProject[''] || [];
    show($('conv-empty'), loose.length === 0);
    loose.forEach(function (c) { ul.appendChild(convItem(c)); });
  }
  async function renameConv(c) {
    var name = prompt(t('chat.rename_prompt'), c.title || '');
    if (name === null) return;
    try { await api('PATCH', '/api/conversations/' + c.id, { title: name.trim() }); await loadConvs(); if (state.conv && state.conv.id === c.id) { state.conv.title = name.trim(); renderHeader(); } }
    catch (e) { fail(e); }
  }
  async function deleteConv(c) {
    if (!confirm(t('chat.delete_confirm', { title: c.title || t('chat.untitled') }))) return;
    try {
      await api('DELETE', '/api/conversations/' + c.id);
      if (state.conv && state.conv.id === c.id) { detach(); state.conv = null; renderConversation(); }
      await loadConvs();
    } catch (e) { fail(e); }
  }
  function closeSidebar() { $('sidebar').classList.remove('open'); }
  function newChat(projectId) {
    detach(); state.conv = null; state.pendingProject = projectId || null; setBusy(null, null);
    if (projectId) setExpanded(projectId, true);
    try { localStorage.removeItem('lanternkeep.conv'); } catch (e) { /* ignore */ }
    renderConvList(); renderConversation(); renderModelSelect(); closeSidebar(); $('input').focus();
  }

  // ------------------------------------------------------------------ model select
  function modelOptions(select, selected, emptyKey, tag) {
    select.textContent = '';
    select.appendChild(el('option', { value: '', text: t(emptyKey) }));
    var groups = {};
    var tagged = state.models.filter(function (m) { return !tag || (m.tags || []).indexOf(tag) >= 0 || m.ref === selected; });
    tagged.forEach(function (m) {
      if (!groups[m.provider_id]) { groups[m.provider_id] = el('optgroup', { label: m.provider }); select.appendChild(groups[m.provider_id]); }
      var o = el('option', { value: m.ref, text: m.model + ' \u00b7 ' + m.provider });
      if (m.ref === selected) o.selected = true;
      groups[m.provider_id].appendChild(o);
    });
    if (selected && !state.models.some(function (m) { return m.ref === selected; })) {
      select.appendChild(el('option', { value: selected, text: t('chat.model_missing', { model: selected }), selected: 'selected' }));
    }
  }
  function renderModelSelect() {
    modelOptions($('model-select'), state.conv ? state.conv.model : '', 'chat.model_default', 'chat');
  }

  // ------------------------------------------------------------------ conversation
  async function openConversation(id) {
    detach();
    try {
      state.conv = await api('GET', '/api/conversations/' + id);
      try { localStorage.setItem('lanternkeep.conv', id); } catch (e) { /* ignore */ }
    } catch (e) { fail(e); state.conv = null; }
    renderConvList(); renderConversation(); renderModelSelect();
    var g = state.conv && state.conv.generation;
    if (g && g.status === 'running') attach(g.id);
    setBusy(g ? g.status : null, g ? g.id : null);
  }
  async function reloadConversation() {
    if (!state.conv) return;
    try { state.conv = await api('GET', '/api/conversations/' + state.conv.id); } catch (e) { fail(e); return; }
    renderConversation();
    var g = state.conv.generation;
    setBusy(g ? g.status : null, g ? g.id : null);
  }
  function renderHeader() {
    $('chat-title').textContent = state.conv ? (state.conv.title || t('chat.untitled')) : t('chat.new');
    var p = projectById(state.conv ? state.conv.project_id : state.pendingProject);
    var badge = $('chat-project');
    show(badge, !!p);
    if (p) { badge.textContent = t('projects.in_project', { name: p.name }); badge.title = t('projects.settings'); badge.onclick = function () { openProjectDialog(p); }; }
  }
  function renderAttached() {
    var bar = $('attached-bar');
    bar.textContent = '';
    var files = (state.conv && state.conv.files) || [];
    show(bar, files.length > 0);
    files.forEach(function (f) {
      bar.appendChild(el('span', { class: 'chip' }, [
        el('span', { text: f.filename }),
        el('button', { class: 'chip-x', title: t('chat.detach'), 'aria-label': t('chat.detach'), text: '\u2715', onclick: function () { detachFile(f.id); } })
      ]));
    });
  }
  function renderConversation() {
    renderHeader();
    renderAttached();
    var box = $('messages');
    box.textContent = '';
    if (!state.conv || state.conv.messages.length === 0) {
      var w = el('div', { class: 'welcome' }, [el('h1', { text: t('chat.welcome_title') }), el('p', { class: 'muted', text: t('chat.welcome_body') })]);
      if (state.models.length === 0) w.appendChild(el('p', { class: 'banner warn', text: t('chat.no_models') }));
      box.appendChild(w);
      return;
    }
    var approvalsByCall = {};
    (state.conv.approvals || []).forEach(function (a) { approvalsByCall[a.tool_call_id] = a; });
    state.conv.messages.forEach(function (m) { box.appendChild(renderMessage(m, approvalsByCall)); });
    scrollBottom(true);
  }
  function scrollBottom(force) {
    var box = $('messages');
    if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 160) box.scrollTop = box.scrollHeight;
  }
  function renderMessage(m, approvalsByCall) {
    var wrap = el('div', { class: 'msg ' + m.role, 'data-id': m.id });
    if (m.role === 'user') {
      wrap.appendChild(el('div', { class: 'bubble user-text', text: m.content }));
      return wrap;
    }
    if (m.role === 'tool') {
      var d = el('details', { class: 'tool-result' });
      var skillName = null;
      if (m.name === 'load_skill') { try { skillName = JSON.parse(m.content).name || null; } catch (e) { skillName = null; } }
      d.appendChild(el('summary', { text: skillName ? t('tool.skill_result', { name: skillName }) : t('tool.result', { name: m.name || '' }) }));
      d.appendChild(el('pre', { text: (m.content || '').slice(0, 20000) }));
      wrap.appendChild(d);
      return wrap;
    }
    var body = el('div', { class: 'bubble md' });
    body.innerHTML = renderMarkdown(m.content || '');
    if (m.status === 'streaming' && !m.content) body.appendChild(el('span', { class: 'typing', text: t('chat.thinking') }));
    wrap.appendChild(body);
    (m.tool_calls || []).forEach(function (tc) {
      var isSkill = tc.function.name === 'load_skill';
      var d2 = el('details', { class: 'tool-call' + (isSkill ? ' skill-call' : '') });
      var label = t('tool.call', { name: tc.function.name });
      if (isSkill) { try { label = t('tool.skill_loaded', { name: JSON.parse(tc.function.arguments || '{}').name || '' }); } catch (e) { /* keep generic */ } }
      d2.appendChild(el('summary', { text: label }));
      d2.appendChild(el('pre', { text: prettyArgs(tc.function.arguments) }));
      wrap.appendChild(d2);
      var ap = approvalsByCall && approvalsByCall[tc.id];
      if (ap) wrap.appendChild(renderApproval(ap));
    });
    var meta = m.meta || {};
    if (m.status === 'error') wrap.appendChild(el('div', { class: 'msg-note error', text: meta.error ? t('err.' + meta.error, meta.params || {}) : t('err.internal') }));
    else if (m.status === 'stopped') wrap.appendChild(el('div', { class: 'msg-note', text: t('chat.stopped') }));
    else if (m.status === 'interrupted') wrap.appendChild(el('div', { class: 'msg-note', text: t('chat.interrupted') }));
    if (meta.model && m.status !== 'streaming') wrap.appendChild(el('div', { class: 'msg-meta', text: meta.model }));
    return wrap;
  }
  function prettyArgs(a) {
    if (typeof a !== 'string') return JSON.stringify(a, null, 2);
    try { return JSON.stringify(JSON.parse(a), null, 2); } catch (e) { return a; }
  }
  function renderApproval(ap) {
    var card = el('div', { class: 'approval ' + ap.status, 'data-approval': ap.id });
    var args = ap.arguments || {};
    if (ap.kind === 'mcp') {
      card.appendChild(el('div', { class: 'approval-title', text: t('approval.mcp_title', { name: ap.tool_name }) }));
      card.appendChild(el('pre', { text: JSON.stringify(args, null, 2) }));
    } else if (ap.kind === 'memory_save') {
      card.appendChild(el('div', { class: 'approval-title', text: t('approval.memory_save_title') }));
      if (ap.status === 'pending') card.appendChild(el('textarea', { class: 'approval-edit', rows: '2', maxlength: '2000', text: args.content || '' }));
      else card.appendChild(el('p', { text: args.content || '' }));
    } else if (ap.kind === 'memory_delete') {
      card.appendChild(el('div', { class: 'approval-title', text: t('approval.memory_delete_title', { id: args.id }) }));
    }
    if (ap.status === 'pending') {
      var row = el('div', { class: 'actions left' });
      row.appendChild(el('button', { class: 'primary', text: t(ap.kind === 'mcp' ? 'approval.approve' : 'approval.confirm'), onclick: function () { decide(ap, true, card); } }));
      row.appendChild(el('button', { class: 'ghost', text: t(ap.kind === 'mcp' ? 'approval.deny' : 'approval.dismiss'), onclick: function () { decide(ap, false, card); } }));
      card.appendChild(row);
    } else {
      card.appendChild(el('div', { class: 'approval-status', text: t('approval.status_' + ap.status) }));
    }
    return card;
  }
  async function decide(ap, approve, card) {
    var body = { approve: approve };
    var ta = card.querySelector('.approval-edit');
    if (ta && approve) body.content = ta.value;
    card.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
    try {
      var r = await api('POST', '/api/approvals/' + ap.id, body);
      ap.status = r.status;
      if (approve && ap.kind !== 'mcp') toast(t(ap.kind === 'memory_save' ? 'memory.saved' : 'memory.deleted'), 'ok');
      if (r.resumed && r.generation_id) { attach(r.generation_id); setBusy('running', r.generation_id); }
      card.replaceWith(renderApproval(ap));
      if (!r.resumed) await reloadConversation();
    } catch (e) { fail(e); card.querySelectorAll('button').forEach(function (b) { b.disabled = false; }); }
  }

  // ------------------------------------------------------------------ sending / streaming
  function setBusy(status, gid) {
    state.genStatus = status; state.genId = gid;
    var running = status === 'running';
    show($('send-btn'), !running && status !== 'waiting_approval');
    show($('stop-btn'), running || status === 'waiting_approval');
    var banner = $('banner');
    if (status === 'waiting_approval') { banner.textContent = t('gen.waiting_banner'); banner.className = 'banner warn'; }
    else banner.className = 'banner hidden';
  }
  async function send(ev) {
    ev.preventDefault();
    var input = $('input');
    var text = input.value.trim();
    if (!text) return;
    try {
      if (!state.conv) {
        var c = await api('POST', '/api/conversations', { model: $('model-select').value || '', project_id: state.pendingProject || null });
        state.conv = Object.assign(c, { messages: [], approvals: [], files: [] });
        state.pendingProject = null;
        try { localStorage.setItem('lanternkeep.conv', c.id); } catch (e) { /* ignore */ }
      }
      var r = await api('POST', '/api/conversations/' + state.conv.id + '/messages', { content: text });
      input.value = ''; autosize();
      setBusy('running', r.generation_id);
      attach(r.generation_id);
      loadConvs().catch(fail);
    } catch (e) { fail(e); }
  }
  function detach() { if (state.es) { state.es.close(); state.es = null; } }
  function attach(gid) {
    detach();
    var es = new EventSource('/api/generations/' + gid + '/events');
    state.es = es;
    var on = function (type, fn) { es.addEventListener(type, function (e) { if (state.es !== es) return; fn(JSON.parse(e.data)); }); };
    on('snapshot', function (d) {
      if (!state.conv || d.conversation.id !== state.conv.id) return;
      state.conv = d.conversation;
      renderConversation();
    });
    on('message', function (d) { upsertMessage(d.message); });
    on('message_end', function (d) { upsertMessage(d.message); });
    on('delta', function (d) {
      var m = findMessage(d.message_id);
      if (!m) return;
      var cur = m.content || '';
      if (d.pos === u16(cur)) m.content = cur + d.text;
      else if (d.pos < u16(cur) && d.pos + u16(d.text) > u16(cur)) m.content = cur + d.text.slice(u16(cur) - d.pos);
      else return;
      rerenderMessage(m);
    });
    on('approval', function (d) { state.conv.approvals.push(d.approval); var m = findMessage(d.approval.message_id); if (m) rerenderMessage(m); });
    on('tool_running', function (d) { toast(t('tool.running', { name: d.name }), 'info'); });
    on('status', function (d) { setBusy(d.status, gid); });
    on('done', function (d) {
      es.close(); if (state.es === es) state.es = null;
      setBusy(d.status, gid);
      if (d.status === 'error' && d.error) toast(t('err.' + d.error, d.params || {}), 'error');
      reloadConversation(); loadConvs();
    });
    es.onerror = function () {
      if (es.readyState === EventSource.CLOSED && state.es === es) { state.es = null; reloadConversation(); }
    };
  }
  function findMessage(id) { return state.conv && state.conv.messages.find(function (m) { return m.id === id; }); }
  function upsertMessage(msg) {
    if (!state.conv || msg.conversation_id !== state.conv.id) return;
    var i = state.conv.messages.findIndex(function (m) { return m.id === msg.id; });
    if (i >= 0) { state.conv.messages[i] = msg; rerenderMessage(msg); }
    else {
      state.conv.messages.push(msg);
      var box = $('messages');
      if (box.querySelector('.welcome')) { renderConversation(); return; }
      box.appendChild(renderMessage(msg, approvalMap()));
      scrollBottom(false);
    }
  }
  function approvalMap() { var m = {}; (state.conv.approvals || []).forEach(function (a) { m[a.tool_call_id] = a; }); return m; }
  function rerenderMessage(m) {
    var node = $('messages').querySelector('.msg[data-id="' + m.id + '"]');
    var fresh = renderMessage(m, approvalMap());
    if (node) node.replaceWith(fresh); else $('messages').appendChild(fresh);
    scrollBottom(false);
  }
  async function stop() {
    if (!state.genId) return;
    try { await api('POST', '/api/generations/' + state.genId + '/stop'); } catch (e) { fail(e); }
    setTimeout(reloadConversation, 300);
  }
  function autosize() { var i = $('input'); i.style.height = 'auto'; i.style.height = Math.min(i.scrollHeight, 240) + 'px'; }

  // ------------------------------------------------------------------ conversation settings / files
  function openConvSettings() {
    if (!state.conv) { toast(t('chat.send_first'), 'info'); return; }
    $('conv-title').value = state.conv.title || '';
    $('conv-system').value = state.conv.system_prompt || '';
    projectOptions($('conv-project'), state.conv.project_id || '', 'projects.no_project');
    $('conv-dialog').showModal();
  }
  async function saveConvSettings() {
    try {
      var moved = ($('conv-project').value || null) !== (state.conv.project_id || null);
      var c = await api('PATCH', '/api/conversations/' + state.conv.id, { title: $('conv-title').value.trim(), system_prompt: $('conv-system').value, project_id: $('conv-project').value || null });
      state.conv.title = c.title; state.conv.system_prompt = c.system_prompt; state.conv.project_id = c.project_id;
      if (c.project_id) setExpanded(c.project_id, true);
      await loadProjects(); renderHeader(); loadConvs(); toast(t(moved ? 'chat.moved' : 'common.saved'), 'ok');
    } catch (e) { fail(e); }
  }
  function projectOptions(select, selected, emptyKey) {
    select.textContent = '';
    select.appendChild(el('option', { value: '', text: t(emptyKey) }));
    state.projects.forEach(function (p) {
      var o = el('option', { value: p.id, text: p.name });
      if (p.id === selected) o.selected = true;
      select.appendChild(o);
    });
  }
  async function changeModel() {
    if (!state.conv) return;
    try { await api('PATCH', '/api/conversations/' + state.conv.id, { model: $('model-select').value }); state.conv.model = $('model-select').value; }
    catch (e) { fail(e); }
  }
  async function openAttach() {
    if (!state.conv) { toast(t('chat.send_first'), 'info'); return; }
    if (!state.status || !state.status.storage) { toast(t('err.storage.not_configured'), 'error'); return; }
    try { state.files = await api('GET', '/api/files'); } catch (e) { fail(e); return; }
    var ul = $('attach-list'); ul.textContent = '';
    var attached = (state.conv.files || []).map(function (f) { return f.id; });
    var usable = state.files.filter(function (f) { return f.status === 'ready'; });
    show($('attach-empty'), usable.length === 0);
    usable.forEach(function (f) {
      var cb = el('input', { type: 'checkbox' });
      cb.checked = attached.indexOf(f.id) >= 0;
      cb.addEventListener('change', async function () {
        try {
          state.conv.files = cb.checked
            ? await api('POST', '/api/conversations/' + state.conv.id + '/files', { file_id: f.id })
            : await api('DELETE', '/api/conversations/' + state.conv.id + '/files/' + f.id);
          renderAttached();
        } catch (e) { fail(e); cb.checked = !cb.checked; }
      });
      ul.appendChild(el('li', {}, [el('label', { class: 'check' }, [cb, el('span', { text: f.filename })])]));
    });
    $('attach-dialog').showModal();
  }
  async function detachFile(fid) {
    try { state.conv.files = await api('DELETE', '/api/conversations/' + state.conv.id + '/files/' + fid); renderAttached(); }
    catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ settings dialog
  var currentTab = 'general';
  function openSettings(tab) { $('settings-dialog').showModal(); openTab(tab || currentTab); }
  async function openTab(tab) {
    if (currentTab !== tab) { var tb = document.querySelector('.tab-body'); if (tb) tb.scrollTop = 0; }
    currentTab = tab;
    document.querySelectorAll('#settings-tabs button').forEach(function (b) { b.classList.toggle('active', b.getAttribute('data-tab') === tab); });
    document.querySelectorAll('[data-panel]').forEach(function (p) { show(p, p.getAttribute('data-panel') === tab); });
    try {
      if (tab === 'general') { await Promise.all([loadModels(), loadSettings()]); fillGeneral(); }
      else if (tab === 'providers') await renderProviders();
      else if (tab === 'search') { await loadSettings(); fillSearch(); }
      else if (tab === 'skills') await renderSkills();
      else if (tab === 'mcp') await renderMcp();
      else if (tab === 'memory') await renderMemory();
      else if (tab === 'files') await renderFiles();
    } catch (e) { fail(e); }
  }
  function fillGeneral() {
    var s = state.settings;
    modelOptions($('s-chat-model'), s.default_chat_model, 'settings.none_selected', 'chat');
    modelOptions($('s-embed-model'), s.default_embedding_model, 'settings.embedding_off', 'embedding');
    modelOptions($('s-rerank-model'), s.default_rerank_model, 'settings.rerank_off', 'rerank');
    $('s-rrcand').value = s.rerank_candidates;
    $('s-system').value = s.global_system_prompt || '';
    $('s-temp').value = s.temperature; $('s-maxtok').value = s.max_tokens;
    $('s-rounds').value = s.max_tool_rounds; $('s-memcap').value = s.memory_inject_chars;
  }
  async function saveGeneral() {
    try {
      state.settings = await api('PATCH', '/api/settings', {
        default_chat_model: $('s-chat-model').value, default_embedding_model: $('s-embed-model').value,
        default_rerank_model: $('s-rerank-model').value, rerank_candidates: parseInt($('s-rrcand').value || '20', 10),
        global_system_prompt: $('s-system').value, temperature: parseFloat($('s-temp').value),
        max_tokens: parseInt($('s-maxtok').value || '0', 10), max_tool_rounds: parseInt($('s-rounds').value, 10),
        memory_inject_chars: parseInt($('s-memcap').value || '0', 10)
      });
      toast(t('common.saved'), 'ok');
    } catch (e) { fail(e); }
  }
  var KEYED = ['jina', 'tavily', 'serper', 'langsearch'];
  function fillSearch() {
    var s = state.settings;
    $('s-search-provider').value = s.web_search_provider || '';
    KEYED.forEach(function (k) {
      var sec = s[k + '_api_key'];
      $('s-' + k + '-key').value = '';
      $('s-' + k + '-mask').textContent = sec.set ? t('common.key_saved', { masked: sec.masked }) : t('common.key_not_set');
    });
    $('s-searxng-url').value = s.searxng_url || '';
    $('s-fetch-jina').checked = !!s.web_fetch_via_jina;
    updateSearchFields();
  }
  function updateSearchFields() {
    var prov = $('s-search-provider').value;
    var viaJina = $('s-fetch-jina').checked;
    document.querySelectorAll('.search-field').forEach(function (f) {
      var k = f.getAttribute('data-for');
      show(f, k === prov || (k === 'jina' && viaJina));
    });
    $('s-search-note').textContent = t('search.note_' + prov);
  }
  async function saveSearch() {
    var body = { web_search_provider: $('s-search-provider').value, web_fetch_via_jina: $('s-fetch-jina').checked, searxng_url: $('s-searxng-url').value.trim() };
    KEYED.forEach(function (k) { if ($('s-' + k + '-key').value) body[k + '_api_key'] = $('s-' + k + '-key').value; });
    try { state.settings = await api('PATCH', '/api/settings', body); fillSearch(); toast(t('common.saved'), 'ok'); }
    catch (e) { fail(e); }
  }
  async function testSearch(ev) {
    ev.preventDefault();
    var q = $('search-test-q').value.trim();
    var out = $('search-test-out');
    if (!q) return;
    out.textContent = t('search.test_running');
    try {
      var r = await api('POST', '/api/search/test', { query: q });
      out.textContent = '';
      if (r.error) { out.appendChild(el('p', { class: 'error', text: t('search.test_failed', { error: r.error }) })); return; }
      out.appendChild(el('p', { class: 'muted', text: t('search.test_ok', { n: r.results.length }) }));
      var ol = el('ol', { class: 'search-results' });
      r.results.forEach(function (it) {
        ol.appendChild(el('li', {}, [
          el('a', { href: it.url, target: '_blank', rel: 'noopener noreferrer', text: it.title || it.url }),
          el('div', { class: 'muted mono', text: it.url }),
          el('div', { text: it.content })
        ]));
      });
      out.appendChild(ol);
    } catch (e) { out.textContent = ''; out.appendChild(el('p', { class: 'error', text: t('search.test_failed', { error: e.message }) })); }
  }

  // providers
  async function renderProviders() {
    var list = await api('GET', '/api/providers');
    var box = $('provider-list'); box.textContent = '';
    if (!list.length) box.appendChild(el('p', { class: 'muted small', text: t('providers.empty') }));
    list.forEach(function (p) {
      var card = el('div', { class: 'card' });
      var head = el('div', { class: 'card-head' }, [
        el('strong', { text: p.name }),
        p.readonly ? el('span', { class: 'badge', text: t('providers.from_env') }) : null
      ]);
      card.appendChild(head);
      card.appendChild(el('div', { class: 'muted small mono', text: p.base_url }));
      card.appendChild(el('div', { class: 'muted small', text: p.api_key.set ? t('common.key_saved', { masked: p.api_key.masked }) : t('common.key_not_set') }));
      if (p.models.length) card.appendChild(renderModelTags(p));
      else card.appendChild(el('div', { class: 'small', text: t('providers.model_count', { n: 0 }) }));
      var row = el('div', { class: 'actions left' });
      row.appendChild(el('button', { class: 'ghost', text: t('providers.fetch_models'), onclick: async function () {
        try { var r = await api('POST', '/api/providers/' + p.id + '/models/fetch'); toast(t('providers.fetched', { n: r.models.length }), 'ok'); await loadModels(); renderModelSelect(); renderProviders(); }
        catch (e) { fail(e); }
      } }));
      if (!p.readonly) {
        row.appendChild(el('button', { class: 'ghost', text: t('common.edit'), onclick: function () { editProvider(p); } }));
        row.appendChild(el('button', { class: 'danger', text: t('common.delete'), onclick: async function () {
          if (!confirm(t('providers.delete_confirm', { name: p.name }))) return;
          try { await api('DELETE', '/api/providers/' + p.id); await loadModels(); renderModelSelect(); renderProviders(); } catch (e) { fail(e); }
        } }));
      }
      card.appendChild(row);
      box.appendChild(card);
    });
  }
  var TAGS = ['chat', 'embedding', 'rerank'];
  var TAG_LIMIT = 40;
  function renderModelTags(p) {
    var det = el('details', { class: 'model-tags' });
    if (p.models.length <= 12) det.open = true;
    det.appendChild(el('summary', { text: t('providers.model_tagged', { n: p.models.length }) }));
    var filter = el('input', { type: 'search', class: 'tag-filter', placeholder: t('providers.tags_filter'), 'aria-label': t('providers.tags_filter') });
    if (p.models.length > 12) det.appendChild(filter);
    var rows = el('div', { class: 'tag-rows' });
    det.appendChild(rows);
    var draw = function () {
      rows.textContent = '';
      var q = filter.value.trim().toLowerCase();
      var list = p.model_tags.filter(function (mt) { return !q || mt.model.toLowerCase().indexOf(q) >= 0; });
      list.slice(0, TAG_LIMIT).forEach(function (mt) { rows.appendChild(tagRow(p, mt)); });
      if (list.length > TAG_LIMIT) rows.appendChild(el('div', { class: 'muted small', text: t('providers.tags_more', { n: list.length - TAG_LIMIT }) }));
    };
    filter.addEventListener('input', draw);
    draw();
    return det;
  }
  function tagRow(p, mt) {
    var row = el('div', { class: 'tag-row' + (mt.inferred ? ' inferred' : '') });
    row.appendChild(el('code', { class: 'model-id', text: mt.model, title: mt.model }));
    var chips = el('span', { class: 'tag-chips' });
    TAGS.forEach(function (tg) {
      var on = mt.tags.indexOf(tg) >= 0;
      var b = el('button', { type: 'button', class: 'tag-chip tag-' + tg + (on ? ' on' : ''), 'aria-pressed': on ? 'true' : 'false', text: t('providers.tag_' + tg) });
      b.addEventListener('click', async function () {
        var next = TAGS.filter(function (x) { return x === tg ? !on : mt.tags.indexOf(x) >= 0; });
        try {
          var r = await api('PUT', '/api/providers/' + p.id + '/tags', { model: mt.model, tags: next });
          mt.tags = r.tags; mt.inferred = false;
          row.replaceWith(tagRow(p, mt));
          await loadModels(); renderModelSelect();
        } catch (e) { fail(e); }
      });
      chips.appendChild(b);
    });
    row.appendChild(chips);
    if (mt.inferred) row.appendChild(el('span', { class: 'muted small', text: t('providers.tag_guessed') }));
    else row.appendChild(el('button', { type: 'button', class: 'icon-btn small', title: t('providers.tag_reset'), 'aria-label': t('providers.tag_reset'), text: '\u21BA', onclick: async function () {
      try { var r = await api('PUT', '/api/providers/' + p.id + '/tags', { model: mt.model, tags: null }); mt.tags = r.tags; mt.inferred = true; row.replaceWith(tagRow(p, mt)); await loadModels(); renderModelSelect(); }
      catch (e) { fail(e); }
    } }));
    return row;
  }
  function editProvider(p) {
    $('p-id').value = p.id; $('p-name').value = p.name; $('p-url').value = p.base_url; $('p-key').value = '';
    $('p-models').value = p.models.join(', ');
    show($('p-cancel'), true);
    $('p-name').focus();
  }
  function resetProviderForm() { $('provider-form').reset(); $('p-id').value = ''; show($('p-cancel'), false); }
  async function submitProvider(ev) {
    ev.preventDefault();
    var id = $('p-id').value;
    var body = { name: $('p-name').value.trim(), base_url: $('p-url').value.trim(), models: $('p-models').value };
    try {
      if (id) { if ($('p-key').value) body.api_key = $('p-key').value; await api('PATCH', '/api/providers/' + id, body); }
      else { body.api_key = $('p-key').value; await api('POST', '/api/providers', body); }
      resetProviderForm(); toast(t('common.saved'), 'ok');
      await loadModels(); renderModelSelect(); renderProviders();
    } catch (e) { fail(e); }
  }

  // MCP
  async function renderMcp() {
    var list = await api('GET', '/api/mcp');
    var box = $('mcp-list'); box.textContent = '';
    if (!list.length) box.appendChild(el('p', { class: 'muted small', text: t('mcp.empty') }));
    list.forEach(function (s) {
      var card = el('div', { class: 'card' });
      var toggle = el('input', { type: 'checkbox' }); toggle.checked = s.enabled;
      toggle.addEventListener('change', async function () {
        try { await api('PATCH', '/api/mcp/' + s.id, { enabled: toggle.checked }); } catch (e) { fail(e); toggle.checked = !toggle.checked; }
      });
      card.appendChild(el('div', { class: 'card-head' }, [el('strong', { text: s.name }), el('label', { class: 'check small' }, [toggle, el('span', { text: t('mcp.enabled') })])]));
      card.appendChild(el('div', { class: 'muted small mono', text: s.url + ' (' + t('mcp.transport_' + s.transport) + ')' }));
      if (s.has_auth) card.appendChild(el('div', { class: 'muted small', text: t('mcp.auth_set') }));
      if (s.last_error) card.appendChild(el('div', { class: 'error small', text: t('mcp.last_error', { error: s.last_error }) }));
      var tools = el('details', {}, [el('summary', { text: t('mcp.tool_count', { n: s.tools.length }) })]);
      s.tools.forEach(function (tl) { tools.appendChild(el('div', { class: 'small' }, [el('code', { text: tl.name }), document.createTextNode(' ' + (tl.description || ''))])); });
      card.appendChild(tools);
      var row = el('div', { class: 'actions left' });
      row.appendChild(el('button', { class: 'ghost', text: t('mcp.refresh'), onclick: async function () {
        try { await api('POST', '/api/mcp/' + s.id + '/refresh'); toast(t('common.saved'), 'ok'); } catch (e) { fail(e); }
        renderMcp();
      } }));
      row.appendChild(el('button', { class: 'danger', text: t('common.delete'), onclick: async function () {
        if (!confirm(t('mcp.delete_confirm', { name: s.name }))) return;
        try { await api('DELETE', '/api/mcp/' + s.id); renderMcp(); } catch (e) { fail(e); }
      } }));
      card.appendChild(row);
      box.appendChild(card);
    });
  }
  async function submitMcp(ev) {
    ev.preventDefault();
    try {
      await api('POST', '/api/mcp', { name: $('m-name').value.trim(), url: $('m-url').value.trim(), transport: $('m-transport').value, bearer: $('m-bearer').value });
      $('mcp-form').reset(); renderMcp();
    } catch (e) { fail(e); }
  }

  // memory
  async function renderMemory() {
    var list = await api('GET', '/api/memories');
    var pending = (await api('GET', '/api/approvals')).filter(function (a) { return a.kind !== 'mcp'; });
    var pbox = $('memory-pending'); pbox.textContent = '';
    if (pending.length) pbox.appendChild(el('h4', { text: t('memory.pending') }));
    pending.forEach(function (a) { pbox.appendChild(renderApproval(a)); });
    var ul = $('memory-list'); ul.textContent = '';
    show($('memory-empty'), list.length === 0);
    list.forEach(function (m) {
      ul.appendChild(el('li', { class: 'item' }, [
        el('span', { class: 'grow', text: m.content }),
        el('span', { class: 'muted small', text: '#' + m.id }),
        el('button', { class: 'icon-btn small', title: t('common.edit'), 'aria-label': t('common.edit'), text: '\u270E', onclick: async function () {
          var v = prompt(t('memory.edit_prompt'), m.content);
          if (v === null) return;
          try { await api('PATCH', '/api/memories/' + m.id, { content: v }); renderMemory(); } catch (e) { fail(e); }
        } }),
        el('button', { class: 'icon-btn small', title: t('common.delete'), 'aria-label': t('common.delete'), text: '\u2715', onclick: async function () {
          if (!confirm(t('memory.delete_confirm'))) return;
          try { await api('DELETE', '/api/memories/' + m.id); renderMemory(); } catch (e) { fail(e); }
        } })
      ]));
    });
  }
  async function submitMemory(ev) {
    ev.preventDefault();
    var v = $('memory-input').value.trim();
    if (!v) return;
    try { await api('POST', '/api/memories', { content: v }); $('memory-input').value = ''; renderMemory(); } catch (e) { fail(e); }
  }

  // files
  var filePoll = null;
  async function renderFiles() {
    var enabled = state.status && state.status.storage;
    show($('files-disabled'), !enabled);
    $('upload-form').querySelectorAll('input,button').forEach(function (x) { x.disabled = !enabled; });
    $('files-hint').textContent = t('files.hint', { mb: state.status ? state.status.max_upload_mb : '' });
    var prevScope = $('upload-scope').value;
    await loadProjects();
    scopeOptions($('upload-scope'), prevScope);
    var list = enabled ? await api('GET', '/api/files') : [];
    var ul = $('file-list'); ul.textContent = '';
    show($('file-empty'), list.length === 0);
    var processing = false;
    list.forEach(function (f) {
      if (f.status === 'processing') processing = true;
      var info = t('files.status_' + f.status) + ' · ' + fmtSize(f.size) + ' · ' + t('files.chunks', { n: f.chunks, e: f.embedded }) + ' · ' + fmtDate(f.created_at);
      var mv = el('select', { class: 'scope-select small', 'aria-label': t('files.scope'), title: t('files.scope') });
      scopeOptions(mv, f.project_id || '', true);
      mv.addEventListener('change', async function () {
        try { await api('PATCH', '/api/files/' + f.id, { project_id: mv.value || null }); toast(t('files.moved'), 'ok'); await loadProjects(); renderConvList(); }
        catch (e) { fail(e); scopeOptions(mv, f.project_id || '', true); }
      });
      ul.appendChild(el('li', { class: 'item' }, [
        el('div', { class: 'grow' }, [el('div', { text: f.filename }), el('div', { class: 'muted small', text: info })]),
        mv,
        el('button', { class: 'ghost small', text: t('files.download'), onclick: async function () {
          try { var r = await api('GET', '/api/files/' + f.id + '/download'); window.open(r.url, '_blank', 'noopener'); } catch (e) { fail(e); }
        } }),
        el('button', { class: 'danger small', text: t('common.delete'), onclick: async function () {
          if (!confirm(t('files.delete_confirm', { name: f.filename }))) return;
          try { await api('DELETE', '/api/files/' + f.id); renderFiles(); } catch (e) { fail(e); }
        } })
      ]));
    });
    clearTimeout(filePoll);
    if (processing && $('settings-dialog').open && currentTab === 'files') filePoll = setTimeout(function () { renderFiles().catch(fail); }, 2000);
  }
  async function submitUpload(ev) {
    ev.preventDefault();
    var input = $('upload-input');
    if (!input.files.length) return;
    var f = input.files[0];
    if (state.status && f.size > state.status.max_upload_mb * 1048576) { toast(t('err.files.too_large', { max_mb: state.status.max_upload_mb }), 'error'); return; }
    var fd = new FormData(); fd.append('file', f);
    if ($('upload-scope').value) fd.append('project_id', $('upload-scope').value);
    $('upload-status').textContent = t('files.uploading', { name: f.name });
    try { await api('POST', '/api/files', fd, true); input.value = ''; input.dispatchEvent(new Event('lanternkeep:cleared')); $('upload-status').textContent = ''; renderFiles(); }
    catch (e) { $('upload-status').textContent = ''; fail(e); }
  }
  function scopeOptions(select, selected, short) {
    select.textContent = '';
    select.appendChild(el('option', { value: '', text: t(short ? 'files.scope_global_short' : 'files.scope_global') }));
    state.projects.forEach(function (p) {
      var o = el('option', { value: p.id, text: short ? p.name : t('files.scope_project', { name: p.name }) });
      if (p.id === selected) o.selected = true;
      select.appendChild(o);
    });
  }

  // skills
  async function renderSkills() {
    await loadSkills();
    var box = $('skill-list'); box.textContent = '';
    if (!state.skills.length) box.appendChild(el('p', { class: 'muted small', text: t('skills.empty') }));
    state.skills.forEach(function (sk) {
      var card = el('div', { class: 'card skill-card' + (sk.enabled ? '' : ' off') });
      var toggle = el('input', { type: 'checkbox' }); toggle.checked = sk.enabled;
      toggle.addEventListener('change', async function () {
        try { await api('PATCH', '/api/skills/' + sk.id, { enabled: toggle.checked }); sk.enabled = toggle.checked; card.classList.toggle('off', !sk.enabled); }
        catch (e) { fail(e); toggle.checked = !toggle.checked; }
      });
      card.appendChild(el('div', { class: 'card-head' }, [
        el('span', { class: 'row tight' }, [
          el('code', { class: 'skill-name', text: sk.name }),
          el('span', { class: 'badge' + (sk.builtin ? ' builtin' : ''), text: t(sk.builtin ? 'skills.builtin' : 'skills.custom') })
        ]),
        el('label', { class: 'check small' }, [toggle, el('span', { text: t('skills.enabled') })])
      ]));
      card.appendChild(el('p', { class: 'small skill-desc', text: sk.description }));
      var row = el('div', { class: 'actions left' });
      row.appendChild(el('button', { class: 'ghost small', text: t(sk.builtin ? 'skills.view' : 'common.edit'), onclick: function () { openSkillDialog(sk); } }));
      row.appendChild(el('a', { class: 'button ghost small', href: '/api/skills/' + sk.id + '/export', download: sk.name + '.SKILL.md', text: t('skills.export') }));
      if (!sk.builtin) row.appendChild(el('button', { class: 'danger small', text: t('common.delete'), onclick: async function () {
        if (!confirm(t('skills.delete_confirm', { name: sk.name }))) return;
        try { await api('DELETE', '/api/skills/' + sk.id); renderSkills(); } catch (e) { fail(e); }
      } }));
      card.appendChild(row);
      box.appendChild(card);
    });
  }
  function skillCount() { $('sk-count').textContent = t('skills.chars', { n: $('sk-body').value.length }); }
  function openSkillDialog(sk, copyOf) {
    var ro = !!(sk && sk.builtin);
    $('sk-id').value = sk && !copyOf ? sk.id : '';
    $('sk-heading').textContent = t(ro ? 'skills.dialog_view' : (sk && !copyOf ? 'skills.dialog_edit' : 'skills.dialog_create'));
    var src = sk || copyOf || {};
    $('sk-name').value = copyOf ? copyOf.name + '-' + t('skills.copy_suffix') : (src.name || '');
    $('sk-desc').value = src.description || '';
    $('sk-body').value = src.body || '';
    ['sk-name', 'sk-desc', 'sk-body'].forEach(function (id) { $(id).readOnly = ro; });
    show($('sk-builtin-note'), ro);
    show($('sk-save'), !ro);
    show($('sk-duplicate'), ro);
    $('sk-duplicate').onclick = function () { $('skill-dialog').close(); openSkillDialog(null, sk); };
    skillCount();
    if (!$('skill-dialog').open) $('skill-dialog').showModal();
  }
  async function submitSkill(ev) {
    ev.preventDefault();
    if (!ev.submitter || ev.submitter.value !== 'save') { $('skill-dialog').close(); return; }
    var id = $('sk-id').value;
    var body = { name: $('sk-name').value.trim(), description: $('sk-desc').value.trim(), body: $('sk-body').value };
    try {
      if (id) await api('PATCH', '/api/skills/' + id, body); else await api('POST', '/api/skills', body);
      $('skill-dialog').close(); toast(t('common.saved'), 'ok'); renderSkills();
    } catch (e) { fail(e); }
  }
  async function submitSkillImport(ev) {
    ev.preventDefault();
    var input = $('skill-import-input');
    if (!input.files.length) return;
    var fd = new FormData(); fd.append('file', input.files[0]);
    try {
      var sk = await api('POST', '/api/skills/import', fd, true);
      toast(t('skills.imported', { name: sk.name }), 'ok');
      input.value = ''; input.dispatchEvent(new Event('lanternkeep:cleared')); renderSkills();
    } catch (e) { fail(e); }
  }

  // projects
  async function openProjectDialog(p) {
    try { await Promise.all([loadSkills(), loadModels(), loadProjects()]); } catch (e) { fail(e); return; }
    if (p) p = projectById(p.id) || p;
    $('pj-id').value = p ? p.id : '';
    $('pj-heading').textContent = t(p ? 'projects.dialog_edit' : 'projects.dialog_create');
    $('pj-name').value = p ? p.name : '';
    $('pj-instructions').value = p ? p.instructions : '';
    modelOptions($('pj-model'), p ? p.model : '', 'projects.model_global', 'chat');
    $('pj-global').checked = p ? p.use_global_files : true;
    var custom = !!(p && p.skill_mode === 'custom');
    $('pj-skills-custom').checked = custom; $('pj-skills-inherit').checked = !custom;
    var chosen = p ? p.skill_ids : [];
    var grid = $('pj-skill-list'); grid.textContent = '';
    if (!state.skills.length) grid.appendChild(el('p', { class: 'muted small', text: t('projects.skills_empty') }));
    state.skills.forEach(function (sk) {
      var cb = el('input', { type: 'checkbox', 'data-skill': sk.id });
      cb.checked = chosen.indexOf(sk.id) >= 0;
      grid.appendChild(el('label', { class: 'check small' + (sk.enabled ? '' : ' muted') }, [cb,
        el('code', { text: sk.enabled ? sk.name : t('projects.skill_disabled', { name: sk.name }) })]));
    });
    syncSkillMode();
    show($('pj-delete'), !!p);
    await renderProjectFiles(p);
    $('project-dialog').showModal();
    $('pj-name').focus();
  }
  function syncSkillMode() {
    var custom = $('pj-skills-custom').checked;
    $('pj-skill-list').classList.toggle('disabled', !custom);
    $('pj-skill-list').querySelectorAll('input').forEach(function (x) { x.disabled = !custom; });
  }
  async function renderProjectFiles(p) {
    var ul = $('pj-file-list'); ul.textContent = '';
    var storage = state.status && state.status.storage;
    show($('pj-upload-row'), !!p && storage);
    $('pj-files-hint').textContent = !storage ? t('err.storage.not_configured') : (p ? t('projects.files_hint') : t('projects.files_after_create'));
    if (!p || !storage) return;
    var list = await api('GET', '/api/files?project=' + encodeURIComponent(p.id));
    if (!list.length) ul.appendChild(el('li', { class: 'muted small', text: t('files.empty') }));
    list.forEach(function (f) {
      ul.appendChild(el('li', { class: 'item' }, [
        el('div', { class: 'grow' }, [el('span', { text: f.filename }), el('span', { class: 'muted small', text: ' \u00b7 ' + t('files.status_' + f.status) + ' \u00b7 ' + fmtSize(f.size) })]),
        el('button', { type: 'button', class: 'ghost small', text: t('projects.make_global'), onclick: async function () {
          try { await api('PATCH', '/api/files/' + f.id, { project_id: null }); toast(t('files.moved'), 'ok'); await loadProjects(); renderProjectFiles(p); } catch (e) { fail(e); }
        } })
      ]));
    });
  }
  async function uploadProjectFile() {
    var pid = $('pj-id').value;
    var input = $('pj-upload-input');
    if (!pid || !input.files.length) return;
    var f = input.files[0];
    if (state.status && f.size > state.status.max_upload_mb * 1048576) { toast(t('err.files.too_large', { max_mb: state.status.max_upload_mb }), 'error'); return; }
    var fd = new FormData(); fd.append('file', f); fd.append('project_id', pid);
    try {
      await api('POST', '/api/files', fd, true);
      input.value = ''; input.dispatchEvent(new Event('lanternkeep:cleared'));
      await loadProjects(); renderProjectFiles(projectById(pid));
    } catch (e) { fail(e); }
  }
  async function submitProject(ev) {
    ev.preventDefault();
    if (!ev.submitter || ev.submitter.value !== 'save') { $('project-dialog').close(); return; }
    var id = $('pj-id').value;
    var skillIds = [];
    $('pj-skill-list').querySelectorAll('input[data-skill]').forEach(function (cb) { if (cb.checked) skillIds.push(cb.getAttribute('data-skill')); });
    var body = {
      name: $('pj-name').value.trim(), instructions: $('pj-instructions').value, model: $('pj-model').value,
      use_global_files: $('pj-global').checked, skill_mode: $('pj-skills-custom').checked ? 'custom' : 'inherit', skill_ids: skillIds
    };
    try {
      var p = id ? await api('PATCH', '/api/projects/' + id, body) : await api('POST', '/api/projects', body);
      await loadProjects();
      if (!id) { setExpanded(p.id, true); toast(t('projects.created'), 'ok'); }
      else toast(t('common.saved'), 'ok');
      $('project-dialog').close();
      renderConvList(); renderHeader();
    } catch (e) { fail(e); }
  }
  function openProjectDelete() {
    var p = projectById($('pj-id').value);
    if (!p) return;
    $('pd-heading').textContent = t('projects.delete_title', { name: p.name });
    $('pd-summary').textContent = t('projects.delete_summary', { chats: p.conversation_count, files: p.file_count });
    document.querySelectorAll('#project-delete-form input[type=radio]').forEach(function (r) { r.checked = r.defaultChecked; });
    $('project-delete-dialog').showModal();
  }
  async function submitProjectDelete(ev) {
    ev.preventDefault();
    var dlg = $('project-delete-dialog');
    if (!ev.submitter || ev.submitter.value !== 'delete') { dlg.close(); return; }
    var p = projectById($('pj-id').value);
    if (!p) { dlg.close(); return; }
    var chats = document.querySelector('input[name=pd-chats]:checked').value;
    var files = document.querySelector('input[name=pd-files]:checked').value;
    try {
      var r = await api('DELETE', '/api/projects/' + p.id + '?chats=' + chats + '&files=' + files);
      dlg.close(); $('project-dialog').close();
      toast(t('projects.deleted', r), 'ok');
      if (state.pendingProject === p.id) state.pendingProject = null;
      await loadConvs();
      if (state.conv && state.conv.project_id === p.id) {
        if (chats === 'delete') { detach(); state.conv = null; renderConversation(); }
        else { state.conv.project_id = null; }
      }
      renderHeader();
    } catch (e) { fail(e); }
  }

  async function submitImport(ev) {
    ev.preventDefault();
    var input = $('import-input');
    if (!input.files.length) return;
    if (!confirm(t('backup.import_confirm'))) return;
    var fd = new FormData(); fd.append('file', input.files[0]);
    try {
      var r = await api('POST', '/api/backup/import', fd, true);
      var parts = Object.keys(r.imported).map(function (k) { return t('backup.kind_' + k) + ': ' + r.imported[k]; });
      $('import-status').textContent = t('backup.imported') + (parts.length ? ' ' + parts.join(', ') : '');
      input.value = ''; input.dispatchEvent(new Event('lanternkeep:cleared')); loadConvs();
    } catch (e) { fail(e); }
  }

  function bindFilePicker(inputId, nameId) {
    var input = $(inputId), name = $(nameId);
    var update = function () {
      if (input.files.length) { name.removeAttribute('data-i18n'); name.textContent = input.files[0].name; }
      else { name.setAttribute('data-i18n', 'files.none_chosen'); name.textContent = t('files.none_chosen'); }
    };
    input.addEventListener('change', update);
    input.form.addEventListener('reset', function () { setTimeout(update, 0); });
    input.addEventListener('lanternkeep:cleared', update);
  }

  // ------------------------------------------------------------------ wiring
  function bindUI() {
    $('composer').addEventListener('submit', send);
    $('input').addEventListener('input', autosize);
    $('input').addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('composer').requestSubmit(); }
    });
    $('stop-btn').addEventListener('click', stop);
    $('new-chat').addEventListener('click', function () { newChat(null); });
    $('new-project').addEventListener('click', function () { openProjectDialog(null); });
    $('project-form').addEventListener('submit', submitProject);
    $('pj-delete').addEventListener('click', openProjectDelete);
    $('pj-upload-btn').addEventListener('click', uploadProjectFile);
    $('pj-skills-custom').addEventListener('change', syncSkillMode);
    $('pj-skills-inherit').addEventListener('change', syncSkillMode);
    $('project-delete-form').addEventListener('submit', submitProjectDelete);
    $('skill-new').addEventListener('click', function () { openSkillDialog(null); });
    $('skill-form').addEventListener('submit', submitSkill);
    $('sk-body').addEventListener('input', skillCount);
    $('skill-import-form').addEventListener('submit', submitSkillImport);
    $('s-search-provider').addEventListener('change', updateSearchFields);
    $('s-fetch-jina').addEventListener('change', updateSearchFields);
    $('search-test-form').addEventListener('submit', testSearch);
    var searchTimer = null;
    $('conv-search').addEventListener('input', function () { clearTimeout(searchTimer); searchTimer = setTimeout(function () { loadConvs().catch(fail); }, 250); });
    $('model-select').addEventListener('change', changeModel);
    $('conv-settings-btn').addEventListener('click', openConvSettings);
    $('conv-form').addEventListener('submit', function (e) { if (e.submitter && e.submitter.value === 'save') saveConvSettings(); });
    $('attach-btn').addEventListener('click', openAttach);
    $('open-settings').addEventListener('click', function () { openSettings(); });
    $('settings-close').addEventListener('click', function () { $('settings-dialog').close(); });
    document.querySelectorAll('#settings-tabs button').forEach(function (b) { b.addEventListener('click', function () { openTab(b.getAttribute('data-tab')); }); });
    $('s-general-save').addEventListener('click', saveGeneral);
    $('s-search-save').addEventListener('click', saveSearch);
    $('provider-form').addEventListener('submit', submitProvider);
    $('p-cancel').addEventListener('click', resetProviderForm);
    $('mcp-form').addEventListener('submit', submitMcp);
    $('memory-form').addEventListener('submit', submitMemory);
    $('upload-form').addEventListener('submit', submitUpload);
    $('import-form').addEventListener('submit', submitImport);
    bindFilePicker('upload-input', 'upload-name');
    bindFilePicker('import-input', 'import-name');
    bindFilePicker('skill-import-input', 'skill-import-name');
    bindFilePicker('pj-upload-input', 'pj-upload-name');
    $('logout').addEventListener('click', async function () { try { await api('POST', '/api/logout'); } catch (e) { /* ignore */ } location.href = '/login'; });
    $('sidebar-open').addEventListener('click', function () { $('sidebar').classList.add('open'); });
    $('sidebar-close').addEventListener('click', closeSidebar);
    $('settings-dialog').addEventListener('close', function () { loadModels().then(renderModelSelect).catch(function () {}); });
    window.addEventListener('focus', function () { if (state.conv && !state.es && state.genStatus === 'running') reloadConversation(); });
  }

  init();
})();
