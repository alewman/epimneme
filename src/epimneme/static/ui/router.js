// SPDX-License-Identifier: MIT
// Path routing under /ui/. A page's whole state that is worth sharing lives in
// the query string, so any view can be linked to and survives a reload:
//   /ui/boards?project=emu&thread=saturn-carry

export const BASE = '/ui';

/** {page: 'boards', query: {project: 'emu'}} for the current address. */
export function current() {
  const path = location.pathname.slice(BASE.length).replace(/^\/+|\/+$/g, '');
  return { page: path || 'overview', query: Object.fromEntries(new URLSearchParams(location.search)) };
}

/** The address of a page; empty values are left out of the query. */
export function href(page, query = {}) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== '' && v !== false) q.set(k, String(v));
  }
  const s = q.toString();
  return `${BASE}/${page}${s ? '?' + s : ''}`;
}

function changed() { window.dispatchEvent(new Event('ep-route')); }

/** Go to a page. replace: true swaps the history entry instead of adding one. */
export function go(page, query = {}, { replace = false } = {}) {
  const url = href(page, query);
  if (url === location.pathname + location.search) return;
  history[replace ? 'replaceState' : 'pushState'](null, '', url);
  changed();
}

/** Change some query values on the current page (null or '' removes one). */
export function setQuery(patch, { replace = false } = {}) {
  const { page, query } = current();
  go(page, { ...query, ...patch }, { replace });
}

/** Call onChange now and whenever the address changes; make /ui/ links navigate in place. */
export function start(onChange) {
  window.addEventListener('popstate', onChange);
  window.addEventListener('ep-route', onChange);
  document.addEventListener('click', (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest && e.target.closest('a[href]');
    if (!a || a.target || a.hasAttribute('download')) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin) return;
    if (!(url.pathname === BASE || url.pathname.startsWith(BASE + '/'))) return;
    if (url.pathname.startsWith(BASE + '/static/')) return;
    e.preventDefault();
    if (url.pathname + url.search !== location.pathname + location.search) {
      history.pushState(null, '', url.pathname + url.search);
      changed();
    }
  });
  onChange();
}
