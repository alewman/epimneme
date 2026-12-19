// SPDX-License-Identifier: MIT
// The shell: sidebar, top bar, theme, and the router that shows one page.
import { LitElement, html, nothing } from './vendor/lit-core.min.js';
import { api, onAuthLost } from './api.js';
import * as router from './router.js';
import { chip, loading, errorState } from './ui.js';

const OLD = '/classic';   // the old dashboard: it has no per-tab addresses

// The sidebar. One entry per page:
//   {id, label, keys, tag, load}  a page of this UI (see docs/dashboard-v2.md)
//   {label, old: true}            still only in the old dashboard
//   {label, soon: true}           not built anywhere yet
const NAV = [
  ['Work', [
    { id: 'overview', label: 'Overview', keys: 'g o', tag: 'ep-overview', load: () => import('./pages/overview.js') },
    { id: 'boards', label: 'Boards', keys: 'g b', tag: 'ep-boards', load: () => import('./pages/boards.js') },
    { id: 'waiting', label: 'Waiting on you', keys: 'g w', tag: 'ep-waiting', load: () => import('./pages/waiting.js') },
  ]],
  ['Memory', [
    { id: 'memories', label: 'Memories', keys: 'g m', tag: 'ep-memories', load: () => import('./pages/memories.js') },
    { id: 'projects', label: 'Projects', keys: 'g p', tag: 'ep-projects', load: () => import('./pages/projects.js') },
    { id: 'entities', label: 'Entities', keys: 'g e', tag: 'ep-entities', load: () => import('./pages/entities.js') },
    { id: 'graph', label: 'Graph', keys: 'g n', tag: 'ep-graph', load: () => import('./pages/graph.js') },
    { id: 'sessions', label: 'Sessions', keys: 'g s', tag: 'ep-sessions', load: () => import('./pages/sessions.js') },
  ]],
  ['Agents', [
    { id: 'keys', label: 'Keys', keys: 'g k', tag: 'ep-keys', load: () => import('./pages/keys.js') },
    { id: 'agents', label: 'Agents & groups', keys: 'g a', tag: 'ep-agents', load: () => import('./pages/agents.js') },
    { id: 'handoffs', label: 'Hand-offs', keys: 'g h', tag: 'ep-handoffs', load: () => import('./pages/handoffs.js') },
  ]],
  ['System', [
    { id: 'reflection', label: 'Reflection', keys: 'g r', tag: 'ep-reflection', load: () => import('./pages/reflection.js') },
    { id: 'activity', label: 'Activity', tag: 'ep-activity', load: () => import('./pages/activity.js') },
    { id: 'backups', label: 'Backups', tag: 'ep-backups', load: () => import('./pages/backups.js') },
    { id: 'diagnostics', label: 'Diagnostics', tag: 'ep-diagnostics', load: () => import('./pages/diagnostics.js') },
    { id: 'owners', label: 'Owners', tag: 'ep-owners', load: () => import('./pages/owners.js') },
  ]],
];
const PAGES = NAV.flatMap(([, items]) => items).filter((p) => p.id);

function effectiveTheme() {
  const set = document.documentElement.dataset.theme;
  if (set === 'light' || set === 'dark') return set;
  return matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

const typing = (el) => el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));

class EpApp extends LitElement {
  static properties = {
    _route: { state: true },
    _theme: { state: true },
    _me: { state: true },
    _signedOut: { state: true },
    _pageState: { state: true },
  };

  constructor() {
    super();
    this._route = router.current();
    this._theme = effectiveTheme();
    this._me = null;
    this._signedOut = false;
    this._pageState = 'loading';   // 'loading' | 'ok' | 'missing' | Error
    this._pageEl = null;
    this._pageId = null;
    this._g = 0;
  }

  createRenderRoot() { return this; }

