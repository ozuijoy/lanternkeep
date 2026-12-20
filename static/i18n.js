// Data-driven i18n. Locales are discovered by the server from its locale files; nothing here
// knows which languages exist. Missing keys fall back to the server's fallback locale (merged
// server-side) and finally to the key itself.
(function () {
  'use strict';
  var STORE_KEY = 'lanternkeep.locale';
  var state = { code: '', dir: 'ltr', strings: {}, locales: [], fallback: '' };

  function t(key, params) {
    var s = Object.prototype.hasOwnProperty.call(state.strings, key) ? state.strings[key] : key;
    if (params) {
      s = s.replace(/\{(\w+)\}/g, function (m, k) { return params[k] !== undefined && params[k] !== null ? String(params[k]) : m; });
    }
    return s;
  }

  function apply(root) {
    root = root || document;
    root.querySelectorAll('[data-i18n]').forEach(function (el) { el.textContent = t(el.getAttribute('data-i18n')); });
    ['placeholder', 'title', 'aria-label'].forEach(function (attr) {
      root.querySelectorAll('[data-i18n-' + attr + ']').forEach(function (el) {
        el.setAttribute(attr, t(el.getAttribute('data-i18n-' + attr)));
      });
    });
    var titleKey = document.documentElement.getAttribute('data-i18n-doc-title');
    if (titleKey) document.title = t(titleKey);
  }

  async function load(code) {
    var r = await fetch('/api/i18n/strings/' + encodeURIComponent(code), { credentials: 'same-origin' });
    var d = await r.json();
    state.code = d.code; state.dir = d.dir; state.strings = d.strings || {};
    document.documentElement.lang = d.code;
    document.documentElement.dir = d.dir;
    apply(document);
    document.dispatchEvent(new CustomEvent('i18n:changed', { detail: { code: d.code } }));
  }

  async function init() {
    var r = await fetch('/api/i18n/locales', { credentials: 'same-origin' });
    var d = await r.json();
    state.locales = d.locales || [];
    state.fallback = d.fallback;
    var stored = null;
    try { stored = localStorage.getItem(STORE_KEY); } catch (e) { stored = null; }
    var known = function (c) { return state.locales.some(function (l) { return l.code === c; }); };
    var code = known(stored) ? stored : d.current;
    await load(code);
  }

  async function set(code) {
    try { localStorage.setItem(STORE_KEY, code); } catch (e) { /* ignore */ }
    try {
      await fetch('/api/locale', {
        method: 'PUT', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: code })
      });
    } catch (e) { /* offline: still switch locally */ }
    await load(code);
  }

  function fillSwitcher(select) {
    select.textContent = '';
    state.locales.forEach(function (l) {
      var o = document.createElement('option');
      o.value = l.code; o.textContent = l.name;
      if (l.code === state.code) o.selected = true;
      select.appendChild(o);
    });
    select.onchange = function () { set(select.value); };
  }

  window.I18N = { t: t, apply: apply, init: init, set: set, fillSwitcher: fillSwitcher, state: state };
  window.t = t;
})();
