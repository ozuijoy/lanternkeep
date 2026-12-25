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
      if (attrs[k] === null || attrs[k] === undefined) return;
      if (k === 'text') e.textContent = attrs[k];
      else if (k === 'html') e.innerHTML = attrs[k];
      else if (k === 'class') e.className = attrs[k];
      else if (k === 'style') e.style.cssText = attrs[k]; // CSSOM: allowed by the CSP (style attributes are not)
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
      renderConvList(); renderConversation(true); renderModelSelect(); renderThemeButton(); renderComposerChips();
      if ($('settings-dialog').open) openTab(currentTab);
    });
    bindUI();
    try {
      state.status = await api('GET', '/api/status');
      await Promise.all([loadModels(), loadSettings(), loadConvs(), loadAgents()]);
      if (window.LanternkeepTheme && !window.LanternkeepTheme.stored() && state.settings.ui_theme) setTheme(state.settings.ui_theme, false);
    } catch (e) { fail(e); }
    renderThemeButton();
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
    if (c.is_task) li.appendChild(el('span', { class: 'task-mark', title: t('tasks.conv_badge'), 'aria-label': t('tasks.conv_badge'), role: 'img' }));
    if (c.is_branch) li.appendChild(el('span', { class: 'branch-mark act-ico ico-branch', title: t('chat.branch_badge'), 'aria-label': t('chat.branch_badge'), role: 'img' }));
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
    detach(); state.conv = null; state.pendingProject = projectId || null; state.pendingMode = null; state.pendingProfile = null; closeArtifact(); setBusy(null, null);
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
      var o = el('option', { value: m.ref, text: m.model + ' \u00b7 ' + m.provider + ((m.tags || []).indexOf('vision') >= 0 ? ' \u00b7 ' + t('vision.badge') : '') });
      if (m.ref === selected) o.selected = true;
      groups[m.provider_id].appendChild(o);
    });
    if (selected && !state.models.some(function (m) { return m.ref === selected; })) {
      select.appendChild(el('option', { value: selected, text: t('chat.model_missing', { model: selected }), selected: 'selected' }));
    }
  }
  function renderModelSelect() {
    modelOptions($('model-select'), state.conv ? state.conv.model : '', 'chat.model_default', 'chat');
    renderAgentSelect();
  }

  // ------------------------------------------------------------------ conversation
  async function openConversation(id) {
    detach();
    if (!state.conv || state.conv.id !== id) closeArtifact();
    state.renderFrom = undefined; state.toolArgs = {};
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
    renderContext();
    renderMode();
    renderUsageTotal();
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
  // A message node is reused when nothing it shows has changed, so reloading a long conversation
  // (after every reply, on reattach, on focus) does not re-parse every message's Markdown.
  function resultsMap() {
    var r = {};
    ((state.conv && state.conv.messages) || []).forEach(function (m) { if (m.role === 'tool' && m.tool_call_id) r[m.tool_call_id] = m; });
    return r;
  }
  function msgSig(m, approvalsByCall, results) {
    var aps = (m.tool_calls || []).map(function (tc) {
      var a = approvalsByCall[tc.id], r = results && results[tc.id];
      return (a ? a.id + a.status : '') + ':' + (r ? r.id + '.' + (r.content || '').length : '');
    }).join(',');
    var meta = m.meta || {}, v = versionOf(m), ch = turnChanges(m);
    return [I18N.state.code, m.status, (m.content || '').length, (m.tool_calls || []).length, aps, meta.model || '',
      meta.error || '', isLastTurn(m) ? '1' : '0', busyNow() ? 'b' : '', v ? v.i + '/' + v.n : '',
      ch ? ch.count + (ch.undone ? 'u' : '') : '', (meta.reasoning || '').length, meta.usage ? meta.usage.total_tokens : '',
      meta.cost == null ? '' : meta.cost, currency()].join('|');
  }
  var WINDOW = 120; // messages rendered at once; earlier ones load when scrolled to the top
  function renderConversation(force) {
    renderHeader();
    renderAttached();
    renderTodos();
    var box = $('messages');
    streamCache = {};
    if (!state.conv || state.conv.messages.length === 0) {
      box.textContent = '';
      box.removeAttribute('data-conv');
      var w = el('div', { class: 'welcome' }, [el('h1', { text: t('chat.welcome_title') }), el('p', { class: 'muted', text: t('chat.welcome_body') })]);
      if (state.models.length === 0) w.appendChild(el('p', { class: 'banner warn', text: t('chat.no_models') }));
      w.appendChild(el('p', { class: 'muted small shortcuts-hint', text: t('chat.shortcuts_hint') }));
      box.appendChild(w);
      return;
    }
    var msgs = state.conv.messages;
    if (box.getAttribute('data-conv') !== state.conv.id || state.renderFrom === undefined) state.renderFrom = Math.max(0, msgs.length - WINDOW);
    if (state.renderFrom > msgs.length) state.renderFrom = Math.max(0, msgs.length - WINDOW);
    var approvalsByCall = approvalMap();
    var results = resultsMap();
    var old = {};
    if (!force && box.getAttribute('data-conv') === state.conv.id) {
      box.querySelectorAll(':scope > .msg[data-id]').forEach(function (n) { old[n.getAttribute('data-id')] = n; });
    }
    // Same chat re-rendered (approval, reload, regenerate, edit, branch switch): keep the reader where they were.
    // Measured before reused nodes move into the fragment, which would empty the box.
    // Pinned to the bottom stays pinned; otherwise the first visible message keeps its offset.
    var same = box.getAttribute('data-conv') === state.conv.id;
    var anchor = same && !isPinned(box) ? scrollAnchor(box) : null;
    var frag = document.createDocumentFragment();
    if (state.renderFrom > 0) frag.appendChild(earlierButton());
    for (var i = state.renderFrom; i < msgs.length; i++) {
      var m = msgs[i];
      var sig = msgSig(m, approvalsByCall, results);
      var n = old[m.id];
      if (!n || n.getAttribute('data-sig') !== sig || m.status === 'streaming') { n = renderMessage(m, approvalsByCall, results); n.setAttribute('data-sig', sig); }
      frag.appendChild(n);
    }
    scrollState.restoring = true;
    if (same) reconcile(box, Array.prototype.slice.call(frag.childNodes));
    else { box.textContent = ''; box.appendChild(frag); }
    box.setAttribute('data-conv', state.conv.id);
    stats.fullRenders++;
    if (!same) scrollState.pinned = true;
    if (anchor) restoreAnchor(box, anchor); else scrollBottom(true);
    scrollState.restoring = false;
    observeEarlier();
  }
  // Bring box's children to `want` without detaching nodes that stay: emptying and refilling the
  // list could reset the scroll position (and trigger "load earlier").
  function reconcile(box, want) {
    var keep = new Set(want);
    var cur = box.firstChild;
    want.forEach(function (n) {
      while (cur && !keep.has(cur)) { var gone = cur; cur = cur.nextSibling; box.removeChild(gone); }
      if (cur === n) cur = cur.nextSibling;
      else box.insertBefore(n, cur);
    });
    while (cur) { var nx = cur.nextSibling; box.removeChild(cur); cur = nx; }
  }
  function earlierButton() {
    return el('div', { class: 'earlier' }, [el('button', { type: 'button', class: 'ghost small', id: 'earlier-btn',
      text: t('chat.show_earlier', { n: state.renderFrom }), onclick: showEarlier })]);
  }
  var earlierObserver = null;
  function observeEarlier() {
    if (earlierObserver) earlierObserver.disconnect();
    var b = $('earlier-btn');
    if (!b || !window.IntersectionObserver) return;
    earlierObserver = new IntersectionObserver(function (entries) {
      if (entries.some(function (e) { return e.isIntersecting; })) showEarlier();
    }, { root: $('messages'), rootMargin: '400px 0px 0px 0px' });
    earlierObserver.observe(b);
  }
  function showEarlier() {
    if (!state.conv || !state.renderFrom) return;
    var box = $('messages');
    var before = box.scrollHeight, top = box.scrollTop;
    var from = Math.max(0, state.renderFrom - WINDOW);
    var approvalsByCall = approvalMap(), results = resultsMap();
    var prevFrom = state.renderFrom;
    state.renderFrom = from;
    var frag = document.createDocumentFragment();
    if (from > 0) frag.appendChild(earlierButton());
    for (var i = from; i < prevFrom; i++) {
      var m = state.conv.messages[i];
      var n = renderMessage(m, approvalsByCall, results); n.setAttribute('data-sig', msgSig(m, approvalsByCall, results));
      frag.appendChild(n);
    }
    var oldBtn = box.querySelector(':scope > .earlier');
    if (oldBtn) oldBtn.replaceWith(frag); else box.insertBefore(frag, box.firstChild);
    box.scrollTop = top + (box.scrollHeight - before);
    scrollState.lastTop = box.scrollTop;
    observeEarlier();
  }
  // scrollState.pinned follows the user's own scrolling (near the bottom = pinned), so content that
  // grows (streaming, a tool card, an approval) keeps a pinned reader at the bottom and never moves
  // a reader who scrolled up.
  var scrollState = { pinned: true, restoring: false, lastTop: 0 };
  // The scroll event that records a user's scroll arrives a frame later; if content changes first,
  // a scrollTop that moved away from where we last put it is the user's scroll, not ours.
  function isPinned(box) {
    if (scrollState.pinned && Math.abs(box.scrollTop - scrollState.lastTop) > 2 &&
        box.scrollHeight - box.scrollTop - box.clientHeight >= 80) scrollState.pinned = false;
    return scrollState.pinned;
  }
  function scrollAnchor(box) {
    var top = box.getBoundingClientRect().top;
    var nodes = box.querySelectorAll(':scope > .msg[data-id]');
    for (var i = 0; i < nodes.length; i++) {
      var r = nodes[i].getBoundingClientRect();
      if (r.bottom > top + 1) return { id: nodes[i].getAttribute('data-id'), offset: r.top - top, scrollTop: box.scrollTop };
    }
    return { id: null, offset: 0, scrollTop: box.scrollTop };
  }
  function restoreAnchor(box, a) {
    var n = a.id && box.querySelector(':scope > .msg[data-id="' + a.id + '"]');
    if (!n) box.scrollTop = a.scrollTop;
    else box.scrollTop += (n.getBoundingClientRect().top - box.getBoundingClientRect().top) - a.offset;
    scrollState.lastTop = box.scrollTop;
  }
  function scrollBottom(force) {
    var box = $('messages');
    if (force || isPinned(box)) { box.scrollTop = box.scrollHeight; scrollState.lastTop = box.scrollTop; if (force) scrollState.pinned = true; }
  }
  function busyNow() { return state.genStatus === 'running' || state.genStatus === 'waiting_approval'; }
  // The last assistant message of the conversation's last turn (where Regenerate is offered)
  function isLastTurn(m) {
    if (!state.conv || m.role !== 'assistant') return false;
    var msgs = state.conv.messages;
    for (var i = msgs.length - 1; i >= 0; i--) {
      if (msgs[i].role === 'assistant') return msgs[i].id === m.id;
      if (msgs[i].role === 'user') return false;
    }
    return false;
  }
  function userBefore(m) {
    var msgs = state.conv.messages, idx = msgs.indexOf(m);
    for (var i = idx; i >= 0; i--) if (msgs[i].role === 'user') return msgs[i];
    return null;
  }
  function copyText(text) {
    var done = function () { toast(t('chat.copied'), 'ok'); };
    if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(done, function () { legacyCopy(text); done(); }); return; }
    legacyCopy(text); done();
  }
  function legacyCopy(text) {
    var ta = el('textarea', { class: 'sr-only' }); ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch (e) { /* ignore */ }
    ta.remove();
  }
  function decorateCode(node) {
    node.querySelectorAll('pre').forEach(function (pre) {
      if (pre.querySelector(':scope > .copy-code')) return;
      pre.classList.add('has-copy');
      pre.appendChild(el('button', { type: 'button', class: 'copy-code', text: t('chat.copy'), 'aria-label': t('chat.copy_code'),
        onclick: function () { var c = pre.querySelector('code'); copyText((c || pre).textContent.replace(new RegExp(t('chat.copy') + '$'), '')); } }));
    });
  }
  function msgActions(m) {
    var row = el('div', { class: 'msg-actions' });
    var busy = busyNow();
    var act = function (label, icon, fn, disabled) {
      var b = el('button', { type: 'button', class: 'icon-btn small act-btn', title: label, 'aria-label': label, onclick: fn },
        [el('span', { class: 'act-ico ico-' + icon, 'aria-hidden': 'true' })]);
      if (disabled) b.disabled = true;
      row.appendChild(b);
    };
    if (m.role === 'user') {
      var ver = versionOf(m);
      if (ver) row.appendChild(versionSwitcher(m, ver, busy));
      act(t('chat.edit_message'), 'edit', function () { startEdit(m); }, busy);
      act(t('chat.branch_here'), 'branch', function () { forkAt(m); });
      act(t('chat.copy'), 'copy', function () { copyText(m.content || ''); });
    } else {
      if (m.content) act(t('chat.copy'), 'copy', function () { copyText(m.content || ''); });
      if (isLastTurn(m)) act(t('chat.regenerate'), 'regen', function () { regenerate(m); }, busy);
      act(t('chat.branch_here'), 'branch', function () { forkAt(m); });
    }
    return row;
  }
  function renderMessage(m, approvalsByCall, results) {
    results = results || resultsMap();
    var wrap = el('div', { class: 'msg ' + m.role, 'data-id': m.id });
    if (m.role === 'user') {
      var imgs = messageImages(m);
      if (imgs) wrap.appendChild(imgs);
      if (m.content || !imgs) wrap.appendChild(el('div', { class: 'bubble user-text', text: m.content }));
      wrap.appendChild(msgActions(m));
      return wrap;
    }
    if (m.role === 'tool') {
      // shown inside its call's card; a stray result (its call is gone) is shown on its own
      if (m.tool_call_id && state.conv.messages.some(function (x) { return (x.tool_calls || []).some(function (tc) { return tc.id === m.tool_call_id; }); })) {
        wrap.classList.add('hidden'); return wrap;
      }
      var d = el('details', { class: 'tool-result' });
      d.appendChild(el('summary', { text: t('tool.result', { name: m.name || '' }) }));
      d.appendChild(el('pre', { text: (m.content || '').slice(0, 20000) }));
      wrap.appendChild(d);
      return wrap;
    }
    if (m.role === 'summary') return renderSummary(m, wrap);
    var rs = reasoningBlock(m);
    if (rs) wrap.appendChild(rs);
    var body = el('div', { class: 'bubble md' });
    body.innerHTML = renderMarkdown(m.content || '');
    if (m.status === 'streaming' && !m.content && !(m.tool_calls || []).length) body.appendChild(el('span', { class: 'typing', text: state.toolArgs && state.toolArgs[m.id] ? '' : t('chat.thinking') }));
    wrap.appendChild(body);
    if (m.status !== 'streaming') decorateCode(body);
    if (m.status === 'streaming' && state.toolArgs && state.toolArgs[m.id]) {
      var ta = state.toolArgs[m.id];
      wrap.appendChild(el('div', { class: 'tool-card preparing' }, [el('span', { class: 'spinner', 'aria-hidden': 'true' }),
        el('span', { text: t('tool.preparing', { name: ta.name || '', n: ta.length }) })]));
    }
    (m.tool_calls || []).forEach(function (tc) {
      var ap = approvalsByCall && approvalsByCall[tc.id];
      wrap.appendChild(toolCard(m, tc, ap, results[tc.id]));
      if (ap && ap.status === 'pending') wrap.appendChild(renderApproval(ap));
    });
    var meta = m.meta || {};
    if (m.status === 'error') wrap.appendChild(el('div', { class: 'msg-note error', text: meta.error ? t('err.' + meta.error, meta.params || {}) : t('err.internal') }));
    else if (m.status === 'stopped') wrap.appendChild(el('div', { class: 'msg-note', text: t('chat.stopped') }));
    else if (m.status === 'interrupted') wrap.appendChild(el('div', { class: 'msg-note', text: t('chat.interrupted') }));
    if (m.status !== 'streaming') {
      var foot = el('div', { class: 'msg-foot' });
      if (meta.model) foot.appendChild(el('span', { class: 'msg-meta model-chip' + (meta.model_override ? ' override' : ''), text: meta.model,
        title: meta.model_override ? t('model.turn_override', { model: meta.model }) : t('model.turn_model', { model: meta.model }) }));
      var us = usageLabel(meta);
      if (us) foot.appendChild(el('span', { class: 'msg-meta usage', text: us.text, title: us.title }));
      var tc = lastOfTurn(m) && turnChanges(m);
      if (tc) foot.appendChild(undoButton(m, tc));
      if (m.content || isLastTurn(m)) foot.appendChild(msgActions(m));
      wrap.appendChild(foot);
    }
    return wrap;
  }
  function parseJson(s) { try { return JSON.parse(s); } catch (e) { return null; } }
  function toolTarget(name, a) {
    if (!a) return '';
    var v = a.name || a.file || a.path || a.to && (a.file + ' \u2192 ' + a.to) || a.url || a.query || a.pattern || a.expression || a.text || '';
    if (name === 'file_move' && a.file) v = a.file + ' \u2192 ' + (a.to || a.new_name || a.scope || '');
    return String(v).slice(0, 120);
  }
  function diffView(oldText, newText) {
    var pre = el('pre', { class: 'diff' });
    String(oldText || '').split('\n').forEach(function (l) { pre.appendChild(el('span', { class: 'del', text: '- ' + l + '\n' })); });
    String(newText || '').split('\n').forEach(function (l) { pre.appendChild(el('span', { class: 'add', text: '+ ' + l + '\n' })); });
    return pre;
  }
  function unifiedView(text) {
    var pre = el('pre', { class: 'diff' });
    String(text || '').split('\n').forEach(function (l) {
      var cls = l.indexOf('+++') === 0 || l.indexOf('---') === 0 ? 'hdr' : (l[0] === '+' ? 'add' : (l[0] === '-' ? 'del' : (l.indexOf('@@') === 0 ? 'hunk' : '')));
      pre.appendChild(el('span', { class: cls, text: l + '\n' }));
    });
    return pre;
  }
  function toolCard(m, tc, ap, res) {
    var name = tc.function.name;
    if (name === 'artifact' && !(ap && ap.status === 'pending')) return artifactCard(m, tc, res);
    var args = parseJson(tc.function.arguments || '{}') || {};
    var out = res ? parseJson(res.content) : null;
    var stateKey = res ? (out && out.error ? (out.error === 'denied' ? 'denied' : 'error') : 'done')
      : (ap && ap.status === 'pending' ? 'waiting' : (m.status === 'streaming' || busyNow() ? 'running' : 'cancelled'));
    var isSkill = name === 'load_skill';
    var d = el('details', { class: 'tool-card ' + stateKey + (isSkill ? ' skill-call' : ''), 'data-call': tc.id });
    if (ap && ap.status === 'pending') d.open = false;
    var sum = el('summary', {});
    sum.appendChild(el('span', { class: 'tool-state-icon ' + stateKey, 'aria-hidden': 'true', text: { done: '\u2713', error: '\u2715', denied: '\u2298', waiting: '\u23F8', running: '\u2026', cancelled: '\u2013' }[stateKey] }));
    sum.appendChild(el('span', { class: 'tool-name', text: isSkill ? t('tool.skill_loaded', { name: args.name || '' }) : name }));
    var target = isSkill ? '' : toolTarget(name, args);
    if (target) sum.appendChild(el('span', { class: 'tool-target', text: target }));
    if (ap && ap.status === 'auto_approved') sum.appendChild(el('span', { class: 'badge auto-approved', text: t('tool.auto_approved_badge') }));
    else if (ap && ap.status !== 'pending') sum.appendChild(el('span', { class: 'badge ap-' + ap.status, text: t('approval.status_' + ap.status) }));
    sum.appendChild(el('span', { class: 'sr-only', text: t('tool.state_' + stateKey) }));
    d.appendChild(sum);
    var bodyEl = el('div', { class: 'tool-body' });
    if (name === 'file_edit' && typeof args.old_string === 'string') {
      bodyEl.appendChild(el('div', { class: 'tool-label', text: t('tool.changes') }));
      bodyEl.appendChild(diffView(args.old_string, args.new_string));
    } else if (name === 'file_write' && typeof args.content === 'string') {
      bodyEl.appendChild(el('div', { class: 'tool-label', text: t('tool.content_' + (args.mode || 'create')) }));
      bodyEl.appendChild(el('pre', { class: 'approval-content', text: args.content.slice(0, 20000) }));
    } else if (name === 'run_python' && typeof args.code === 'string') {
      bodyEl.appendChild(el('pre', { class: 'approval-content code', text: args.code.slice(0, 20000) }));
    } else {
      bodyEl.appendChild(el('pre', { text: prettyArgs(tc.function.arguments) }));
    }
    if (res) {
      bodyEl.appendChild(el('div', { class: 'tool-label', text: t('tool.output') }));
      var shown = out ? JSON.stringify(out, null, 2) : (res.content || '');
      if (out && name === 'file_list' && out.tree) shown = out.tree;
      bodyEl.appendChild(el('pre', { class: 'tool-output', text: shown.slice(0, 20000) }));
    }
    d.appendChild(bodyEl);
    return d;
  }
  function prettyArgs(a) {
    if (typeof a !== 'string') return JSON.stringify(a, null, 2);
    try { return JSON.stringify(JSON.parse(a), null, 2); } catch (e) { return a; }
  }
  function renderApproval(ap) {
    var card = el('div', { class: 'approval ' + ap.status, 'data-approval': ap.id });
    var args = ap.arguments || {};
    if (ap.kind === 'mcp' || ap.kind === 'tool') {
      card.appendChild(el('div', { class: 'approval-title', text: t(ap.kind === 'mcp' ? 'approval.mcp_title' : 'approval.tool_title', { name: ap.tool_name }) }));
      if (ap.reason && ap.reason !== 'ask') card.appendChild(el('div', { class: 'approval-reason', text: t('approval.reason_' + ap.reason, { name: args.name || '', method: args.method || '' }) }));
      if (ap.tool_name === 'file_edit' && typeof args.old_string === 'string') {
        card.appendChild(el('div', { class: 'tool-label', text: (args.file || '') }));
        var holder = el('div', {}, [diffView(args.old_string, args.new_string)]);
        card.appendChild(holder);
        loadPreview(ap, holder);
      } else if (ap.tool_name === 'file_write' && typeof args.content === 'string') {
        var rest = Object.assign({}, args); delete rest.content;
        card.appendChild(el('pre', { text: JSON.stringify(rest, null, 2) }));
        var holder2 = el('div', {}, [el('pre', { class: 'approval-content', text: args.content.slice(0, 20000) })]);
        card.appendChild(holder2);
        if (ap.reason === 'overwrite_existing' || ap.reason === 'append_existing') loadPreview(ap, holder2);
      } else if (ap.tool_name === 'run_python' && typeof args.code === 'string') {
        card.appendChild(el('pre', { class: 'approval-content', text: args.code.slice(0, 20000) }));
      } else card.appendChild(el('pre', { text: JSON.stringify(args, null, 2) }));
    } else if (ap.kind === 'memory_save') {
      card.appendChild(el('div', { class: 'approval-title', text: t('approval.memory_save_title') }));
      if (ap.status === 'pending') card.appendChild(el('textarea', { class: 'approval-edit', rows: '2', maxlength: '2000', text: args.content || '' }));
      else card.appendChild(el('p', { text: args.content || '' }));
    } else if (ap.kind === 'memory_delete') {
      card.appendChild(el('div', { class: 'approval-title', text: t('approval.memory_delete_title', { id: args.id }) }));
    }
    if (ap.status === 'pending') {
      var row = el('div', { class: 'actions left' });
      var gate = isGate(ap);
      row.appendChild(el('button', { class: 'primary', text: t(gate ? 'approval.approve' : 'approval.confirm'), onclick: function () { decide(ap, true, card); } }));
      row.appendChild(el('button', { class: 'ghost', text: t(gate ? 'approval.deny' : 'approval.dismiss'), onclick: function () { decide(ap, false, card); } }));
      card.appendChild(row);
    } else {
      card.appendChild(el('div', { class: 'approval-status', text: t('approval.status_' + ap.status) }));
    }
    return card;
  }
  // The exact change a pending file approval would make, as a unified diff against the stored file
  function loadPreview(ap, holder) {
    api('GET', '/api/approvals/' + ap.id + '/preview').then(function (r) {
      if (!r || !r.diff) return;
      holder.textContent = '';
      holder.appendChild(el('div', { class: 'tool-label', text: t('tool.diff_against', { path: r.path || '' }) }));
      holder.appendChild(unifiedView(r.diff));
    }).catch(function () { /* keep the plain view */ });
  }
  // ---- edit / regenerate / branch / export
  function startEdit(m) {
    var node = $('messages').querySelector('.msg[data-id="' + m.id + '"]');
    if (!node || node.querySelector('.edit-box')) return;
    var ta = el('textarea', { class: 'edit-box', rows: '3', 'aria-label': t('chat.edit_message') });
    ta.value = m.content || '';
    var later = state.conv.messages.some(function (x) { return x.id > m.id; });
    var save = el('button', { type: 'button', class: 'primary small', text: t('chat.save_and_send') });
    var cancel = el('button', { type: 'button', class: 'ghost small', text: t('common.cancel') });
    var box = el('div', { class: 'edit-wrap' }, [ta, later ? el('p', { class: 'muted small', text: t('chat.edit_replaces') }) : null, el('div', { class: 'actions' }, [cancel, save])]);
    node.querySelector('.bubble').replaceWith(box);
    var acts = node.querySelector('.msg-actions'); if (acts) acts.classList.add('hidden');
    ta.focus({ preventScroll: true }); ta.setSelectionRange(ta.value.length, ta.value.length);
    cancel.onclick = function () { rerenderMessage(m); };
    var submit = async function () {
      var text = ta.value.trim();
      if (!text) return;
      save.disabled = true;
      try {
        var r = await api('POST', '/api/conversations/' + state.conv.id + '/messages/' + m.id + '/rerun', { content: text });
        await afterRerun(r.generation_id);
      } catch (e) { save.disabled = false; fail(e); }
    };
    save.onclick = submit;
    ta.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); rerenderMessage(m); }
    });
  }
  async function regenerate(m) {
    var u = userBefore(m);
    if (!u) return;
    try {
      var r = await api('POST', '/api/conversations/' + state.conv.id + '/messages/' + u.id + '/rerun', {});
      await afterRerun(r.generation_id);
    } catch (e) { fail(e); }
  }
  async function afterRerun(gid) {
    state.conv = await api('GET', '/api/conversations/' + state.conv.id);
    setBusy('running', gid);
    renderConversation(true);
    attach(gid);
  }
  async function forkAt(m) {
    try {
      var c = await api('POST', '/api/conversations/' + state.conv.id + '/fork', { message_id: m.id });
      toast(t('chat.branched'), 'ok');
      await loadConvs();
      openConversation(c.id);
    } catch (e) { fail(e); }
  }
  function exportConv(fmt) {
    if (!state.conv) { toast(t('chat.send_first'), 'info'); return; }
    downloadUrl('/api/conversations/' + state.conv.id + '/export?format=' + fmt);
  }
  // Rough context size: about 4 characters per token for Latin text, 1 per CJK character.
  function estimateTokens(s) {
    s = s || '';
    var cjk = (s.match(/[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\u3040-\u30ff]/g) || []).length;
    return Math.ceil(cjk + (s.length - cjk) / 4);
  }
  function renderContext() {
    var node = $('ctx-size');
    if (!state.conv || !state.conv.messages.length) { show(node, false); return; }
    var chars = 0, tokens = 0;
    state.conv.messages.forEach(function (m) {
      var c = (m.content || '') + (m.tool_calls ? JSON.stringify(m.tool_calls) : '');
      chars += c.length; tokens += estimateTokens(c);
    });
    show(node, true);
    var trimmed = chars > (state.status && state.status.history_chars || 200000);
    node.textContent = t('chat.context_tokens', { n: tokens >= 1000 ? (tokens / 1000).toFixed(1) + 'k' : tokens });
    node.classList.toggle('warn', trimmed);
    node.title = trimmed ? t('chat.context_trimmed') : t('chat.context_hint');
  }
  function isGate(ap) { return ap.kind === 'mcp' || ap.kind === 'tool'; }
  async function decide(ap, approve, card) {
    var body = { approve: approve };
    var ta = card.querySelector('.approval-edit');
    if (ta && approve) body.content = ta.value;
    card.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
    try {
      var r = await api('POST', '/api/approvals/' + ap.id, body);
      ap.status = r.status;
      if (approve && !isGate(ap)) toast(t(ap.kind === 'memory_save' ? 'memory.saved' : 'memory.deleted'), 'ok');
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
    if (!text && !imgState.list.length) return;
    hideSlash();
    if (imgState.list.some(function (x) { return x.uploading; })) { toast(t('images.wait'), 'info'); return; }
    if (text.charAt(0) === '/') {
      if (await runSlash(text)) { input.value = ''; autosize(); return; }
      text = input.value.trim(); // a prompt template may have expanded the text
    }
    try {
      if (!state.conv) {
        var c = await api('POST', '/api/conversations', { model: $('model-select').value || '', project_id: state.pendingProject || null,
          mode: state.pendingMode || 'build', profile_id: state.pendingProfile || null });
        state.pendingMode = null; state.pendingProfile = null;
        state.conv = Object.assign(c, { messages: [], approvals: [], files: [] });
        state.pendingProject = null;
        try { localStorage.setItem('lanternkeep.conv', c.id); } catch (e) { /* ignore */ }
      }
      var body = { content: text };
      if (state.nextModel) body.model = state.nextModel;
      if (imgState.list.length) body.images = imgState.list.map(function (x) { return x.id; });
      var r = await api('POST', '/api/conversations/' + state.conv.id + '/messages', body);
      state.nextModel = null; clearImages();
      input.value = ''; autosize();
      scrollState.pinned = true; scrollBottom(true); // a new message always shows the bottom
      setBusy('running', r.generation_id);
      attach(r.generation_id);
      loadConvs().catch(fail);
    } catch (e) { fail(e); }
  }
  function detach() { if (state.es) { state.es.close(); state.es = null; } }
  function attach(gid) {
    detach();
    var es = new EventSource('/api/generations/' + gid + '/events');
    state.watchFrom = state.conv ? state.conv.messages.reduce(function (a, m) { return Math.max(a, m.id); }, 0) : 0;
    state.es = es;
    var on = function (type, fn) { es.addEventListener(type, function (e) { if (state.es !== es) return; fn(JSON.parse(e.data)); }); };
    on('snapshot', function (d) {
      if (!state.conv || d.conversation.id !== state.conv.id) return;
      state.conv = d.conversation;
      renderConversation();
      openNewArtifacts();
    });
    on('message', function (d) {
      upsertMessage(d.message);
      openNewArtifacts();
    });
    on('message_end', function (d) { delete streamQueue[d.message.id]; if (state.toolArgs) delete state.toolArgs[d.message.id]; upsertMessage(d.message); });
    on('delta', function (d) {
      var m = findMessage(d.message_id);
      if (!m) return;
      var cur = m.content || '';
      if (d.pos === u16(cur)) m.content = cur + d.text;
      else if (d.pos < u16(cur) && d.pos + u16(d.text) > u16(cur)) m.content = cur + d.text.slice(u16(cur) - d.pos);
      else return;
      stats.deltas++;
      scheduleStream(m.id);
    });
    on('reasoning', function (d) {
      var m = findMessage(d.message_id);
      if (!m) return;
      m.meta = m.meta || {};
      var cur = m.meta.reasoning || '';
      if (d.pos === u16(cur)) m.meta.reasoning = cur + d.text;
      else if (d.pos < u16(cur) && d.pos + u16(d.text) > u16(cur)) m.meta.reasoning = cur + d.text.slice(u16(cur) - d.pos);
      else return;
      updateReasoning(m);
    });
    on('compacted', function () { toast(t('compact.auto_done'), 'info'); });
    on('todos', function (d) { if (state.conv) { state.conv.todos = d.todos; renderTodos(); } });
    on('files_changed', function () { filesChanged(); });
    on('approval', function (d) { state.conv.approvals.push(d.approval); var m = findMessage(d.approval.message_id); if (m) rerenderMessage(m); });
    on('tool_running', function (d) { var p = callOwner(d.tool_call_id); if (p) { var c = $('messages').querySelector('.tool-card[data-call="' + d.tool_call_id + '"]'); if (c) { c.className = c.className.replace(/\b(cancelled|waiting)\b/, 'running'); } } });
    on('tool_args', function (d) {
      state.toolArgs = state.toolArgs || {};
      state.toolArgs[d.message_id] = { name: d.name, length: d.length };
      var m = findMessage(d.message_id); if (!m) return;
      var node = $('messages').querySelector('.msg[data-id="' + m.id + '"]');
      var prep = node && node.querySelector('.tool-card.preparing span:last-child');
      if (prep) prep.textContent = t('tool.preparing', { name: d.name || '', n: d.length });
      else rerenderMessage(m);
    });
    on('retrying', function (d) {
      var banner = $('banner');
      banner.textContent = t('gen.retrying', { attempt: d.attempt, max: d.max, s: Math.round(d.wait), reason: d.reason });
      banner.className = 'banner warn';
    });
    on('status', function (d) { setBusy(d.status, gid); });
    on('delta', function () { var b = $('banner'); if (b.className.indexOf('warn') >= 0 && state.genStatus === 'running') b.className = 'banner hidden'; });
    on('done', function (d) {
      es.close(); if (state.es === es) state.es = null;
      setBusy(d.status, gid);
      if (d.status === 'error' && d.error) toast(t('err.' + d.error, d.params || {}), 'error');
      reloadConversation().then(openNewArtifacts); loadConvs();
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
      var results = resultsMap();
      var fresh = renderMessage(msg, approvalMap(), results);
      if (msg.status !== 'streaming') fresh.setAttribute('data-sig', msgSig(msg, approvalMap(), results));
      box.appendChild(fresh);
      if (msg.role === 'tool') {
        var parent = callOwner(msg.tool_call_id); if (parent) rerenderMessage(parent);
      }
      else if (msg.role === 'assistant') refreshPrevTurn(msg);
      scrollBottom(false);
    }
    renderContext();
  }
  function callOwner(callId) {
    return callId && state.conv.messages.find(function (m) { return (m.tool_calls || []).some(function (tc) { return tc.id === callId; }); });
  }
  // a new assistant message moves "Regenerate" off the previous one of the same turn
  function refreshPrevTurn(msg) {
    var msgs = state.conv.messages;
    for (var i = msgs.length - 2; i >= 0; i--) {
      if (msgs[i].role === 'user') return;
      if (msgs[i].role === 'assistant') { rerenderMessage(msgs[i]); return; }
    }
  }
  function approvalMap() { var m = {}; (state.conv.approvals || []).forEach(function (a) { m[a.tool_call_id] = a; }); return m; }
  function rerenderMessage(m) {
    delete streamQueue[m.id]; delete streamCache[m.id];
    var node = $('messages').querySelector('.msg[data-id="' + m.id + '"]');
    if (!node && state.conv.messages.indexOf(m) < (state.renderFrom || 0)) return; // not rendered yet
    var results = resultsMap();
    var fresh = renderMessage(m, approvalMap(), results);
    if (m.status !== 'streaming') fresh.setAttribute('data-sig', msgSig(m, approvalMap(), results));
    if (node) node.replaceWith(fresh); else $('messages').appendChild(fresh);
    scrollBottom(false);
  }

  // ------------------------------------------------------------------ streaming renderer
  // Deltas only mark a message dirty; one animation frame renders every dirty message at most
  // once. While streaming, only the message's text is touched: the finished blocks (up to the
  // last blank line outside a code fence) are converted to HTML once and appended, and only the
  // unfinished tail is re-rendered each frame, so a long reply costs O(tail) per frame instead
  // of re-parsing the whole Markdown (and rebuilding the whole message) for every token.
  var streamQueue = {}, streamCache = {}, streamFrame = 0;
  var stats = { deltas: 0, frames: 0, streamRenders: 0, fullRenders: 0, mdChars: 0 };
  window.__lanternkeepStats = stats;
  function scheduleStream(id) {
    streamQueue[id] = true;
    if (!streamFrame) streamFrame = requestAnimationFrame(flushStream);
  }
  function flushStream() {
    streamFrame = 0; stats.frames++;
    var ids = Object.keys(streamQueue); streamQueue = {};
    ids.forEach(function (id) { var m = findMessage(+id); if (m) renderStreaming(m); });
    scrollBottom(false);
  }
  function advanceStable(c, src) {
    // scan complete lines from c.scan; c.cut = end of the last blank line outside a fence
    var nl;
    while ((nl = src.indexOf('\n', c.scan)) >= 0) {
      var line = src.slice(c.scan, nl);
      var fm = line.match(/^\s*(```|~~~)/);
      if (fm) { if (!c.fence) c.fence = fm[1]; else if (fm[1] === c.fence && /^\s*(```|~~~)\s*$/.test(line)) c.fence = null; }
      else if (!c.fence && /^\s*$/.test(line)) c.cut = nl + 1;
      c.scan = nl + 1;
    }
  }
  function renderStreaming(m) {
    var node = $('messages').querySelector('.msg[data-id="' + m.id + '"]');
    var body = node && node.querySelector(':scope > .bubble.md');
    if (!body) { rerenderMessage(m); return; }
    var src = m.content || '';
    var c = streamCache[m.id];
    if (!c || c.body !== body || src.length < c.scan) {
      body.textContent = '';
      c = streamCache[m.id] = { body: body, scan: 0, cut: 0, done: 0, fence: null,
        stable: body.appendChild(el('div', { class: 'md-part' })), tail: body.appendChild(el('div', { class: 'md-part' })) };
    }
    advanceStable(c, src);
    if (c.cut > c.done) {
      var chunk = src.slice(c.done, c.cut);
      c.stable.insertAdjacentHTML('beforeend', renderMarkdown(chunk));
      stats.mdChars += chunk.length;
      c.done = c.cut;
    }
    var tail = src.slice(c.done);
    c.tail.innerHTML = renderMarkdown(tail);
    stats.mdChars += tail.length;
    stats.streamRenders++;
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
    try {
      var p = projectById(state.conv.project_id);
      var lists = await Promise.all([
        p ? api('GET', '/api/files?project=' + encodeURIComponent(p.id)) : Promise.resolve([]),
        !p || p.use_global_files ? api('GET', '/api/files?project=global') : Promise.resolve([])
      ]);
      state.files = lists[0].concat(lists[1]);
    } catch (e) { fail(e); return; }
    $('attach-filter').value = '';
    drawAttachList();
    $('attach-dialog').showModal();
    $('attach-filter').focus();
  }
  function drawAttachList() {
    var ul = $('attach-list'); ul.textContent = '';
    var q = $('attach-filter').value.trim().toLowerCase();
    var attached = (state.conv.files || []).map(function (f) { return f.id; });
    var usable = state.files.filter(function (f) { return f.status === 'ready' && (!q || joinPath(f.path, f.filename).toLowerCase().indexOf(q) >= 0); });
    show($('attach-empty'), usable.length === 0);
    usable.slice(0, 300).forEach(function (f) {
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
      var label = [el('span', { class: 'attach-path muted', text: f.path ? f.path + '/' : '' }), el('span', { text: f.filename })];
      if (state.conv.project_id && !f.project_id) label.push(el('span', { class: 'badge small', text: t('files.scope_global_short') }));
      ul.appendChild(el('li', {}, [el('label', { class: 'check' }, [cb, el('span', { class: 'attach-name' }, label)])]));
    });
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
      else if (tab === 'tools') await renderTools();
      else if (tab === 'tasks') await renderTasks();
      else if (tab === 'agents') await renderAgents();
      else if (tab === 'prompts') await renderPrompts();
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
    $('s-theme').value = themePref();
    $('s-autocompact').checked = !!s.auto_compact;
    $('s-compact-thr').value = Math.round((s.compact_threshold || 0.8) * 100);
    $('s-ctxwin').value = s.default_context_window;
    $('s-currency').value = s.price_currency || '';
    renderModelInfo();
  }
  async function saveGeneral() {
    try {
      state.settings = await api('PATCH', '/api/settings', {
        default_chat_model: $('s-chat-model').value, default_embedding_model: $('s-embed-model').value,
        default_rerank_model: $('s-rerank-model').value, rerank_candidates: parseInt($('s-rrcand').value || '20', 10),
        global_system_prompt: $('s-system').value, temperature: parseFloat($('s-temp').value),
        max_tokens: parseInt($('s-maxtok').value || '0', 10), max_tool_rounds: parseInt($('s-rounds').value, 10),
        memory_inject_chars: parseInt($('s-memcap').value || '0', 10),
        auto_compact: $('s-autocompact').checked, compact_threshold: parseInt($('s-compact-thr').value || '80', 10) / 100,
        default_context_window: parseInt($('s-ctxwin').value || '32768', 10), price_currency: $('s-currency').value.trim() || 'USD',
        model_info: collectModelInfo()
      });
      renderConversation(true);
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
  var TAGS = ['chat', 'embedding', 'rerank', 'vision'];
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
    var pending = (await api('GET', '/api/approvals')).filter(function (a) { return !isGate(a); });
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

  // ------------------------------------------------------------------ file browser (folders)
  // One component for Settings > Files (any scope) and the project dialog (that project's scope).
  var DND_TYPE = 'application/x-lanternkeep-item';
  function joinPath(a, b) { return a ? (b ? a + '/' + b : a) : b; }
  function parentPath(p) { var i = p.lastIndexOf('/'); return i < 0 ? '' : p.slice(0, i); }
  function baseName(p) { var i = p.lastIndexOf('/'); return i < 0 ? p : p.slice(i + 1); }
  function within(p, folder) { return !folder || p === folder || p.indexOf(folder + '/') === 0; }
  function scopeLabel(scope) {
    if (!scope || scope === 'global') return t('files.scope_global_short');
    var p = projectById(scope); return p ? p.name : scope;
  }
  function downloadUrl(url) {
    var a = el('a', { href: url, download: '' }); document.body.appendChild(a); a.click(); a.remove();
  }
  function zipUrl(scope, path) {
    return '/api/files/zip?scope=' + encodeURIComponent(scope || 'global') + (path ? '&path=' + encodeURIComponent(path) : '');
  }
  var browsers = [];
  function createFileBrowser(root, getScope) {
    var fb = { root: root, cwd: '', data: { folders: [], files: [] }, open: {}, poll: null, busy: false };
    var fileInput = el('input', { type: 'file', multiple: '', class: 'sr-only', tabindex: '-1', 'aria-hidden': 'true' });
    var dirInput = el('input', { type: 'file', multiple: '', webkitdirectory: '', class: 'sr-only', tabindex: '-1', 'aria-hidden': 'true' });
    fileInput.addEventListener('change', function () { uploadList(Array.prototype.map.call(fileInput.files, function (f) { return { file: f, rel: f.name }; }), fb.cwd, []).then(function () { fileInput.value = ''; }); });
    dirInput.addEventListener('change', function () { uploadList(Array.prototype.map.call(dirInput.files, function (f) { return { file: f, rel: f.webkitRelativePath || f.name }; }), fb.cwd, []).then(function () { dirInput.value = ''; }); });
    var status = el('p', { class: 'muted small fb-status', role: 'status', 'aria-live': 'polite' });

    function scope() { return getScope() || 'global'; }
    function projectIdOf() { var s = scope(); return s === 'global' ? null : s; }
    function folderSet() { var s = {}; fb.data.folders.forEach(function (d) { s[d] = true; }); return s; }

    async function load() {
      clearTimeout(fb.poll);
      if (!state.status || !state.status.storage) { fb.data = { folders: [], files: [] }; render(); return; }
      fb.data = await api('GET', '/api/files/tree?scope=' + encodeURIComponent(scope()));
      if (fb.cwd && !folderSet()[fb.cwd]) fb.cwd = '';
      render();
      if (fb.data.files.some(function (f) { return f.status === 'processing'; }) && document.body.contains(root))
        fb.poll = setTimeout(function () { if (root.offsetParent !== null) load().catch(fail); }, 2000);
    }
    function go(path) { fb.cwd = path; var p = path; while (p) { fb.open[p] = true; p = parentPath(p); } render(); }

    // ---- drag and drop
    function dragSource(node, item) {
      node.setAttribute('draggable', 'true');
      node.addEventListener('dragstart', function (e) { e.dataTransfer.setData(DND_TYPE, JSON.stringify(item)); e.dataTransfer.effectAllowed = 'move'; });
    }
    function dropTarget(node, folder) {
      node.addEventListener('dragover', function (e) {
        var types = Array.prototype.slice.call(e.dataTransfer.types || []);
        if (types.indexOf(DND_TYPE) >= 0 || types.indexOf('Files') >= 0) { e.preventDefault(); e.stopPropagation(); node.classList.add('drop-on'); }
      });
      node.addEventListener('dragleave', function () { node.classList.remove('drop-on'); });
      node.addEventListener('drop', function (e) {
        node.classList.remove('drop-on');
        e.preventDefault(); e.stopPropagation();
        var raw = e.dataTransfer.getData(DND_TYPE);
        if (raw) { var it = JSON.parse(raw); moveItem(it, folder).catch(fail); return; }
        dropFromOs(e.dataTransfer, folder).catch(fail);
      });
    }
    async function moveItem(it, folder) {
      if (it.kind === 'file') {
        var f = fb.data.files.find(function (x) { return x.id === it.id; });
        if (!f || f.path === folder) return;
        await api('PATCH', '/api/files/' + it.id, { path: folder });
      } else {
        if (it.path === folder || parentPath(it.path) === folder) return;
        if (within(folder, it.path)) { toast(t('err.files.move_into_itself'), 'error'); return; }
        await api('PATCH', '/api/folders', { scope: scope(), path: it.path, new_path: joinPath(folder, baseName(it.path)) });
      }
      toast(t('fb.moved'), 'ok');
      await load();
    }
    async function readAllEntries(reader) {
      var out = [];
      for (;;) {
        var batch = await new Promise(function (res, rej) { reader.readEntries(res, rej); });
        if (!batch.length) return out;
        out = out.concat(batch);
      }
    }
    async function walkEntry(entry, prefix, files, dirs) {
      if (entry.isFile) {
        var f = await new Promise(function (res, rej) { entry.file(res, rej); });
        files.push({ file: f, rel: joinPath(prefix, f.name) });
      } else if (entry.isDirectory) {
        var here = joinPath(prefix, entry.name);
        var kids = await readAllEntries(entry.createReader());
        if (!kids.length) dirs.push(here);
        for (var i = 0; i < kids.length; i++) await walkEntry(kids[i], here, files, dirs);
      }
    }
    async function dropFromOs(dt, folder) {
      var items = Array.prototype.slice.call(dt.items || []);
      var entries = items.map(function (i) { return i.webkitGetAsEntry ? i.webkitGetAsEntry() : null; }).filter(Boolean);
      var files = [], dirs = [];
      if (entries.length) { for (var i = 0; i < entries.length; i++) await walkEntry(entries[i], '', files, dirs); }
      else Array.prototype.forEach.call(dt.files || [], function (f) { files.push({ file: f, rel: f.name }); });
      await uploadList(files, folder, dirs);
    }

    // ---- uploads (sequential: bounded memory on small servers, clear progress)
    async function uploadList(list, folder, emptyDirs) {
      if (!list.length && !emptyDirs.length) return;
      var max = state.status ? state.status.max_upload_mb * 1048576 : Infinity;
      var tooBig = list.filter(function (x) { return x.file.size > max; });
      var ok = list.filter(function (x) { return x.file.size <= max && x.file.size > 0; });
      var failed = 0;
      fb.busy = true;
      try {
        for (var d = 0; d < emptyDirs.length; d++) {
          try { await api('POST', '/api/folders', { scope: scope(), path: joinPath(folder, emptyDirs[d]) }); } catch (e) { failed++; }
        }
        for (var i = 0; i < ok.length; i++) {
          status.textContent = t('fb.uploading', { n: i + 1, total: ok.length, name: ok[i].rel });
          var fd = new FormData();
          fd.append('file', ok[i].file, ok[i].file.name);
          fd.append('relpath', ok[i].rel);
          fd.append('folder', folder);
          if (projectIdOf()) fd.append('project_id', projectIdOf());
          try { await api('POST', '/api/files', fd, true); } catch (e) { failed++; toast(ok[i].rel + ': ' + e.message, 'error'); }
        }
      } finally { fb.busy = false; }
      status.textContent = '';
      if (tooBig.length) toast(t('fb.skipped_large', { n: tooBig.length, max_mb: state.status.max_upload_mb }), 'error');
      else if (!failed && ok.length) toast(t('fb.uploaded', { n: ok.length }), 'ok');
      await load();
      afterChange();
    }

    // ---- actions
    async function newFolder() {
      var name = prompt(t('fb.new_folder_prompt'));
      if (!name || !name.trim()) return;
      try { await api('POST', '/api/folders', { scope: scope(), path: joinPath(fb.cwd, name.trim()) }); await load(); } catch (e) { fail(e); }
    }
    async function renameFile(f) {
      var name = prompt(t('fb.rename_prompt'), f.filename);
      if (!name || name.trim() === f.filename) return;
      try { await api('PATCH', '/api/files/' + f.id, { filename: name.trim() }); await load(); } catch (e) { fail(e); }
    }
    async function renameFolder(path) {
      var name = prompt(t('fb.rename_prompt'), baseName(path));
      if (!name || name.trim() === baseName(path)) return;
      var dest = joinPath(parentPath(path), name.trim());
      try {
        await api('PATCH', '/api/folders', { scope: scope(), path: path, new_path: dest });
        if (within(fb.cwd, path)) fb.cwd = dest + fb.cwd.slice(path.length);
        await load();
      } catch (e) { fail(e); }
    }
    async function deleteFile(f) {
      if (!confirm(t('files.delete_confirm', { name: joinPath(f.path, f.filename) }))) return;
      try { await api('DELETE', '/api/files/' + f.id); await load(); afterChange(); } catch (e) { fail(e); }
    }
    async function deleteFolder(path) {
      var nf = fb.data.files.filter(function (f) { return within(f.path, path); }).length;
      var nd = fb.data.folders.filter(function (d) { return d !== path && within(d, path); }).length;
      if (!confirm(t('fb.delete_folder_confirm', { name: path, files: nf, folders: nd }))) return;
      try {
        await api('DELETE', '/api/folders?scope=' + encodeURIComponent(scope()) + '&path=' + encodeURIComponent(path));
        if (within(fb.cwd, path)) fb.cwd = parentPath(path);
        await load(); afterChange();
      } catch (e) { fail(e); }
    }
    function moveDialog(item) {
      var dlg = $('move-dialog');
      var isFile = item.kind === 'file';
      $('mv-heading').textContent = t(isFile ? 'fb.move_file_title' : 'fb.move_folder_title', { name: isFile ? item.file.filename : baseName(item.path) });
      var scopeSel = $('mv-scope');
      show($('mv-scope-row'), isFile);
      scopeSel.textContent = '';
      scopeSel.appendChild(el('option', { value: 'global', text: t('files.scope_global_short') }));
      state.projects.forEach(function (p) { scopeSel.appendChild(el('option', { value: p.id, text: p.name })); });
      scopeSel.value = scope();
      var list = $('mv-folders');
      async function fill() {
        var data = scopeSel.value === scope() ? fb.data : await api('GET', '/api/files/tree?scope=' + encodeURIComponent(scopeSel.value));
        list.textContent = '';
        var current = isFile ? (scopeSel.value === scope() ? item.file.path : null) : parentPath(item.path);
        [''].concat(data.folders).forEach(function (d) {
          if (!isFile && within(d, item.path)) return;
          var rb = el('input', { type: 'radio', name: 'mv-folder', value: d });
          if (d === (current === null ? '' : current)) rb.checked = true;
          var depth = d ? d.split('/').length : 0;
          list.appendChild(el('li', { style: 'padding-left:' + (depth * 16) + 'px' }, [el('label', { class: 'check' }, [rb,
            el('span', { class: 'fb-icon folder', 'aria-hidden': 'true' }), el('span', { text: d ? baseName(d) : t('fb.root') })])]));
        });
      }
      scopeSel.onchange = function () { fill().catch(fail); };
      $('mv-form').onsubmit = async function (ev) {
        ev.preventDefault();
        if (!ev.submitter || ev.submitter.value !== 'move') { dlg.close(); return; }
        var picked = list.querySelector('input[name=mv-folder]:checked');
        var dest = picked ? picked.value : '';
        try {
          if (isFile) {
            var body = { path: dest };
            if (scopeSel.value !== scope()) body.project_id = scopeSel.value === 'global' ? null : scopeSel.value;
            await api('PATCH', '/api/files/' + item.file.id, body);
          } else {
            await api('PATCH', '/api/folders', { scope: scope(), path: item.path, new_path: joinPath(dest, baseName(item.path)) });
          }
          dlg.close(); toast(t('fb.moved'), 'ok');
          await loadProjects(); await load(); afterChange();
        } catch (e) { fail(e); }
      };
      fill().then(function () { dlg.showModal(); }).catch(fail);
    }
    function afterChange() { browsers.forEach(function (b) { if (b !== fb.api && b.visible()) b.load().catch(function () {}); }); }

    // ---- render
    function iconBtn(label, glyph, fn, cls) {
      return el('button', { type: 'button', class: 'icon-btn small' + (cls ? ' ' + cls : ''), title: label, 'aria-label': label, text: glyph, onclick: function (e) { e.stopPropagation(); fn(); } });
    }
    function menu(label, items) {
      var d = el('details', { class: 'menu' });
      d.appendChild(el('summary', { class: 'button ghost small', text: label }));
      var ul = el('div', { class: 'menu-list', role: 'menu' });
      items.forEach(function (it) {
        ul.appendChild(el('button', { type: 'button', role: 'menuitem', class: 'menu-item', text: it[0], onclick: function () { d.open = false; it[1](); } }));
      });
      d.appendChild(ul);
      return d;
    }
    function render() {
      root.textContent = '';
      var storage = state.status && state.status.storage;
      if (!storage) { root.appendChild(el('p', { class: 'muted small', text: t('err.storage.not_configured') })); return; }
      var bar = el('div', { class: 'fb-toolbar' });
      var crumbs = el('nav', { class: 'fb-crumbs', 'aria-label': t('fb.path') });
      var rootBtn = el('button', { type: 'button', class: 'crumb', text: scopeLabel(scope()), onclick: function () { go(''); } });
      dropTarget(rootBtn, ''); crumbs.appendChild(rootBtn);
      var acc = '';
      (fb.cwd ? fb.cwd.split('/') : []).forEach(function (seg) {
        acc = joinPath(acc, seg);
        var p = acc;
        crumbs.appendChild(el('span', { class: 'crumb-sep', text: '/', 'aria-hidden': 'true' }));
        var b = el('button', { type: 'button', class: 'crumb', text: seg, onclick: function () { go(p); } });
        if (p === fb.cwd) b.setAttribute('aria-current', 'page');
        dropTarget(b, p); crumbs.appendChild(b);
      });
      bar.appendChild(crumbs);
      bar.appendChild(el('span', { class: 'grow' }));
      bar.appendChild(el('button', { type: 'button', class: 'ghost small', text: t('fb.new_folder'), onclick: newFolder }));
      bar.appendChild(menu(t('fb.upload'), [[t('fb.upload_files'), function () { fileInput.click(); }], [t('fb.upload_folder'), function () { dirInput.click(); }]]));
      var dl = [[fb.cwd ? t('fb.zip_this_folder', { name: baseName(fb.cwd) }) : t('fb.zip_all', { name: scopeLabel(scope()) }), function () { downloadUrl(zipUrl(scope(), fb.cwd)); }]];
      if (fb.cwd) dl.push([t('fb.zip_all', { name: scopeLabel(scope()) }), function () { downloadUrl(zipUrl(scope(), '')); }]);
      bar.appendChild(menu(t('fb.download'), dl));
      root.appendChild(bar);
      var body = el('div', { class: 'fb-body' });
      // tree
      var tree = el('ul', { class: 'fb-tree', role: 'tree', 'aria-label': t('fb.folders') });
      function treeNode(path, depth) {
        var kids = fb.data.folders.filter(function (d) { return parentPath(d) === path; });
        var li = el('li', { role: 'treeitem', 'aria-expanded': kids.length ? String(!!fb.open[path] || !path) : null });
        var row = el('div', { class: 'tree-row' + (path === fb.cwd ? ' current' : ''), style: 'padding-left:' + (depth * 14 + 4) + 'px' });
        var caret = el('button', { type: 'button', class: 'tree-caret', 'aria-label': t('fb.toggle'), text: kids.length ? ((fb.open[path] || !path) ? '\u25BE' : '\u25B8') : '' });
        if (kids.length && path) caret.addEventListener('click', function () { fb.open[path] = !fb.open[path]; render(); });
        else caret.disabled = true;
        var label = el('button', { type: 'button', class: 'tree-label', text: path ? baseName(path) : scopeLabel(scope()), title: path || scopeLabel(scope()), onclick: function () { go(path); } });
        row.appendChild(caret); row.appendChild(label);
        if (path) dragSource(row, { kind: 'folder', path: path });
        dropTarget(row, path);
        li.appendChild(row);
        if (kids.length && (fb.open[path] || !path)) {
          var ul = el('ul', { role: 'group' });
          kids.forEach(function (k) { ul.appendChild(treeNode(k, depth + 1)); });
          li.appendChild(ul);
        }
        return li;
      }
      tree.appendChild(treeNode('', 0));
      body.appendChild(tree);
      // listing of the current folder
      var list = el('div', { class: 'fb-list' });
      dropTarget(list, fb.cwd);
      var ul = el('ul', { class: 'item-list fb-items' });
      var dirs = fb.data.folders.filter(function (d) { return parentPath(d) === fb.cwd; });
      var files = fb.data.files.filter(function (f) { return f.path === fb.cwd; });
      if (fb.cwd) {
        var up = el('li', { class: 'item fb-row fb-up' }, [el('button', { type: 'button', class: 'fb-name', text: '\u2191 ' + t('fb.up'), onclick: function () { go(parentPath(fb.cwd)); } })]);
        dropTarget(up, parentPath(fb.cwd)); ul.appendChild(up);
      }
      dirs.forEach(function (d) {
        var n = fb.data.files.filter(function (f) { return within(f.path, d); }).length;
        var li = el('li', { class: 'item fb-row folder' }, [
          el('button', { type: 'button', class: 'fb-name', onclick: function () { go(d); } }, [el('span', { class: 'fb-icon folder', 'aria-hidden': 'true' }), el('span', { class: 'fb-label', text: baseName(d) })]),
          el('span', { class: 'muted small fb-meta', text: t('fb.items', { n: n }) }),
          iconBtn(t('fb.download_zip'), '\u2B07', function () { downloadUrl(zipUrl(scope(), d)); }),
          iconBtn(t('common.rename'), '\u270E', function () { renameFolder(d); }),
          iconBtn(t('fb.move'), '\u21C4', function () { moveDialog({ kind: 'folder', path: d }); }),
          iconBtn(t('common.delete'), '\u2715', function () { deleteFolder(d); }, 'danger-text')
        ]);
        li.setAttribute('data-folder', d);
        dragSource(li, { kind: 'folder', path: d }); dropTarget(li, d);
        ul.appendChild(li);
      });
      files.forEach(function (f) {
        var info = t('files.status_' + f.status) + ' \u00b7 ' + fmtSize(f.size) + ' \u00b7 ' + fmtDate(f.updated_at || f.created_at);
        var li = el('li', { class: 'item fb-row file' + (f.status === 'processing' ? ' processing' : '') }, [
          el('div', { class: 'fb-name static' }, [el('span', { class: 'fb-icon file', 'aria-hidden': 'true' }),
            el('span', { class: 'fb-label', text: f.filename, title: t('files.chunks', { n: f.chunks, e: f.embedded }) })]),
          el('span', { class: 'muted small fb-meta', text: info }),
          iconBtn(t('files.download'), '\u2B07', function () { downloadUrl('/api/files/' + f.id + '/content'); }),
          iconBtn(t('common.rename'), '\u270E', function () { renameFile(f); }),
          iconBtn(t('fb.move'), '\u21C4', function () { moveDialog({ kind: 'file', file: f }); }),
          iconBtn(t('common.delete'), '\u2715', function () { deleteFile(f); }, 'danger-text')
        ]);
        li.setAttribute('data-file', f.id);
        dragSource(li, { kind: 'file', id: f.id });
        ul.appendChild(li);
      });
      list.appendChild(ul);
      if (!dirs.length && !files.length) list.appendChild(el('p', { class: 'muted small fb-empty', text: t(fb.cwd ? 'fb.empty_folder' : 'fb.empty_scope') }));
      list.appendChild(el('p', { class: 'muted small fb-hint', text: t('fb.drop_hint') }));
      body.appendChild(list);
      root.appendChild(body);
      root.appendChild(status);
      root.appendChild(fileInput); root.appendChild(dirInput);
    }
    fb.api = { load: load, go: go, visible: function () { return root.offsetParent !== null; }, state: fb, render: render,
      reset: function () { fb.cwd = ''; fb.open = {}; } };
    browsers.push(fb.api);
    return fb.api;
  }

  // Settings > Files: one browser, scope chosen above it
  var settingsBrowser = null;
  async function renderFiles() {
    var enabled = state.status && state.status.storage;
    show($('files-disabled'), !enabled);
    $('files-hint').textContent = t('files.hint', { mb: state.status ? state.status.max_upload_mb : '' });
    var sel = $('files-scope');
    var prev = sel.value || state.filesScope || 'global';
    await loadProjects();
    sel.textContent = '';
    sel.appendChild(el('option', { value: 'global', text: t('files.scope_global') }));
    state.projects.forEach(function (p) { sel.appendChild(el('option', { value: p.id, text: t('files.scope_project', { name: p.name }) })); });
    sel.value = projectById(prev) || prev === 'global' ? prev : 'global';
    state.filesScope = sel.value;
    if (!settingsBrowser) settingsBrowser = createFileBrowser($('files-browser'), function () { return $('files-scope').value; });
    await settingsBrowser.load();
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
  var projectPermGetter = null;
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
    try { await loadCatalog(); } catch (e) { fail(e); return; }
    projectPermGetter = buildPermEditor($('pj-perm-box'), p ? p.tool_permissions : {}, true);
    $('pj-unattended').value = (p && p.unattended_approval) || 'allow';
    $('pj-perm-details').open = false;
    await Promise.all([renderProjectFiles(p), renderProjectTasks(p), renderCapacity(p)]);
    $('project-dialog').showModal();
    $('pj-name').focus();
  }
  function syncSkillMode() {
    var custom = $('pj-skills-custom').checked;
    $('pj-skill-list').classList.toggle('disabled', !custom);
    $('pj-skill-list').querySelectorAll('input').forEach(function (x) { x.disabled = !custom; });
  }
  var projectBrowser = null;
  async function renderProjectFiles(p) {
    var storage = state.status && state.status.storage;
    $('pj-files-hint').textContent = !storage ? t('err.storage.not_configured') : (p ? t('projects.files_hint') : t('projects.files_after_create'));
    show($('pj-files-browser'), !!p && !!storage);
    if (!p || !storage) return;
    if (!projectBrowser) projectBrowser = createFileBrowser($('pj-files-browser'), function () { return $('pj-id').value || 'global'; });
    projectBrowser.reset();
    await projectBrowser.load();
  }
  async function submitProject(ev) {
    ev.preventDefault();
    if (!ev.submitter || ev.submitter.value !== 'save') { $('project-dialog').close(); return; }
    var id = $('pj-id').value;
    var skillIds = [];
    $('pj-skill-list').querySelectorAll('input[data-skill]').forEach(function (cb) { if (cb.checked) skillIds.push(cb.getAttribute('data-skill')); });
    var body = {
      name: $('pj-name').value.trim(), instructions: $('pj-instructions').value, model: $('pj-model').value,
      use_global_files: $('pj-global').checked, skill_mode: $('pj-skills-custom').checked ? 'custom' : 'inherit', skill_ids: skillIds,
      tool_permissions: projectPermGetter ? projectPermGetter() : {}, unattended_approval: $('pj-unattended').value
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

  // ------------------------------------------------------------------ task list (todo_write)
  function renderTodos() {
    var bar = $('todo-bar');
    var items = (state.conv && state.conv.todos) || [];
    bar.textContent = '';
    show(bar, items.length > 0);
    if (!items.length) return;
    var done = items.filter(function (i) { return i.status === 'done'; }).length;
    var det = el('details', { class: 'todo-details' });
    if (state.todoOpen) det.open = true;
    det.addEventListener('toggle', function () { state.todoOpen = det.open; });
    det.appendChild(el('summary', { text: t('todos.title', { done: done, total: items.length }) }));
    var ul = el('ul', { class: 'todo-list' });
    items.forEach(function (i) {
      ul.appendChild(el('li', { class: 'todo ' + i.status }, [
        el('span', { class: 'todo-mark', title: t('todos.status_' + i.status), 'aria-label': t('todos.status_' + i.status), text: i.status === 'done' ? '\u2713' : (i.status === 'in_progress' ? '\u25B6' : '\u25CB') }),
        el('span', { text: i.content })
      ]));
    });
    det.appendChild(ul);
    bar.appendChild(det);
  }
  function filesChanged() {
    browsers.forEach(function (b) { if (b.visible() && !b.state.busy) b.load().catch(fail); });
  }

  // ------------------------------------------------------------------ theme
  var THEMES = ['system', 'light', 'dark'];
  function themePref() { return window.LanternkeepTheme ? window.LanternkeepTheme.get() : THEMES[0]; }
  function renderThemeButton() {
    var b = $('theme-btn');
    var p = themePref();
    b.textContent = p === THEMES[1] ? '\u2600' : (p === THEMES[2] ? '\u263E' : '\u25D0');
    var label = t('theme.toggle', { mode: t('theme.' + p) });
    b.title = label; b.setAttribute('aria-label', label);
    if ($('s-theme')) $('s-theme').value = p;
  }
  function setTheme(p, save) {
    if (window.LanternkeepTheme) window.LanternkeepTheme.set(p);
    renderThemeButton();
    if (save) api('PATCH', '/api/settings', { ui_theme: p }).then(function (s) { state.settings = s; }).catch(function () { /* offline: kept locally */ });
  }
  function cycleTheme() { setTheme(THEMES[(THEMES.indexOf(themePref()) + 1) % THEMES.length], true); }

  // ------------------------------------------------------------------ tool permissions
  var catalog = null;
  var GROUPS = ['files', 'web', 'code', 'utility', 'memory', 'skills'];
  async function loadCatalog() { catalog = await api('GET', '/api/tools'); return catalog; }
  function emptyPerm(p) {
    p = p || {};
    return { tools: Object.assign({}, p.tools || {}), mcp_servers: Object.assign({}, p.mcp_servers || {}),
      mcp_tools: JSON.parse(JSON.stringify(p.mcp_tools || {})) };
  }
  function modeName(mode) { return t('perm.mode_' + mode); }
  function permSelect(options, selected, label, onChange) {
    var sel = el('select', { class: 'perm-select' });
    options.forEach(function (o) {
      var opt = el('option', { value: o, text: label(o) });
      if (o === selected) opt.selected = true;
      sel.appendChild(opt);
    });
    sel.addEventListener('change', function () { onChange(sel.value); });
    return sel;
  }
  // Built-in tools show a short localized description; the model-facing one is the fallback.
  function toolDesc(tl) { var k = 'tooldesc.' + tl.name, v = t(k); return v === k ? (tl.description || '') : v; }
  // project=true: every select has "inherit" first; global: built-ins start at their default, MCP servers at "ask".
  function buildPermEditor(box, permIn, project) {
    var perm = emptyPerm(permIn);
    var glob = (catalog && catalog.permissions) || {};
    box.textContent = '';
    GROUPS.forEach(function (g) {
      var tools = catalog.builtin.filter(function (x) { return x.group === g; });
      if (!tools.length) return;
      box.appendChild(el('h4', { class: 'perm-group', text: t('perm.group_' + g) }));
      tools.forEach(function (tl) {
        var globalMode = (glob.tools || {})[tl.name] || tl.default;
        var opts = project ? ['inherit'].concat(tl.modes) : tl.modes;
        var cur = project ? (perm.tools[tl.name] || 'inherit') : (perm.tools[tl.name] || tl.default);
        var sel = permSelect(opts, cur, function (o) {
          if (o === 'inherit') return t('perm.inherit', { mode: modeName(globalMode) });
          return o === tl.default && !project ? t('perm.default_mark', { mode: modeName(o) }) : modeName(o);
        }, function (v) {
          if (v === 'inherit' || (!project && v === tl.default)) delete perm.tools[tl.name]; else perm.tools[tl.name] = v;
        });
        sel.setAttribute('aria-label', tl.name);
        var info = el('div', { class: 'grow' }, [el('code', { class: 'tool-name', text: tl.name }), el('div', { class: 'muted small tool-desc', text: toolDesc(tl) })]);
        if (tl.modes.indexOf('auto') >= 0) info.appendChild(el('div', { class: 'small perm-hint', text: t('perm.auto_hint_' + tl.name) }));
        if (tl.unavailable) info.appendChild(el('div', { class: 'small warn-text', text: t('perm.unavailable_' + tl.unavailable) }));
        box.appendChild(el('div', { class: 'perm-row' }, [info, sel]));
      });
    });
    box.appendChild(el('h4', { class: 'perm-group', text: t('perm.group_mcp') }));
    if (!catalog.mcp.length) box.appendChild(el('p', { class: 'muted small', text: t('perm.no_mcp') }));
    catalog.mcp.forEach(function (srv) {
      var card = el('div', { class: 'card perm-server' });
      var gServer = (glob.mcp_servers || {})[srv.id] || 'ask';
      var sOpts = project ? ['inherit', 'allow', 'ask', 'off'] : ['allow', 'ask', 'off'];
      var sCur = project ? (perm.mcp_servers[srv.id] || 'inherit') : (perm.mcp_servers[srv.id] || 'ask');
      var sSel = permSelect(sOpts, sCur, function (o) {
        if (o === 'inherit') return t('perm.inherit', { mode: modeName(gServer) });
        return o === 'ask' && !project ? t('perm.default_mark', { mode: modeName(o) }) : modeName(o);
      }, function (v) {
        if (v === 'inherit' || (!project && v === 'ask')) delete perm.mcp_servers[srv.id]; else perm.mcp_servers[srv.id] = v;
      });
      sSel.setAttribute('aria-label', srv.name);
      card.appendChild(el('div', { class: 'perm-row head' }, [
        el('div', { class: 'grow' }, [el('strong', { text: srv.name }), srv.enabled ? null : el('span', { class: 'badge', text: t('perm.server_disabled') }),
          el('div', { class: 'muted small', text: t('perm.server_default') })]),
        sSel
      ]));
      if (!srv.tools.length) card.appendChild(el('p', { class: 'muted small', text: t('perm.server_no_tools') }));
      srv.tools.forEach(function (tl) {
        var cur = ((perm.mcp_tools[srv.id] || {})[tl.name]) || 'inherit';
        var sel = permSelect(['inherit', 'allow', 'ask', 'off'], cur, function (o) {
          return o === 'inherit' ? t('perm.inherit_server') : modeName(o);
        }, function (v) {
          var m = perm.mcp_tools[srv.id] = perm.mcp_tools[srv.id] || {};
          if (v === 'inherit') delete m[tl.name]; else m[tl.name] = v;
          if (!Object.keys(m).length) delete perm.mcp_tools[srv.id];
        });
        sel.setAttribute('aria-label', tl.exposed);
        card.appendChild(el('div', { class: 'perm-row' }, [
          el('div', { class: 'grow' }, [el('code', { class: 'tool-name', text: tl.exposed }), el('div', { class: 'muted small tool-desc', text: tl.description })]),
          sel
        ]));
      });
      box.appendChild(card);
    });
    return function () { return perm; };
  }
  var globalPermGetter = null;
  async function renderTools() {
    await Promise.all([loadCatalog(), loadSettings()]);
    globalPermGetter = buildPermEditor($('perm-global'), catalog.permissions, false);
    $('s-unattended').value = catalog.unattended_approval || 'allow';
    $('s-py-timeout').value = state.settings.run_python_timeout;
    $('s-py-mem').value = state.settings.run_python_memory_mb;
  }
  async function saveTools() {
    try {
      state.settings = await api('PATCH', '/api/settings', {
        tool_permissions: globalPermGetter ? globalPermGetter() : {}, unattended_approval: $('s-unattended').value,
        run_python_timeout: parseInt($('s-py-timeout').value || '30', 10), run_python_memory_mb: parseInt($('s-py-mem').value || '256', 10)
      });
      toast(t('common.saved'), 'ok');
      await renderTools();
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ scheduled tasks
  var TASK_TYPES = ['interval', 'daily', 'cron'];
  function localTz() { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch (e) { return 'UTC'; } }
  function describeSchedule(tk) {
    var sc = tk.schedule || {};
    if (sc.type === 'interval') return t('tasks.every_minutes', { n: sc.minutes });
    if (sc.type === 'daily') return t('tasks.daily_at', { time: sc.time, tz: tk.timezone });
    return t('tasks.cron_desc', { expr: sc.expr, tz: tk.timezone });
  }
  function taskPolicyText(tk) {
    var pol = tk.approval_policy && tk.approval_policy !== 'inherit' ? tk.approval_policy : null;
    if (!pol) { var p = projectById(tk.project_id); pol = p ? p.unattended_approval : (state.settings && state.settings.unattended_approval); }
    return t('tasks.policy_short_' + (pol || 'allow')) + (tk.approval_policy && tk.approval_policy !== 'inherit' ? '' : ' ' + t('tasks.policy_inherited'));
  }
  function taskStatus(st) { return st ? t('tasks.status_' + st) : t('tasks.never_run'); }
  async function renderTasks() {
    await Promise.all([loadProjects(), loadModels(), loadSettings()]);
    var filter = $('task-filter');
    var prev = filter.value || state.taskFilter || '';
    filter.textContent = '';
    filter.appendChild(el('option', { value: '', text: t('tasks.filter_all') }));
    state.projects.forEach(function (p) { var o = el('option', { value: p.id, text: p.name }); if (p.id === prev) o.selected = true; filter.appendChild(o); });
    state.taskFilter = filter.value;
    var list = await api('GET', '/api/tasks' + (filter.value ? '?project=' + encodeURIComponent(filter.value) : ''));
    var box = $('task-list'); box.textContent = '';
    if (!list.length) box.appendChild(el('p', { class: 'muted small', text: t('tasks.empty') }));
    list.forEach(function (tk) {
      var p = projectById(tk.project_id);
      var card = el('div', { class: 'card task-card' + (tk.enabled ? '' : ' off') });
      var toggle = el('input', { type: 'checkbox' }); toggle.checked = tk.enabled;
      toggle.addEventListener('change', async function () {
        try { await api('PATCH', '/api/tasks/' + tk.id, { enabled: toggle.checked }); renderTasks(); } catch (e) { fail(e); toggle.checked = !toggle.checked; }
      });
      card.appendChild(el('div', { class: 'card-head' }, [
        el('span', { class: 'row tight' }, [el('strong', { text: tk.name }), el('span', { class: 'badge', text: p ? p.name : t('tasks.no_project') })]),
        el('label', { class: 'check small' }, [toggle, el('span', { text: t('tasks.enabled') })])
      ]));
      card.appendChild(el('div', { class: 'small' }, [document.createTextNode(describeSchedule(tk) + ' \u00b7 ' + taskPolicyText(tk))]));
      card.appendChild(el('div', { class: 'muted small' }, [document.createTextNode(
        t('tasks.next_run', { time: tk.next_run_at && tk.enabled ? fmtDate(tk.next_run_at) : t('tasks.none') }) + ' \u00b7 ' +
        t('tasks.last_status', { status: taskStatus(tk.last_status) }) + (tk.last_run_at ? ' \u00b7 ' + fmtDate(tk.last_run_at) : ''))]));
      if (tk.last_error) card.appendChild(el('div', { class: 'error small', text: t('err.' + tk.last_error) }));
      var hist = el('details', { class: 'task-history' }, [el('summary', { text: t('tasks.history') })]);
      hist.addEventListener('toggle', async function () {
        if (!hist.open || hist.getAttribute('data-loaded')) return;
        hist.setAttribute('data-loaded', '1');
        try {
          var runs = await api('GET', '/api/tasks/' + tk.id + '/runs');
          if (!runs.length) hist.appendChild(el('div', { class: 'muted small', text: t('tasks.no_runs') }));
          runs.forEach(function (r) {
            hist.appendChild(el('div', { class: 'small run-row' }, [
              el('span', { class: 'run-status ' + r.status, text: taskStatus(r.status) }),
              document.createTextNode(' \u00b7 ' + fmtDate(r.started_at) + ' \u00b7 ' + t('tasks.trigger_' + r.trigger) + (r.error ? ' \u00b7 ' + t('err.' + r.error) : ''))
            ]));
          });
        } catch (e) { fail(e); }
      });
      card.appendChild(hist);
      var row = el('div', { class: 'actions left' });
      row.appendChild(el('button', { class: 'primary small', text: t('tasks.run_now'), onclick: async function () {
        try { await api('POST', '/api/tasks/' + tk.id + '/run'); toast(t('tasks.started'), 'ok'); await loadConvs(); renderTasks(); } catch (e) { fail(e); }
      } }));
      if (tk.conversation_id) row.appendChild(el('button', { class: 'ghost small', text: t('tasks.open_chat'), onclick: function () { $('settings-dialog').close(); openConversation(tk.conversation_id); } }));
      row.appendChild(el('button', { class: 'ghost small', text: t('common.edit'), onclick: function () { editTask(tk); } }));
      row.appendChild(el('button', { class: 'danger small', text: t('common.delete'), onclick: async function () {
        if (!confirm(t('tasks.delete_confirm', { name: tk.name }))) return;
        try { await api('DELETE', '/api/tasks/' + tk.id); renderTasks(); } catch (e) { fail(e); }
      } }));
      card.appendChild(row);
      box.appendChild(card);
    });
    fillTaskFormSelects();
  }
  function fillTaskFormSelects() {
    var keepP = $('tk-project').value || state.taskFilter || '';
    projectOptions($('tk-project'), keepP, 'tasks.no_project');
    modelOptions($('tk-model'), $('tk-model').value, 'tasks.model_default', 'chat');
    if (!$('tk-tz').value) $('tk-tz').value = localTz();
    syncTaskType();
  }
  function syncTaskType() {
    var tp = $('tk-type').value;
    document.querySelectorAll('.tk-field').forEach(function (f) { show(f, f.getAttribute('data-for') === tp); });
  }
  function resetTaskForm() {
    $('task-form').reset(); $('tk-id').value = ''; $('tk-tz').value = localTz(); $('tk-enabled').checked = true;
    $('tk-heading').textContent = t('tasks.add'); show($('tk-cancel'), false); fillTaskFormSelects();
  }
  function editTask(tk) {
    $('tk-id').value = tk.id; $('tk-name').value = tk.name; $('tk-prompt').value = tk.prompt;
    projectOptions($('tk-project'), tk.project_id || '', 'tasks.no_project');
    modelOptions($('tk-model'), tk.model || '', 'tasks.model_default', 'chat');
    var sc = tk.schedule || {};
    $('tk-type').value = sc.type || TASK_TYPES[0];
    $('tk-minutes').value = sc.minutes || 60; $('tk-time').value = sc.time || ''; $('tk-cron').value = sc.expr || '';
    $('tk-tz').value = tk.timezone || 'UTC'; $('tk-enabled').checked = tk.enabled; $('tk-policy').value = tk.approval_policy || 'inherit';
    $('tk-heading').textContent = t('tasks.edit'); show($('tk-cancel'), true); syncTaskType();
    $('tk-name').focus();
  }
  async function submitTask(ev) {
    ev.preventDefault();
    var tp = $('tk-type').value;
    var sched = { type: tp };
    if (tp === TASK_TYPES[0]) sched.minutes = parseInt($('tk-minutes').value || '0', 10);
    else if (tp === TASK_TYPES[1]) sched.time = $('tk-time').value;
    else sched.expr = $('tk-cron').value.trim();
    var body = { name: $('tk-name').value.trim(), prompt: $('tk-prompt').value, project_id: $('tk-project').value || null,
      schedule: sched, timezone: $('tk-tz').value.trim() || 'UTC', model: $('tk-model').value, enabled: $('tk-enabled').checked,
      approval_policy: $('tk-policy').value || 'inherit' };
    var id = $('tk-id').value;
    try {
      if (id) await api('PATCH', '/api/tasks/' + id, body); else await api('POST', '/api/tasks', body);
      toast(t('common.saved'), 'ok'); resetTaskForm(); renderTasks();
    } catch (e) { fail(e); }
  }
  async function renderProjectTasks(p) {
    var ul = $('pj-task-list'); ul.textContent = '';
    if (!p) { ul.appendChild(el('li', { class: 'muted small', text: t('projects.tasks_after_create') })); return; }
    var list = await api('GET', '/api/tasks?project=' + encodeURIComponent(p.id));
    if (!list.length) ul.appendChild(el('li', { class: 'muted small', text: t('tasks.empty') }));
    list.forEach(function (tk) {
      ul.appendChild(el('li', { class: 'item' }, [
        el('div', { class: 'grow' }, [el('span', { text: tk.name }), el('span', { class: 'muted small', text: ' \u00b7 ' + describeSchedule(tk) + ' \u00b7 ' + taskStatus(tk.last_status) })])
      ]));
    });
  }
  function manageProjectTasks() {
    state.taskFilter = $('pj-id').value || '';
    $('task-filter').value = state.taskFilter;
    $('project-dialog').close();
    openSettings('tasks');
  }

  // ------------------------------------------------------------------ wiring
  // ------------------------------------------------------------------ v5: versions, usage, reasoning, undo
  function versionOf(m) {
    if (m.role !== 'user' || !state.conv || !state.conv.versions) return null;
    return state.conv.versions[String(m.id)] || null;
  }
  function versionSwitcher(m, ver, busy) {
    var prev = el('button', { type: 'button', class: 'icon-btn small ver-btn', text: '\u2039', title: t('versions.prev'), 'aria-label': t('versions.prev'),
      onclick: function () { switchVersion(m, ver.i - 1); } });
    var next = el('button', { type: 'button', class: 'icon-btn small ver-btn', text: '\u203A', title: t('versions.next'), 'aria-label': t('versions.next'),
      onclick: function () { switchVersion(m, ver.i + 1); } });
    prev.disabled = busy || ver.i <= 1; next.disabled = busy || ver.i >= ver.n;
    return el('span', { class: 'ver-switch', role: 'group', 'aria-label': t('versions.label') }, [prev,
      el('span', { class: 'ver-label', text: t('versions.of', { i: ver.i, n: ver.n }) }), next]);
  }
  async function switchVersion(m, index) {
    if (!state.conv || busyNow()) return;
    try {
      state.conv = await api('POST', '/api/conversations/' + state.conv.id + '/versions', { message_id: m.id, index: index });
      renderConversation();
    } catch (e) { fail(e); }
  }
  function turnChanges(m) {
    if (m.role !== 'assistant' || !state.conv || !(state.conv.changes || []).length) return null;
    var u = userBefore(m);
    if (!u) return null;
    return state.conv.changes.find(function (c) { return c.user_message_id === u.id; }) || null;
  }
  // the last assistant message of its turn (before the next user message)
  function lastOfTurn(m) {
    if (m.role !== 'assistant') return false;
    var msgs = state.conv.messages, idx = msgs.indexOf(m);
    for (var i = idx + 1; i < msgs.length; i++) {
      if (msgs[i].role === 'assistant') return false;
      if (msgs[i].role === 'user') return true;
    }
    return true;
  }
  function undoButton(m, ch) {
    if (ch.undone) return el('span', { class: 'msg-meta undone', text: t('undo.done', { n: ch.count }) });
    var b = el('button', { type: 'button', class: 'ghost small undo-btn', text: t('undo.button', { n: ch.count }), title: t('undo.hint'),
      onclick: function () { undoTurn(m, ch); } });
    if (busyNow()) b.disabled = true;
    return b;
  }
  async function undoTurn(m, ch) {
    var u = userBefore(m);
    if (!u || !state.conv) return;
    if (!confirm(t('undo.confirm', { n: ch.count }))) return;
    try {
      var r = await api('POST', '/api/conversations/' + state.conv.id + '/turns/' + u.id + '/undo');
      toast(r.skipped.length ? t('undo.partial', { n: r.reverted.length, k: r.skipped.length }) : t('undo.ok', { n: r.reverted.length }),
        r.skipped.length ? 'error' : 'ok');
      filesChanged();
      await reloadConversation();
    } catch (e) { fail(e); }
  }
  function currency() { return (state.settings && state.settings.price_currency) || 'USD'; }
  function fmtTokens(n) {
    n = n || 0;
    if (n < 1000) return String(n);
    if (n < 1000000) return (n / 1000).toFixed(n < 10000 ? 1 : 0) + 'k';
    return (n / 1000000).toFixed(2) + 'M';
  }
  function fmtCost(c) { return (c < 0.01 ? c.toFixed(4) : c.toFixed(2)) + ' ' + currency(); }
  function usageLabel(meta) {
    var u = meta && meta.usage;
    if (!u) return null;
    var est = !!meta.usage_estimated;
    var text = t(est ? 'usage.tokens_est' : 'usage.tokens', { n: fmtTokens(u.total_tokens) });
    if (typeof meta.cost === 'number') text += ' \u00b7 ' + (est ? '\u2248' : '') + fmtCost(meta.cost);
    var title = t('usage.detail', { input: u.prompt_tokens || 0, output: u.completion_tokens || 0 });
    if (u.cached_tokens) title += '\n' + t('usage.cached', { n: u.cached_tokens });
    if (u.reasoning_tokens) title += '\n' + t('usage.reasoning', { n: u.reasoning_tokens });
    if (est) title += '\n' + t('usage.estimated');
    if (typeof meta.cost !== 'number') title += '\n' + t('usage.no_price');
    return { text: text, title: title };
  }
  function renderUsageTotal() {
    var node = $('usage-total');
    var u = state.conv && state.conv.usage;
    if (!u || !u.replies) { show(node, false); return; }
    show(node, true);
    var text = t(u.estimated ? 'usage.chat_total_est' : 'usage.chat_total', { n: fmtTokens(u.total_tokens) });
    if (typeof u.cost === 'number') text += ' \u00b7 ' + (u.estimated ? '\u2248' : '') + fmtCost(u.cost);
    node.textContent = text;
    node.title = t('usage.chat_total_title', { replies: u.replies, input: u.prompt_tokens, output: u.completion_tokens }) +
      (u.estimated ? '\n' + t('usage.estimated') : '');
  }
  function reasoningBlock(m) {
    var meta = m.meta || {};
    if (!meta.reasoning) return null;
    state.reasonOpen = state.reasonOpen || {};
    var live = m.status === 'streaming' && !m.content;
    var d = el('details', { class: 'reasoning' + (live ? ' live' : '') });
    if (live || state.reasonOpen[m.id]) d.open = true;
    d.addEventListener('toggle', function () { if (m.status !== 'streaming') state.reasonOpen[m.id] = d.open; });
    var label = live ? t('reasoning.thinking') : (meta.reasoning_ms ? t('reasoning.thought_for', { s: (meta.reasoning_ms / 1000).toFixed(1) }) : t('reasoning.title'));
    d.appendChild(el('summary', { class: 'reasoning-sum', text: label }));
    d.appendChild(el('div', { class: 'reasoning-text', text: meta.reasoning }));
    return d;
  }
  var reasonQueue = {}, reasonFrame = 0;
  function updateReasoning(m) {
    reasonQueue[m.id] = true;
    if (reasonFrame) return;
    reasonFrame = requestAnimationFrame(function () {
      reasonFrame = 0;
      var ids = Object.keys(reasonQueue); reasonQueue = {};
      ids.forEach(function (id) {
        var msg = findMessage(+id);
        if (!msg) return;
        var node = $('messages').querySelector('.msg[data-id="' + msg.id + '"]');
        var box = node && node.querySelector(':scope > .reasoning .reasoning-text');
        if (box) box.textContent = msg.meta.reasoning;
        else if (node) rerenderMessage(msg);
      });
      scrollBottom(false);
    });
  }
  function renderSummary(m, wrap) {
    var meta = m.meta || {};
    var d = el('details', { class: 'summary-card' });
    var us = usageLabel(meta);
    d.appendChild(el('summary', { text: t(meta.auto ? 'compact.summary_auto' : 'compact.summary_manual') + (us ? ' \u00b7 ' + us.text : '') }));
    var body = el('div', { class: 'md summary-body' });
    body.innerHTML = renderMarkdown(m.content || '');
    d.appendChild(body);
    wrap.appendChild(d);
    return wrap;
  }

  // ------------------------------------------------------------------ v5: Plan / Build mode, compaction
  function currentMode() { return state.conv ? (state.conv.mode || 'build') : (state.pendingMode || 'build'); }
  function renderMode() {
    var mode = currentMode();
    ['build', 'plan'].forEach(function (k) {
      var b = $('mode-' + k);
      b.classList.toggle('active', mode === k);
      b.setAttribute('aria-pressed', mode === k ? 'true' : 'false');
    });
    var c = $('composer');
    c.classList.toggle('plan-mode', mode === 'plan');
    c.setAttribute('data-mode-label', mode === 'plan' ? t('mode.plan_composer') : '');
  }
  async function setMode(mode) {
    if (mode !== 'plan' && mode !== 'build') return;
    if (!state.conv) { state.pendingMode = mode; renderMode(); toast(t('mode.switched_' + mode), 'info'); return; }
    if (state.conv.mode === mode) { renderMode(); return; }
    try {
      var r = await api('PATCH', '/api/conversations/' + state.conv.id, { mode: mode });
      state.conv.mode = r.mode;
      renderMode();
      toast(t('mode.switched_' + mode), 'info');
    } catch (e) { fail(e); }
  }
  async function compactNow() {
    if (!state.conv || !state.conv.messages.length) { toast(t('chat.send_first'), 'info'); return; }
    if (busyNow()) { toast(t('err.chat.busy'), 'error'); return; }
    var b = $('banner');
    b.textContent = t('compact.running'); b.className = 'banner';
    try {
      await api('POST', '/api/conversations/' + state.conv.id + '/compact');
      b.className = 'banner hidden';
      toast(t('compact.done'), 'ok');
      await reloadConversation();
      scrollBottom(true);
    } catch (e) { b.className = 'banner hidden'; fail(e); }
  }

  // ------------------------------------------------------------------ v5: message search
  function openSearch() {
    var d = $('search-dialog');
    if (!d.open) d.showModal();
    var i = $('msg-search-input');
    i.focus(); i.select();
    if (i.value.trim()) runSearch();
  }
  var searchSeq = 0;
  async function runSearch() {
    var q = $('msg-search-input').value.trim();
    var list = $('msg-search-results'), status = $('msg-search-status');
    var seq = ++searchSeq;
    if (!q) { list.textContent = ''; status.textContent = ''; return; }
    status.textContent = t('search.searching');
    var hits;
    try { hits = await api('GET', '/api/search/messages?q=' + encodeURIComponent(q)); } catch (e) { fail(e); return; }
    if (seq !== searchSeq) return;
    list.textContent = '';
    status.textContent = hits.length ? t('search.count', { n: hits.length }) : t('search.none');
    var terms = q.split(/\s+/).filter(Boolean);
    hits.forEach(function (h) {
      var snip = el('div', { class: 'hit-snippet' });
      highlight(snip, h.snippet || '', terms);
      var btn = el('button', { type: 'button', class: 'search-hit', onclick: function () { $('search-dialog').close(); jumpToMessage(h.conversation_id, h.message_id); } }, [
        el('div', { class: 'hit-head' }, [el('strong', { text: h.title || t('chat.untitled') }),
          el('span', { class: 'muted small', text: t('search.role_' + h.role) + ' \u00b7 ' + fmtDate(h.created_at) })]),
        snip]);
      list.appendChild(el('li', {}, [btn]));
    });
  }
  function highlight(node, text, terms) {
    var esc = terms.map(function (x) { return x.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); });
    if (!esc.length) { node.textContent = text; return; }
    var re = new RegExp('(' + esc.join('|') + ')', 'ig');
    var last = 0, mm;
    while ((mm = re.exec(text))) {
      if (mm.index > last) node.appendChild(document.createTextNode(text.slice(last, mm.index)));
      node.appendChild(el('mark', { text: mm[0] }));
      last = mm.index + mm[0].length;
      if (!mm[0].length) re.lastIndex++;
    }
    if (last < text.length) node.appendChild(document.createTextNode(text.slice(last)));
  }
  async function jumpToMessage(cid, mid) {
    if (!state.conv || state.conv.id !== cid) await openConversation(cid);
    closeSidebar();
    if (!state.conv) return;
    var idx = state.conv.messages.findIndex(function (m) { return m.id === mid; });
    if (idx < 0) { toast(t('search.not_found'), 'error'); return; }
    if (idx < (state.renderFrom || 0)) { state.renderFrom = Math.max(0, idx - 20); renderConversation(true); }
    var box = $('messages');
    var node = box.querySelector('.msg[data-id="' + mid + '"]');
    if (!node) return;
    scrollState.restoring = true;
    node.scrollIntoView({ block: 'center' });
    scrollState.pinned = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    scrollState.lastTop = box.scrollTop;
    scrollState.restoring = false;
    node.classList.add('flash');
    setTimeout(function () { node.classList.remove('flash'); }, 2500);
  }

  // ------------------------------------------------------------------ v5: slash commands
  var SLASH = [
    { cmd: 'compact', key: 'slash.compact' }, { cmd: 'plan', key: 'slash.plan' }, { cmd: 'build', key: 'slash.build' },
    { cmd: 'new', key: 'slash.new' }, { cmd: 'export', key: 'slash.export', arg: true }, { cmd: 'model', key: 'slash.model', arg: true }
  ];
  var slash = { items: [], idx: 0 };
  function templates() { return (state.settings && state.settings.prompt_templates) || []; }
  function slashItems(value) {
    if (value.charAt(0) !== '/' || value.indexOf('\n') >= 0) return null;
    var mm = value.match(/^\/(model|export)\s+(.*)$/i);
    if (mm && mm[1].toLowerCase() === 'model') {
      var q = mm[2].trim().toLowerCase();
      var items = [{ name: '/model default', desc: t('slash.model_default'), line: '/model default' }];
      state.models.filter(function (m) { return (m.tags || []).indexOf('chat') >= 0; }).forEach(function (m) {
        if (!q || m.model.toLowerCase().indexOf(q) >= 0 || m.provider.toLowerCase().indexOf(q) >= 0)
          items.push({ name: m.model, desc: m.provider + ((m.tags || []).indexOf('vision') >= 0 ? ' \u00b7 ' + t('vision.badge') : ''), line: '/model ' + m.ref });
      });
      return items.slice(0, 30);
    }
    if (mm) return ['md', 'json'].map(function (f) { return { name: '/export ' + f, desc: t('chat.export_' + f), line: '/export ' + f }; });
    if (/\s/.test(value)) return null;
    var pre = value.slice(1).toLowerCase();
    var out = SLASH.filter(function (c) { return c.cmd.indexOf(pre) === 0; }).map(function (c) {
      return { name: '/' + c.cmd, desc: t(c.key), line: '/' + c.cmd, fill: c.arg ? '/' + c.cmd + ' ' : null };
    });
    templates().forEach(function (tp) {
      if (tp.name.indexOf(pre) === 0) out.push({ name: '/' + tp.name, desc: tp.description || t('slash.template'), template: tp });
    });
    return out;
  }
  function updateSlash() {
    var items = slashItems($('input').value);
    var menu = $('slash-menu');
    if (!items || !items.length) { hideSlash(); return; }
    var same = items.length === slash.items.length && items.every(function (x, i) { return x.name === slash.items[i].name; });
    slash.items = items;
    if (!same) slash.idx = 0;
    menu.textContent = '';
    items.forEach(function (it, i) {
      var li = el('li', { role: 'option', class: 'slash-item' + (i === slash.idx ? ' active' : ''), 'aria-selected': i === slash.idx ? 'true' : 'false' }, [
        el('span', { class: 'slash-name', text: it.name }), el('span', { class: 'slash-desc muted small', text: it.desc || '' })]);
      li.addEventListener('mousedown', function (e) { e.preventDefault(); chooseSlash(it); });
      menu.appendChild(li);
    });
    show(menu, true);
  }
  function hideSlash() { show($('slash-menu'), false); slash.items = []; }
  function slashKey(e) {
    if ($('slash-menu').classList.contains('hidden') || !slash.items.length || e.isComposing) return false;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      slash.idx = (slash.idx + (e.key === 'ArrowDown' ? 1 : -1) + slash.items.length) % slash.items.length;
      updateSlash();
      return true;
    }
    if ((e.key === 'Enter' && !e.shiftKey) || e.key === 'Tab') { e.preventDefault(); chooseSlash(slash.items[slash.idx]); return true; }
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); hideSlash(); return true; }
    return false;
  }
  function chooseSlash(it) {
    var input = $('input');
    if (it.template) { input.value = expandTemplate(it.template, ''); hideSlash(); autosize(); input.focus(); placeCursor(input); return; }
    if (it.fill) { input.value = it.fill; autosize(); input.focus(); updateSlash(); return; }
    input.value = it.line;
    hideSlash();
    $('composer').requestSubmit();
  }
  function placeCursor(input) {
    var i = input.value.indexOf('\u2063');
    if (i >= 0) { input.value = input.value.replace('\u2063', ''); input.setSelectionRange(i, i); }
    else input.setSelectionRange(input.value.length, input.value.length);
  }
  // {{input}} in a template marks where the text after the command goes (or where the cursor is placed)
  function expandTemplate(tp, arg) {
    var body = tp.body || '';
    if (body.indexOf('{{input}}') >= 0) return body.split('{{input}}').join(arg || (arg === '' ? '\u2063' : ''));
    return arg ? body + '\n\n' + arg : body;
  }
  async function runSlash(text) {
    var mm = text.match(/^\/(\S+)\s*([\s\S]*)$/);
    if (!mm) return false;
    var cmd = mm[1].toLowerCase(), arg = mm[2].trim();
    if (cmd === 'compact') { await compactNow(); return true; }
    if (cmd === 'plan' || cmd === 'build') { await setMode(cmd); return true; }
    if (cmd === 'new') { newChat(state.conv ? state.conv.project_id : state.pendingProject); return true; }
    if (cmd === 'export') { exportConv(arg.toLowerCase() === 'json' ? 'json' : 'md'); return true; }
    if (cmd === 'model') {
      if (!arg) { toast(t('slash.model_usage'), 'info'); return true; }
      if (arg === 'default' || arg === 'reset') { state.nextModel = null; renderComposerChips(); return true; }
      var low = arg.toLowerCase();
      var m = state.models.find(function (x) { return x.ref === arg; }) ||
        state.models.find(function (x) { return x.model.toLowerCase() === low; });
      if (!m) { toast(t('slash.model_unknown', { name: arg }), 'error'); return true; }
      state.nextModel = m.ref; renderComposerChips();
      toast(t('slash.model_set', { model: m.model }), 'info');
      return true;
    }
    var tp = templates().find(function (x) { return x.name === cmd; });
    if (tp) {
      var input = $('input');
      input.value = expandTemplate(tp, arg).replace('\u2063', '');
      autosize();
      if (arg || tp.body.indexOf('{{input}}') < 0) return false; // send the expanded text
      input.focus(); return true;
    }
    return false;
  }
  function modelLabel(ref) {
    var m = state.models.find(function (x) { return x.ref === ref; });
    return m ? m.model : ref;
  }
  function renderComposerChips() {
    var bar = $('composer-chips');
    bar.textContent = '';
    if (state.nextModel) {
      bar.appendChild(el('span', { class: 'chip model-next' }, [el('span', { text: t('model.next_turn', { model: modelLabel(state.nextModel) }) }),
        el('button', { type: 'button', class: 'chip-x', title: t('common.remove'), 'aria-label': t('common.remove'), text: '\u2715',
          onclick: function () { state.nextModel = null; renderComposerChips(); } })]));
    }
    if (window.LKImages) window.LKImages.renderChips(bar);
    show(bar, bar.childNodes.length > 0);
  }

  // ------------------------------------------------------------------ v5: model info (context window, prices)
  function renderModelInfo() {
    var box = $('model-info-table');
    box.textContent = '';
    var info = (state.settings && state.settings.model_info) || {};
    var chat = state.models.filter(function (m) { return (m.tags || []).indexOf('chat') >= 0; });
    if (!chat.length) { box.appendChild(el('p', { class: 'muted small', text: t('usage.no_models') })); return; }
    var head = el('div', { class: 'mi-row mi-head' }, [el('span', { text: t('usage.col_model') }), el('span', { text: t('usage.col_window') }),
      el('span', { text: t('usage.col_input', { cur: currency() }) }), el('span', { text: t('usage.col_output', { cur: currency() }) })]);
    box.appendChild(head);
    chat.forEach(function (m) {
      var cur = info[m.ref] || {};
      var num = function (k, step, label) {
        var i = el('input', { type: 'number', min: '0', step: step, 'data-k': k, 'aria-label': label + ' \u00b7 ' + m.model });
        if (cur[k] != null) i.value = cur[k];
        return i;
      };
      box.appendChild(el('div', { class: 'mi-row', 'data-ref': m.ref }, [
        el('span', { class: 'mi-name', text: m.model, title: m.ref }),
        num('context_window', '1024', t('usage.col_window')), num('input_price', 'any', t('usage.col_input', { cur: currency() })),
        num('output_price', 'any', t('usage.col_output', { cur: currency() }))]));
    });
  }
  function collectModelInfo() {
    var out = Object.assign({}, (state.settings && state.settings.model_info) || {});
    $('model-info-table').querySelectorAll('.mi-row[data-ref]').forEach(function (row) {
      var ref = row.getAttribute('data-ref'), o = {};
      row.querySelectorAll('input[data-k]').forEach(function (i) {
        if (i.value !== '') o[i.getAttribute('data-k')] = i.getAttribute('data-k') === 'context_window' ? parseInt(i.value, 10) : parseFloat(i.value);
      });
      if (Object.keys(o).length) out[ref] = o; else delete out[ref];
    });
    return out;
  }

  // ------------------------------------------------------------------ v5: project knowledge capacity
  async function renderCapacity(p) {
    var box = $('pj-capacity');
    box.textContent = '';
    if (!p) { show(box, false); return; }
    var c;
    try { c = await api('GET', '/api/projects/' + p.id + '/capacity'); } catch (e) { show(box, false); return; }
    var pct = Math.max(0, Math.min(100, c.percent || 0));
    var level = pct >= 80 ? 'full' : (pct >= 50 ? 'mid' : 'low');
    box.appendChild(el('div', { class: 'cap-head' }, [el('span', { text: t('capacity.title') }),
      el('span', { class: 'muted small', text: t('capacity.text', { used: fmtTokens(c.total_tokens), window: fmtTokens(c.context_window), pct: c.percent == null ? '?' : c.percent }) })]));
    var bar = el('div', { class: 'cap-bar ' + level, role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': String(Math.round(pct)),
      'aria-label': t('capacity.title') });
    bar.appendChild(el('div', { class: 'cap-fill', style: 'width:' + pct + '%' }));
    box.appendChild(bar);
    box.appendChild(el('p', { class: 'muted small hint', text: t('capacity.detail', { instr: fmtTokens(c.instructions_tokens), files: fmtTokens(c.project_files_tokens),
      global: fmtTokens(c.global_files_tokens), n: c.files }) + ' ' + t(c.fits ? 'capacity.fits' : 'capacity.too_big') }));
    show(box, true);
  }

  // ------------------------------------------------------------------ v5: artifacts side pane
  var pane = { a: null, versions: [], tab: 'preview', seen: {} };
  // A new artifact (version) published during the reply being watched opens in the side pane.
  function openNewArtifacts() {
    if (!state.conv || state.watchFrom == null) return;
    var msgs = state.conv.messages;
    for (var i = msgs.length - 1; i >= 0 && msgs[i].id > state.watchFrom; i--) {
      var m = msgs[i], ar = m.role === 'tool' && m.name === 'artifact' && artifactResult(m);
      if (ar) {
        if (!pane.seen[ar.artifact_id]) { pane.seen[ar.artifact_id] = true; openArtifact(ar.artifact_id); }
        return;
      }
    }
  }
  function artifactResult(res) {
    var out = res ? parseJson(res.content) : null;
    return out && out.artifact_id ? out : null;
  }
  function artifactCard(m, tc, res) {
    var args = parseJson(tc.function.arguments || '{}') || {};
    var out = artifactResult(res);
    var err = res && !out;
    var card = el('div', { class: 'artifact-card' + (err ? ' error' : ''), 'data-call': tc.id });
    card.appendChild(el('span', { class: 'artifact-ico', 'aria-hidden': 'true', text: '\u25A3' }));
    var info = el('div', { class: 'grow artifact-info' }, [
      el('div', { class: 'artifact-title', text: (out && out.title) || args.title || args.id || t('artifacts.untitled') }),
      el('div', { class: 'muted small', text: err ? t('artifacts.failed') : (out ? t('artifacts.meta', { type: t('artifacts.type_' + out.type), v: out.version })
        : t('artifacts.preparing')) })]);
    card.appendChild(info);
    if (out) card.appendChild(el('button', { type: 'button', class: 'ghost small', text: t('artifacts.open'), onclick: function () { openArtifact(out.artifact_id); } }));
    if (err) {
      var d = el('details', { class: 'tool-card error' }, [el('summary', { text: t('tool.output') }), el('pre', { text: (res.content || '').slice(0, 4000) })]);
      return el('div', {}, [card, d]);
    }
    return card;
  }
  async function openArtifact(aid) {
    var a;
    try { a = await api('GET', '/api/artifacts/' + aid); } catch (e) { fail(e); return; }
    pane.a = a; pane.versions = a.versions || [];
    if (!pane.tabFor || pane.tabFor !== a.key) { pane.tab = 'preview'; pane.tabFor = a.key; }
    renderPane();
  }
  function closeArtifact() { pane.a = null; show($('artifact-pane'), false); $('app').classList.remove('with-pane'); $('ap-body').textContent = ''; }
  function previewable(a) { return a.type !== 'code'; }
  function renderPane() {
    var a = pane.a;
    if (!a) { closeArtifact(); return; }
    show($('artifact-pane'), true); $('app').classList.add('with-pane');
    $('ap-title').textContent = a.title || a.key;
    $('ap-type').textContent = t('artifacts.type_' + a.type) + (a.type === 'code' && a.language ? ' \u00b7 ' + a.language : '');
    var idx = pane.versions.findIndex(function (v) { return v.id === a.id; });
    $('ap-ver-label').textContent = t('artifacts.version', { v: a.version, n: pane.versions.length });
    $('ap-prev').disabled = idx <= 0; $('ap-next').disabled = idx < 0 || idx >= pane.versions.length - 1;
    var canPreview = previewable(a);
    if (!canPreview) pane.tab = 'code';
    show($('ap-tab-preview'), canPreview);
    $('ap-tab-preview').classList.toggle('active', pane.tab === 'preview');
    $('ap-tab-code').classList.toggle('active', pane.tab === 'code');
    $('ap-tab-preview').setAttribute('aria-selected', pane.tab === 'preview' ? 'true' : 'false');
    $('ap-tab-code').setAttribute('aria-selected', pane.tab === 'code' ? 'true' : 'false');
    show($('ap-save'), !!(state.status && state.status.storage));
    var body = $('ap-body');
    body.textContent = '';
    if (pane.tab === 'code') {
      body.appendChild(el('pre', { class: 'ap-code' }, [el('code', { text: a.content })]));
    } else if (a.type === 'markdown') {
      var md = el('div', { class: 'md ap-md' });
      md.innerHTML = renderMarkdown(a.content);
      decorateCode(md);
      body.appendChild(md);
    } else {
      // An opaque origin (no allow-same-origin): scripts run, but cannot reach this app, its cookies or the network.
      body.appendChild(el('iframe', { class: 'ap-frame', sandbox: 'allow-scripts', referrerpolicy: 'no-referrer',
        title: a.title || a.key, src: '/api/artifacts/' + a.id + '/render' }));
    }
  }
  function stepVersion(d) {
    if (!pane.a) return;
    var idx = pane.versions.findIndex(function (v) { return v.id === pane.a.id; });
    var next = pane.versions[idx + d];
    if (next) openArtifact(next.id);
  }
  function downloadArtifact() {
    var a = pane.a;
    if (!a) return;
    var type = { html: 'text/html', svg: 'image/svg+xml', markdown: 'text/markdown' }[a.type] || 'text/plain';
    var url = URL.createObjectURL(new Blob([a.content], { type: type + ';charset=utf-8' }));
    var link = el('a', { href: url, download: a.filename || (a.key + '.txt') });
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
  }
  async function saveArtifact() {
    if (!pane.a) return;
    try {
      var f = await api('POST', '/api/artifacts/' + pane.a.id + '/save', { folder: 'artifacts' });
      toast(t('artifacts.saved', { path: joinPath(f.path, f.filename) }), 'ok');
      filesChanged();
    } catch (e) { fail(e); }
  }
  async function listArtifacts() {
    if (!state.conv) { toast(t('chat.send_first'), 'info'); return; }
    var list = $('artifacts-list');
    list.textContent = '';
    var rows = [];
    try { rows = await api('GET', '/api/conversations/' + state.conv.id + '/artifacts'); } catch (e) { fail(e); return; }
    var latest = {};
    rows.forEach(function (r) { latest[r.key] = r; });
    var keys = Object.keys(latest);
    show($('artifacts-empty'), !keys.length);
    keys.forEach(function (k) {
      var r = latest[k];
      list.appendChild(el('li', {}, [el('button', { type: 'button', class: 'search-hit', onclick: function () { $('artifacts-dialog').close(); openArtifact(r.id); } }, [
        el('strong', { text: r.title || r.key }), el('span', { class: 'muted small', text: ' \u00b7 ' + t('artifacts.meta', { type: t('artifacts.type_' + r.type), v: r.version }) })])]));
    });
    $('artifacts-dialog').showModal();
  }

  // ------------------------------------------------------------------ v5: images (vision input)
  var imgState = { list: [] };
  function modelHasTag(ref, tag) {
    var m = state.models.find(function (x) { return x.ref === ref; });
    return !!(m && (m.tags || []).indexOf(tag) >= 0);
  }
  function effectiveModel() {
    var prof = currentProfile();
    var p = projectById(state.conv ? state.conv.project_id : state.pendingProject);
    return state.nextModel || (state.conv && state.conv.model) || $('model-select').value || (prof && prof.model) || (p && p.model) ||
      (state.settings && state.settings.default_chat_model) || '';
  }
  function addImages(files) {
    var imgs = Array.prototype.filter.call(files || [], function (f) { return /^image\/(png|jpeg|gif|webp)$/.test(f.type); });
    if (!imgs.length) return false;
    imgs.forEach(function (f) {
      if (imgState.list.length >= 8) { toast(t('err.images.too_many', { n: 8 }), 'error'); return; }
      if (f.size > 5 * 1024 * 1024) { toast(t('err.images.too_large', { mb: 5 }), 'error'); return; }
      var item = { name: f.name || 'image', url: URL.createObjectURL(f), id: null, uploading: true };
      imgState.list.push(item);
      var fd = new FormData(); fd.append('file', f, f.name || 'image.png');
      api('POST', '/api/images', fd, true).then(function (r) { item.id = r.id; item.uploading = false; renderComposerChips(); })
        .catch(function (e) { fail(e); removeImage(item); });
    });
    renderComposerChips();
    return true;
  }
  function removeImage(item) {
    imgState.list = imgState.list.filter(function (x) { return x !== item; });
    try { URL.revokeObjectURL(item.url); } catch (e) { /* ignore */ }
    renderComposerChips();
  }
  function clearImages() { imgState.list.slice().forEach(function (x) { try { URL.revokeObjectURL(x.url); } catch (e) { /* ignore */ } }); imgState.list = []; renderComposerChips(); }
  window.LKImages = {
    renderChips: function (bar) {
      imgState.list.forEach(function (item) {
        bar.appendChild(el('span', { class: 'chip img-chip' + (item.uploading ? ' uploading' : '') }, [
          el('img', { src: item.url, alt: item.name }),
          el('button', { type: 'button', class: 'chip-x', title: t('common.remove'), 'aria-label': t('common.remove'), text: '\u2715', onclick: function () { removeImage(item); } })]));
      });
      if (imgState.list.length) {
        var ref = effectiveModel();
        if (ref && !modelHasTag(ref, 'vision')) bar.appendChild(el('span', { class: 'chip warn-chip', text: t('vision.not_capable', { model: modelLabel(ref) }) }));
      }
    }
  };
  function messageImages(m) {
    var refs = (m.meta || {}).images || [];
    if (!refs.length) return null;
    var box = el('div', { class: 'msg-images' });
    refs.forEach(function (r) {
      box.appendChild(el('a', { href: '/api/images/' + r.id, target: '_blank', rel: 'noopener' }, [el('img', { src: '/api/images/' + r.id, alt: r.name || t('images.image'), loading: 'lazy' })]));
    });
    return box;
  }

  // ------------------------------------------------------------------ v5: agent profiles
  state.agents = [];
  async function loadAgents() { state.agents = await api('GET', '/api/agents'); }
  function currentProfile() {
    var id = state.conv ? state.conv.profile_id : state.pendingProfile;
    return id ? state.agents.find(function (a) { return a.id === id; }) || null : null;
  }
  function renderAgentSelect() {
    var sel = $('agent-select');
    sel.textContent = '';
    sel.appendChild(el('option', { value: '', text: t('agents.default') }));
    state.agents.forEach(function (a) { sel.appendChild(el('option', { value: a.id, text: a.name })); });
    var cur = state.conv ? (state.conv.profile_id || '') : (state.pendingProfile || '');
    if (cur && !state.agents.some(function (a) { return a.id === cur; })) cur = '';
    sel.value = cur;
    show(sel, state.agents.length > 0);
  }
  async function changeAgent() {
    var v = $('agent-select').value;
    if (!state.conv) { state.pendingProfile = v || null; renderComposerChips(); return; }
    try {
      var r = await api('PATCH', '/api/conversations/' + state.conv.id, { profile_id: v });
      state.conv.profile_id = r.profile_id;
      var a = currentProfile();
      toast(a ? t('agents.switched', { name: a.name }) : t('agents.switched_default'), 'info');
      renderComposerChips();
    } catch (e) { fail(e); renderAgentSelect(); }
  }
  var agentPermGetter = null;
  async function renderAgents() {
    await Promise.all([loadAgents(), loadModels(), loadCatalog()]);
    var list = $('agent-list');
    list.textContent = '';
    show($('agent-empty'), !state.agents.length);
    state.agents.forEach(function (a) {
      var tools = a.tools == null ? t('agents.tools_all_short') : t('agents.tools_n', { n: a.tools.length });
      list.appendChild(el('li', { class: 'item' }, [
        el('div', { class: 'grow' }, [el('strong', { text: a.name }),
          el('div', { class: 'muted small', text: [a.description, a.model ? modelLabel(a.model) : t('agents.model_inherit_short'), tools].filter(Boolean).join(' \u00b7 ') })]),
        el('button', { type: 'button', class: 'ghost small', text: t('common.edit'), onclick: function () { editAgent(a); } }),
        el('button', { type: 'button', class: 'danger small', text: t('common.delete'), onclick: async function () {
          if (!confirm(t('agents.delete_confirm', { name: a.name }))) return;
          try { await api('DELETE', '/api/agents/' + a.id); await renderAgents(); renderAgentSelect(); } catch (e) { fail(e); }
        } })]));
    });
    if (!$('ag-id').value && !$('ag-tool-list').childNodes.length) editAgent(null); // keep what is being typed
  }
  function editAgent(a) {
    $('ag-id').value = a ? a.id : '';
    $('ag-heading').textContent = t(a ? 'agents.edit' : 'agents.add');
    $('ag-name').value = a ? a.name : '';
    $('ag-desc').value = a ? a.description : '';
    $('ag-prompt').value = a ? a.system_prompt : '';
    modelOptions($('ag-model'), a ? a.model : '', 'agents.model_inherit', 'chat');
    var custom = !!(a && a.tools != null);
    $('ag-tools-custom').checked = custom; $('ag-tools-all').checked = !custom;
    var grid = $('ag-tool-list'); grid.textContent = '';
    catalog.builtin.forEach(function (tl) {
      var cb = el('input', { type: 'checkbox', 'data-tool': tl.name });
      cb.checked = custom ? a.tools.indexOf(tl.name) >= 0 : true;
      grid.appendChild(el('label', { class: 'check small' }, [cb, el('code', { text: tl.name })]));
    });
    syncAgentTools();
    $('ag-mcp').checked = a ? a.mcp !== false : true;
    agentPermGetter = buildPermEditor($('ag-perm-box'), a ? a.tool_permissions : {}, true);
    $('ag-perm-details').open = false;
    show($('ag-cancel'), !!a);
  }
  function syncAgentTools() {
    var custom = $('ag-tools-custom').checked;
    $('ag-tool-list').classList.toggle('disabled', !custom);
    $('ag-tool-list').querySelectorAll('input').forEach(function (x) { x.disabled = !custom; });
  }
  async function submitAgent(ev) {
    ev.preventDefault();
    var tools = null;
    if ($('ag-tools-custom').checked) {
      tools = [];
      $('ag-tool-list').querySelectorAll('input[data-tool]').forEach(function (cb) { if (cb.checked) tools.push(cb.getAttribute('data-tool')); });
    }
    var body = { name: $('ag-name').value.trim(), description: $('ag-desc').value.trim(), system_prompt: $('ag-prompt').value,
      model: $('ag-model').value, tools: tools, mcp: $('ag-mcp').checked, tool_permissions: agentPermGetter ? agentPermGetter() : {} };
    var id = $('ag-id').value;
    try {
      if (id) await api('PATCH', '/api/agents/' + id, body); else await api('POST', '/api/agents', body);
      toast(t('common.saved'), 'ok');
      $('ag-id').value = '';
      await renderAgents();
      editAgent(null);
      renderAgentSelect();
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ v5: prompt templates (/name)
  async function renderPrompts() {
    await loadSettings();
    var list = $('prompt-list');
    list.textContent = '';
    var tps = templates();
    show($('prompt-empty'), !tps.length);
    tps.forEach(function (tp, i) {
      list.appendChild(el('li', { class: 'item' }, [
        el('div', { class: 'grow' }, [el('code', { text: '/' + tp.name }), el('div', { class: 'muted small', text: tp.description || tp.body.slice(0, 120) })]),
        el('button', { type: 'button', class: 'ghost small', text: t('common.edit'), onclick: function () { editPrompt(i); } }),
        el('button', { type: 'button', class: 'danger small', text: t('common.delete'), onclick: async function () {
          if (!confirm(t('prompts.delete_confirm', { name: tp.name }))) return;
          var next = templates().filter(function (_, j) { return j !== i; });
          try { state.settings = await api('PATCH', '/api/settings', { prompt_templates: next }); await renderPrompts(); } catch (e) { fail(e); }
        } })]));
    });
  }
  function editPrompt(i) {
    var tp = i >= 0 ? templates()[i] : null;
    $('pt-index').value = i >= 0 ? String(i) : '';
    $('pt-heading').textContent = t(tp ? 'prompts.edit' : 'prompts.add');
    $('pt-name').value = tp ? tp.name : ''; $('pt-desc').value = tp ? tp.description : ''; $('pt-body').value = tp ? tp.body : '';
    show($('pt-cancel'), !!tp);
  }
  async function submitPrompt(ev) {
    ev.preventDefault();
    var item = { name: $('pt-name').value.trim().replace(/^\//, '').toLowerCase(), description: $('pt-desc').value.trim(), body: $('pt-body').value };
    var next = templates().slice();
    var i = $('pt-index').value === '' ? -1 : parseInt($('pt-index').value, 10);
    if (i >= 0) next[i] = item; else next.push(item);
    try {
      state.settings = await api('PATCH', '/api/settings', { prompt_templates: next });
      toast(t('common.saved'), 'ok');
      $('pt-index').value = '';
      await renderPrompts();
      editPrompt(-1);
    } catch (e) { fail(/invalid_value$/.test(e.code || '') ? new Error(t('prompts.invalid')) : e); }
  }

  // ------------------------------------------------------------------ v5: share links
  async function openShare() {
    if (!state.conv) { toast(t('chat.send_first'), 'info'); return; }
    $('share-dialog').showModal();
    await renderShares();
  }
  async function renderShares() {
    var list = $('share-list');
    var rows = [];
    try { rows = await api('GET', '/api/conversations/' + state.conv.id + '/shares'); } catch (e) { fail(e); return; }
    list.textContent = '';
    show($('share-empty'), !rows.length);
    rows.forEach(function (s) {
      var url = location.origin + s.url;
      var status = s.revoked_at ? t('share.revoked') : (!s.active ? t('share.expired') : (s.expires_at ? t('share.expires', { date: fmtDate(s.expires_at) }) : t('share.no_expiry')));
      var li = el('li', { class: 'item share-item' + (s.active ? '' : ' inactive') }, [
        el('div', { class: 'grow' }, [el('code', { class: 'share-url', text: url }), el('div', { class: 'muted small', text: t('share.created', { date: fmtDate(s.created_at) }) + ' \u00b7 ' + status })])]);
      if (s.active) {
        li.appendChild(el('button', { type: 'button', class: 'ghost small', text: t('chat.copy'), onclick: function () { copyText(url); } }));
        li.appendChild(el('button', { type: 'button', class: 'danger small', text: t('share.revoke'), onclick: async function () {
          if (!confirm(t('share.revoke_confirm'))) return;
          try { await api('DELETE', '/api/shares/' + s.id); toast(t('share.revoked_done'), 'ok'); await renderShares(); } catch (e) { fail(e); }
        } }));
      }
      list.appendChild(li);
    });
  }
  async function createShare() {
    var days = $('share-expiry').value;
    try {
      var s = await api('POST', '/api/conversations/' + state.conv.id + '/shares', { expires_days: days ? parseInt(days, 10) : null });
      copyText(location.origin + s.url);
      await renderShares();
    } catch (e) { fail(e); }
  }

  function bindUI() {
    $('messages').addEventListener('scroll', function () {
      if (scrollState.restoring) return;
      var box = $('messages');
      scrollState.pinned = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
      scrollState.lastTop = box.scrollTop;
    }, { passive: true });
    $('composer').addEventListener('submit', send);
    $('input').addEventListener('input', autosize);
    $('input').addEventListener('keydown', function (e) {
      if (slashKey(e)) return;
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('composer').requestSubmit(); }
      else if (e.key === 'ArrowUp' && !$('input').value && state.conv && !busyNow()) {
        var lastUser = state.conv.messages.slice().reverse().find(function (m) { return m.role === 'user'; });
        if (lastUser) { e.preventDefault(); startEdit(lastUser); }
      }
    });
    $('stop-btn').addEventListener('click', stop);
    $('export-md').addEventListener('click', function () { $('export-menu').open = false; exportConv('md'); });
    $('menu-search').addEventListener('click', function () { $('export-menu').open = false; openSearch(); });
    $('menu-compact').addEventListener('click', function () { $('export-menu').open = false; compactNow(); });
    $('msg-search-btn').addEventListener('click', openSearch);
    $('menu-share').addEventListener('click', function () { $('export-menu').open = false; openShare(); });
    $('menu-artifacts').addEventListener('click', function () { $('export-menu').open = false; listArtifacts(); });
    $('share-create').addEventListener('click', createShare);
    $('ap-close').addEventListener('click', closeArtifact);
    $('ap-prev').addEventListener('click', function () { stepVersion(-1); });
    $('ap-next').addEventListener('click', function () { stepVersion(1); });
    $('ap-tab-preview').addEventListener('click', function () { pane.tab = 'preview'; renderPane(); });
    $('ap-tab-code').addEventListener('click', function () { pane.tab = 'code'; renderPane(); });
    $('ap-copy').addEventListener('click', function () { if (pane.a) copyText(pane.a.content); });
    $('ap-download').addEventListener('click', downloadArtifact);
    $('ap-save').addEventListener('click', saveArtifact);
    $('agent-select').addEventListener('change', changeAgent);
    $('agent-form').addEventListener('submit', submitAgent);
    $('ag-cancel').addEventListener('click', function () { editAgent(null); });
    $('ag-tools-all').addEventListener('change', syncAgentTools);
    $('ag-tools-custom').addEventListener('change', syncAgentTools);
    $('prompt-form').addEventListener('submit', submitPrompt);
    $('pt-cancel').addEventListener('click', function () { editPrompt(-1); });
    $('image-btn').addEventListener('click', function () { $('image-input').click(); });
    $('image-input').addEventListener('change', function () { addImages($('image-input').files); $('image-input').value = ''; });
    $('input').addEventListener('paste', function (e) {
      var files = e.clipboardData && e.clipboardData.files;
      if (files && files.length && addImages(files)) e.preventDefault();
    });
    ['composer', 'messages'].forEach(function (id) {
      $(id).addEventListener('dragover', function (e) {
        if (e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') >= 0) { e.preventDefault(); $('composer').classList.add('drop-on'); }
      });
      $(id).addEventListener('dragleave', function () { $('composer').classList.remove('drop-on'); });
      $(id).addEventListener('drop', function (e) {
        $('composer').classList.remove('drop-on');
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) { e.preventDefault(); addImages(e.dataTransfer.files); }
      });
    });
    $('mode-build').addEventListener('click', function () { setMode('build'); });
    $('mode-plan').addEventListener('click', function () { setMode('plan'); });
    var msTimer = null;
    $('msg-search-input').addEventListener('input', function () { clearTimeout(msTimer); msTimer = setTimeout(runSearch, 250); });
    $('msg-search-input').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); var f = $('msg-search-results').querySelector('button'); if (f) f.click(); }
    });
    $('input').addEventListener('input', updateSlash);
    $('input').addEventListener('blur', function () { setTimeout(hideSlash, 150); });
    $('export-json').addEventListener('click', function () { $('export-menu').open = false; exportConv('json'); });
    // Keyboard: Esc stops a reply, Ctrl/Cmd+K searches chats, Ctrl/Cmd+Shift+O starts a new chat,
    // ArrowUp in an empty composer edits the last message.
    document.addEventListener('keydown', function (e) {
      var mod = e.ctrlKey || e.metaKey;
      var inDialog = !!document.querySelector('dialog[open]');
      if (e.key === 'Escape' && !inDialog && (state.genStatus === 'running')) { e.preventDefault(); stop(); return; }
      if (mod && !e.shiftKey && (e.key === 'k' || e.key === 'K') && !inDialog) { e.preventDefault(); $('sidebar').classList.add('open'); $('conv-search').focus(); $('conv-search').select(); return; }
      if (mod && e.shiftKey && (e.key === 'o' || e.key === 'O') && !inDialog) { e.preventDefault(); newChat(null); return; }
      if (mod && e.shiftKey && (e.key === 'f' || e.key === 'F') && !inDialog) { e.preventDefault(); openSearch(); return; }
    });
    $('new-chat').addEventListener('click', function () { newChat(null); });
    $('new-project').addEventListener('click', function () { openProjectDialog(null); });
    $('project-form').addEventListener('submit', submitProject);
    $('pj-delete').addEventListener('click', openProjectDelete);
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
    $('model-select').addEventListener('change', function () { changeModel(); renderComposerChips(); });
    $('conv-settings-btn').addEventListener('click', openConvSettings);
    $('conv-form').addEventListener('submit', function (e) { if (e.submitter && e.submitter.value === 'save') saveConvSettings(); });
    $('attach-btn').addEventListener('click', openAttach);
    $('attach-filter').addEventListener('input', drawAttachList);
    $('open-settings').addEventListener('click', function () { openSettings(); });
    $('settings-close').addEventListener('click', function () { $('settings-dialog').close(); });
    document.querySelectorAll('#settings-tabs button').forEach(function (b) { b.addEventListener('click', function () { openTab(b.getAttribute('data-tab')); }); });
    $('s-general-save').addEventListener('click', saveGeneral);
    $('s-search-save').addEventListener('click', saveSearch);
    $('provider-form').addEventListener('submit', submitProvider);
    $('p-cancel').addEventListener('click', resetProviderForm);
    $('mcp-form').addEventListener('submit', submitMcp);
    $('memory-form').addEventListener('submit', submitMemory);
    $('files-scope').addEventListener('change', function () { state.filesScope = $('files-scope').value; if (settingsBrowser) { settingsBrowser.reset(); settingsBrowser.load().catch(fail); } });
    document.addEventListener('click', function (e) {
      document.querySelectorAll('details.menu[open]').forEach(function (d) { if (!d.contains(e.target)) d.open = false; });
    });
    // Esc closes an open menu first (instead of the dialog around it)
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      var open = document.querySelectorAll('details.menu[open]');
      if (!open.length) return;
      e.preventDefault(); e.stopPropagation();
      open.forEach(function (d) { d.open = false; var sm = d.querySelector('summary'); if (sm) sm.focus(); });
    }, true);
    $('s-tools-save').addEventListener('click', saveTools);
    $('task-form').addEventListener('submit', submitTask);
    $('tk-cancel').addEventListener('click', resetTaskForm);
    $('tk-type').addEventListener('change', syncTaskType);
    $('task-filter').addEventListener('change', function () { state.taskFilter = $('task-filter').value; renderTasks().catch(fail); });
    $('pj-tasks-manage').addEventListener('click', manageProjectTasks);
    $('theme-btn').addEventListener('click', cycleTheme);
    $('s-theme').addEventListener('change', function () { setTheme($('s-theme').value, true); });
    $('import-form').addEventListener('submit', submitImport);
    bindFilePicker('import-input', 'import-name');
    bindFilePicker('skill-import-input', 'skill-import-name');
    $('logout').addEventListener('click', async function () { try { await api('POST', '/api/logout'); } catch (e) { /* ignore */ } location.href = '/login'; });
    $('sidebar-open').addEventListener('click', function () { $('sidebar').classList.add('open'); });
    $('sidebar-close').addEventListener('click', closeSidebar);
    $('settings-dialog').addEventListener('close', function () { loadModels().then(renderModelSelect).catch(function () {}); });
    window.addEventListener('focus', function () { if (state.conv && !state.es && state.genStatus === 'running') reloadConversation(); });
  }

  init();
})();
