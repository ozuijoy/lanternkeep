// Applies the colour theme before first paint (loaded in <head>, no inline script needed).
// Preference: system (follows prefers-color-scheme) | light | dark, saved in localStorage.
(function () {
  'use strict';
  var KEY = 'lanternkeep.theme';
  var CHOICES = ['system', 'light', 'dark'];
  var root = document.documentElement;
  var mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  function stored() {
    var v = null;
    try { v = localStorage.getItem(KEY); } catch (e) { v = null; }
    return CHOICES.indexOf(v) >= 0 ? v : null;
  }
  function get() { return stored() || CHOICES[0]; }
  function apply(pref) {
    var dark = pref === CHOICES[2] || (pref === CHOICES[0] && !!(mq && mq.matches));
    root.setAttribute('data-theme', dark ? CHOICES[2] : CHOICES[1]);
    root.setAttribute('data-theme-pref', pref);
  }
  function set(pref) {
    if (CHOICES.indexOf(pref) < 0) pref = CHOICES[0];
    try { localStorage.setItem(KEY, pref); } catch (e) { /* private mode: applies for this page only */ }
    apply(pref);
  }
  apply(get());
  if (mq) {
    var onChange = function () { if (get() === CHOICES[0]) apply(CHOICES[0]); };
    if (mq.addEventListener) mq.addEventListener('change', onChange); else if (mq.addListener) mq.addListener(onChange);
  }
  window.LanternkeepTheme = { get: get, set: set, stored: stored, choices: CHOICES };
})();
