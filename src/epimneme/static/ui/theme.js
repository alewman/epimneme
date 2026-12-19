// SPDX-License-Identifier: MIT
// Runs before first paint (a classic script in <head>) so a remembered theme
// never flashes the other one. No stored choice means "follow the system":
// styles.css handles that with prefers-color-scheme.
(function () {
  var t = null;
  try { t = localStorage.getItem('epimneme.theme'); } catch (e) { /* private mode */ }
  if (t === 'light' || t === 'dark') document.documentElement.dataset.theme = t;
})();
