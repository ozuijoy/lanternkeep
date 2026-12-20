(function () {
  'use strict';
  var form = document.getElementById('login-form');
  var err = document.getElementById('login-error');
  var sel = document.getElementById('lang-select');
  I18N.init().then(function () { I18N.fillSwitcher(sel); });
  document.addEventListener('i18n:changed', function () { I18N.fillSwitcher(sel); });
  form.addEventListener('submit', async function (ev) {
    ev.preventDefault();
    err.textContent = '';
    var btn = form.querySelector('button');
    btn.disabled = true;
    try {
      var r = await fetch('/api/login', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: document.getElementById('password').value })
      });
      if (r.ok) { location.href = '/'; return; }
      var d = {};
      try { d = await r.json(); } catch (e) { d = {}; }
      var e2 = d.error || {};
      err.textContent = e2.code ? t('err.' + e2.code, e2.params) : t('err.internal');
    } catch (e) {
      err.textContent = t('err.network');
    } finally {
      btn.disabled = false;
    }
  });
})();
