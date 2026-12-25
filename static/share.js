// Read-only view of a shared conversation (/s/<token>). No login; nothing here can change data.
(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var token = location.pathname.split('/').pop();
  var data = null;
  function el(tag, attrs, children) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') e.textContent = attrs[k]; else if (k === 'class') e.className = attrs[k]; else e.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) { if (c) e.appendChild(c); });
    return e;
  }
  function fmtDate(s) { try { return new Date(s).toLocaleString(I18N.state.code); } catch (e) { return s; } }
  function artifactBlock(a) {
    var box = el('div', { class: 'artifact-card share-artifact' });
    var head = el('div', { class: 'grow artifact-info' }, [el('div', { class: 'artifact-title', text: a.title || a.key }),
      el('div', { class: 'muted small', text: t('artifacts.meta', { type: t('artifacts.type_' + a.type), v: a.version }) })]);
    box.appendChild(head);
    var wrap = el('div', { class: 'share-artifact-wrap' }, [box]);
    if (a.type === 'html' || a.type === 'svg' || a.type === 'mermaid') {
      wrap.appendChild(el('iframe', { class: 'ap-frame share-frame', sandbox: 'allow-scripts', referrerpolicy: 'no-referrer', title: a.title || a.key,
        src: '/api/share/' + encodeURIComponent(token) + '/artifacts/' + a.id + '/render' }));
    }
    return wrap;
  }
  function render() {
    var box = $('share-messages');
    box.textContent = '';
    if (!data) return;
    $('share-title').textContent = data.title || t('chat.untitled');
    $('share-meta').textContent = t('share.shared_at', { date: fmtDate(data.shared_at) }) +
      (data.expires_at ? ' \u00b7 ' + t('share.expires', { date: fmtDate(data.expires_at) }) : '');
    var byCall = {};
    (data.artifacts || []).forEach(function (a) { if (a.tool_call_id) byCall[a.tool_call_id] = a; });
    data.messages.forEach(function (m) {
      var wrap = el('div', { class: 'msg ' + m.role });
      if (m.images && m.images.length) {
        var imgs = el('div', { class: 'msg-images' });
        m.images.forEach(function (i) {
          imgs.appendChild(el('img', { src: '/api/share/' + encodeURIComponent(token) + '/images/' + i.id, alt: i.name || t('images.image'), loading: 'lazy' }));
        });
        wrap.appendChild(imgs);
      }
      if (m.role === 'user') { if (m.content) wrap.appendChild(el('div', { class: 'bubble user-text', text: m.content })); }
      else if (m.content) { var b = el('div', { class: 'bubble md' }); b.innerHTML = renderMarkdown(m.content); wrap.appendChild(b); }
      (m.artifacts || []).forEach(function (cid) { if (byCall[cid]) wrap.appendChild(artifactBlock(byCall[cid])); });
      if (m.model) wrap.appendChild(el('div', { class: 'msg-foot' }, [el('span', { class: 'msg-meta', text: m.model })]));
      box.appendChild(wrap);
    });
  }
  async function load() {
    try {
      var r = await fetch('/api/share/' + encodeURIComponent(token), { credentials: 'omit' });
      if (!r.ok) throw new Error(String(r.status));
      data = await r.json();
      render();
    } catch (e) {
      $('share-missing').classList.remove('hidden');
      $('share-title').textContent = t('share.unavailable_title');
    }
  }
  I18N.init().then(function () { I18N.fillSwitcher($('lang-select')); load(); });
  document.addEventListener('i18n:changed', function () { I18N.fillSwitcher($('lang-select')); render(); });
})();