  connectedCallback() {
    super.connectedCallback();
    onAuthLost(() => { this._signedOut = true; });
    router.start(() => this._onRoute());
    api('/api/whoami').then((me) => {
      this._me = me;
      if (this._pageEl) this._pageEl.me = me;
    }).catch(() => { /* pages still work; the footer says so */ });
    matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { this._theme = effectiveTheme(); });
    document.addEventListener('keydown', (e) => this._onKey(e));
  }

  async _onRoute() {
    const route = router.current();
    this._route = route;
    const page = PAGES.find((p) => p.id === route.page);
    document.title = page ? `${page.label} · Epimneme` : 'Not found · Epimneme';
    if (!page) {
      this._pageEl = null; this._pageId = null; this._pageState = 'missing';
      return;
    }
    if (this._pageId === page.id && this._pageEl) {
      this._pageEl.query = route.query;    // same page: only its query changed
      return;
    }
    this._pageId = page.id;
    this._pageEl = null;
    this._pageState = 'loading';
    try {
      await page.load();
    } catch (e) {
      if (this._pageId === page.id) this._pageState = new Error(`The ${page.label} page could not be loaded. Reload to try again.`);
      return;
    }
    if (this._pageId !== page.id) return;  // navigated on while the module loaded
    const el = document.createElement(page.tag);
    el.query = router.current().query;
    el.me = this._me;
    this._pageEl = el;
    this._pageState = 'ok';
    // Move focus to the new page so keyboard and screen-reader users land in it.
    await this.updateComplete;
    const main = this.querySelector('#main');
    if (main && this._navigated) main.focus();
    this._navigated = true;
  }

  _toggleTheme() {
    const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('epimneme.theme', next); } catch (e) { /* private mode */ }
    this._theme = next;
  }

  _onKey(e) {
    if (e.metaKey || e.ctrlKey || e.altKey || typing(e.target)) return;
    if (e.key === '/') {
      const box = this.querySelector('#jump');
      if (box) { e.preventDefault(); box.focus(); }
      return;
    }
    // "g" then a letter, within a second and a half.
    if (e.key === 'g') { this._g = Date.now(); return; }
    if (Date.now() - this._g < 1500) {
      const page = PAGES.find((p) => p.keys === `g ${e.key}`);
      this._g = 0;
      if (page) { e.preventDefault(); router.go(page.id); }
    }
  }

  _search(e) {
    e.preventDefault();
    const q = new FormData(e.target).get('q').trim();
    router.go('memories', q ? { q } : {});
  }

  _navItem(item) {
    if (item.id) {
      const cur = this._route.page === item.id;
      return html`<li><a href=${router.href(item.id)} aria-current=${cur ? 'page' : nothing}>${item.label}
        <span class="keys" aria-hidden="true">${item.keys}</span></a></li>`;
    }
    if (item.old) {
      return html`<li><a href=${OLD} title="Opens the old dashboard; pick the ${item.label} tab there">${item.label}${chip('old')}</a></li>`;
    }
    return html`<li><span class="off">${item.label}${chip('coming')}</span></li>`;
  }

  _who() {
    const me = this._me;
    if (!me) return html`<div class="who"><span class="faint small">Sign-in not read yet</span></div>`;
    const how = { oauth: 'signed in by OAuth', api_key: 'using an API key', demo: 'demo mode: no sign-in' }[me.source] || me.source;
    return html`<div class="who">
      <span class="strong wrap-any">${me.name}</span>
      <span class="faint small">${me.role}, ${how}</span>
    </div>`;
  }

  _page() {
    const s = this._pageState;
    if (s === 'ok') return this._pageEl;
    if (s === 'loading') return loading('Loading page');
    if (s === 'missing') {
      return html`<div class="page"><h1>Page not found</h1>
        <p class="muted">There is no page at <span class="mono">${location.pathname}</span>.</p>
        <p><a href=${router.href('overview')}>Go to the Overview</a></p></div>`;
    }
    return errorState(s);
  }

  render() {
    const dark = this._theme === 'dark';
    return html`<div class="app">
      <nav class="nav" aria-label="Sections">
        <div class="brand"><b>Epimneme</b><span class="mono faint">admin</span></div>
        ${NAV.map(([group, items]) => html`<div>
          <div class="lbl">${group}</div>
          <ul>${items.map((i) => this._navItem(i))}</ul>
        </div>`)}
        ${this._who()}
      </nav>
      <div class="body">
        <header class="top">
          <span class="mono muted">/${this._route.page}</span>
          <form role="search" @submit=${this._search}>
            <label for="jump" class="lbl">Search memories</label>
            <input id="jump" name="q" class="in" type="search" placeholder="by meaning or keyword" autocomplete="off">
            <span class="chip mono" aria-hidden="true" title="Press / to search">/</span>
          </form>
          <a href=${OLD}>Old dashboard</a>
          <button class="btn" type="button" @click=${this._toggleTheme}
            aria-label=${dark ? 'Switch to the light theme' : 'Switch to the dark theme'}>${dark ? 'Light theme' : 'Dark theme'}</button>
        </header>
        ${this._signedOut ? html`<div class="banner" role="alert">
          <span>Your sign-in has expired, so the server is refusing requests.</span>
          <button class="btn" type="button" @click=${() => location.reload()}>Reload to sign in</button>
        </div>` : nothing}
        <main id="main" tabindex="-1">${this._page()}</main>
      </div>
    </div>`;
  }
}

customElements.define('ep-app', EpApp);
