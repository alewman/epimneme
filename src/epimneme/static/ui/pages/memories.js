// SPDX-License-Identifier: MIT
// Memories: browse the most recent, or search; one memory opens in a drawer.
// Address: /ui/memories?q=log+mode&project=emu&all=1&kind=fact&pinned=1&offset=50&id=<memory id>
// all=1 searches every project the key may read (with no project, search covers only the
// memories in no project). pinned=1 filters on the server when browsing; a search has no
// pinned filter on the server, so there it filters the page shown.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, truncate, dataTable, drawer, resourceView, errorState, loading, toast, confirmDialog } from '../ui.js';

const KINDS = ['fact', 'decision', 'observation', 'procedure', 'pattern', 'preference', 'issue'];
const PAGE = 50;
const LIST_KEYS = ['q', 'project', 'all', 'kind', 'pinned', 'offset'];   // a change in these refetches; id does not

class EpMemories extends EpPage {
  static properties = {
    _editing: { state: true },
    _busy: { state: true },
  };

  constructor() {
    super();
    this.projects = new Resource(this);   // [{id, name}]
    this.list = new Resource(this);       // {rows, hasMore, mode}
    this.detail = new Resource(this);     // {memory, versions}: GET /api/memories/{id} and its versions
    this._listKey = null;
    this._detailId = null;
    this._editing = false;
    this._busy = false;
  }

  connectedCallback() {
    super.connectedCallback();
    this.projects.load(async () => (await api('/api/projects', { signal: this.signal })).projects
      .map((p) => ({ id: p.id, name: p.name })).sort((a, b) => a.name.localeCompare(b.name)));
  }

  willUpdate(changed) {
    if (!changed.has('query')) return;
    const key = JSON.stringify(LIST_KEYS.map((k) => this.query[k] || ''));
    if (key !== this._listKey) { this._listKey = key; this._loadList(); }
    const id = this.query.id || null;
    if (id !== this._detailId) {
      this._detailId = id;
      this._editing = false;
      if (id) this._loadDetail(id);
    }
  }

  _loadDetail(id, quiet = false) {
    // A reload after pin or edit must not land on a different memory the
    // user has opened since (it would show A's data under B's title and act
    // on A): only the open memory is loaded.
    if (id !== this._detailId) return Promise.resolve();
    const path = `/api/memories/${encodeURIComponent(id)}`;
    return this.detail.load(async () => {
      const [memory, v] = await Promise.all([api(path, { signal: this.signal }), api(`${path}/versions`, { signal: this.signal })]);
      return { memory, versions: v.versions || [] };
    }, { quiet });
  }

  _loadList(quiet = false) {
    const q = this.query;
    const offset = Math.max(0, parseInt(q.offset || '0', 10) || 0);
    return this.list.load(async () => {
      if (q.q) {
        const all = q.all && !q.project;
        const r = await api('/api/memories/search', { signal: this.signal,
          params: { query: q.q, project: q.project, all_projects: all ? 'true' : '', kind: q.kind, limit: PAGE, offset, update_access: false } });
        return { mode: 'search', rows: r.results || [], hasMore: !!r.has_more, offset };
      }
      const r = await api('/api/memories/recent', { signal: this.signal,
        params: { project: q.project, kind: q.kind, pinned: q.pinned ? 'true' : '', limit: PAGE, offset } });
      return { mode: 'recent', rows: r.memories || [], hasMore: (r.count ?? 0) >= PAGE, offset };
    }, { quiet });
  }

  // A row from a search over every project, and GET /api/memories/{id}, carry
  // the project's name (null: no project); others carry only its id.
  _projectOf(m) {
    if ('project' in m) return m.project;
    return this._projectName(m.project_id);
  }

  _projectName(id) {
    if (!id) return null;
    const p = this.projects.state === 'ok' ? this.projects.data.find((x) => x.id === id) : null;
    return p ? p.name : null;
  }

  _by(m) {
    return m.written_by ? html`<span class="mono">${m.written_by}</span>`
      : html`<span title="Written before the server recorded written_by">${chip('unknown')}</span>`;
  }

  _filters() {
    const q = this.query;
    const submit = (e) => {
      e.preventDefault();
      setQuery({ q: new FormData(e.target).get('q').trim(), offset: '', id: '' });
    };
    const kind = q.kind || '';
    return html`<div class="card card-pad">
      <form class="row" role="search" @submit=${submit}>
        <label for="mq" class="lbl">Search</label>
        <input id="mq" name="q" class="in grow" type="search" .value=${q.q || ''} placeholder="Leave empty to browse the most recent">
        <button class="btn" type="submit">Search</button>
        <label for="mproj" class="lbl">Project</label>
        <select id="mproj" class="in" @change=${(e) => setQuery({ project: e.target.value, all: '', offset: '', id: '' })}>
          <option value="" ?selected=${!q.project}>${q.q ? (q.all ? 'every project' : 'memories in no project') : 'all projects'}</option>
          ${(this.projects.data || []).map((p) => html`<option value=${p.name} ?selected=${p.name === q.project}>${p.name}</option>`)}
          ${q.project && !(this.projects.data || []).some((p) => p.name === q.project) ? html`<option value=${q.project} selected>${q.project}</option>` : nothing}
        </select>
      </form>
      <div class="row">
        <div class="row tight" role="group" aria-label="Kind">
          ${['', ...KINDS].map((k) => html`<a class="btn" href=${href('memories', { ...q, kind: k, offset: '', id: '' })}
            aria-current=${k === kind ? 'true' : nothing}>${k || 'all'}</a>`)}
        </div>
        <button class="btn" type="button" aria-pressed=${String(!!q.pinned)}
          title=${q.q ? 'A search filters the rows on this page' : 'Only pinned memories'}
          @click=${() => setQuery({ pinned: q.pinned ? '' : '1', offset: '' }, { replace: true })}>Pinned only</button>
        ${q.q ? html`<button class="btn" type="button" aria-pressed=${String(!!(q.all && !q.project))}
          title="Search every project you can read, not only the memories in no project"
          @click=${() => setQuery({ all: q.all && !q.project ? '' : '1', project: '', offset: '', id: '' }, { replace: true })}>Search all projects</button>` : nothing}
      </div>
    </div>`;
  }

  _results(d) {
    const q = this.query;
    // Browsing filters pinned on the server; a search filters the page shown.
    const pageFilter = q.pinned && d.mode === 'search';
    const rows = pageFilter ? d.rows.filter((m) => m.pinned) : d.rows;
    const table = dataTable({
      label: 'Memories',
      rows,
      selected: (m) => m.id === q.id,
      empty: d.rows.length ? 'No pinned memory among these search results. In a search, Pinned only filters the page shown.'
        : (q.q ? (q.project || q.all ? 'Nothing matches that search. Try other words, or clear the filters.'
          : 'Nothing matches among memories that belong to no project. Pick a project, or Search all projects.')
          : (q.pinned ? 'No pinned memory here.' : 'No memories here yet.')),
      columns: [
        { label: 'Memory', cls: 'c-wide', cell: (m) => html`<div class="col tight">
          <a class="title" href=${href('memories', { ...q, id: m.id })} aria-expanded=${String(m.id === q.id)}>${truncate(m.subject || m.content, 160) || '(empty)'}</a>
          <div class="row tight">
            ${m.pinned ? chip('pinned', 'acc') : nothing}
            ${(m.tags || []).slice(0, 6).map((t) => chip(t, '', { mono: true, long: true }))}
            ${(m.tags || []).length > 6 ? html`<span class="faint small">+${m.tags.length - 6}</span>` : nothing}
          </div></div>` },
        { label: 'Kind', cell: (m) => m.kind },
        { label: 'Project', cell: (m) => {
          const n = this._projectOf(m);
          return n ? html`<span class="mono">${n}</span>` : html`<span class="muted">${m.project_id && !('project' in m) ? 'unknown' : 'none'}</span>`;
        } },
        { label: 'Written by', cls: 'nowrap', cell: (m) => this._by(m) },
        { label: 'Created', cls: 'nowrap', cell: (m) => when(m.created_at) },
        ...(d.mode === 'search' ? [{ label: 'Score', cls: 'c-num', cell: (m) => (typeof m.score === 'number' ? m.score.toFixed(3) : '') }] : []),
      ],
    });
    const page = (delta) => href('memories', { ...q, offset: Math.max(0, d.offset + delta) || '', id: '' });
    return html`${table}
      <div class="card-foot">
        <span>${rows.length} shown${pageFilter ? ` of ${d.rows.length} on this page` : ''}, from ${d.offset + 1}${d.mode === 'search' ? ', best match first' : ', newest first'}</span>
        <span class="row tight">
          ${d.offset > 0 ? html`<a class="btn" href=${page(-PAGE)}>${d.mode === 'search' ? 'Previous' : 'Newer'}</a>` : nothing}
          ${d.hasMore ? html`<a class="btn" href=${page(PAGE)}>${d.mode === 'search' ? 'Next' : 'Older'}</a>` : nothing}
        </span>
      </div>`;
  }

  // ── detail drawer ──

  _close = () => { setQuery({ id: '' }); };

  async _act(fn, okText) {
    this._busy = true;
    try {
      await fn();
      toast(okText);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _pin(m) {
    return this._act(async () => {
      await api(`/api/memories/${encodeURIComponent(m.id)}/${m.pinned ? 'unpin' : 'pin'}`, { method: 'POST' });
      await Promise.all([this._loadList(true), this._loadDetail(m.id, true)]);
    }, m.pinned ? 'Unpinned' : 'Pinned');
  }

  async _forget(m) {
    const ok = await confirmDialog({
      title: `Forget memory ${m.id.slice(0, 8)}?`,
      body: 'It is marked obsolete and stops appearing in search and recall. It is not erased: purging obsolete rows is a separate admin action.',
      confirmLabel: 'Forget', danger: true,
    });
    if (!ok) return;
    await this._act(async () => {
      await api(`/api/memories/${encodeURIComponent(m.id)}`, { method: 'DELETE', params: { reason: 'forgotten from the admin UI' } });
      setQuery({ id: '' }, { replace: true });
      await this._loadList(true);
    }, 'Forgotten');
  }

  async _saveEdit(e, m) {
    e.preventDefault();
    const content = new FormData(e.target).get('content').trim();
    if (!content || content === m.content) { this._editing = false; return; }
    await this._act(async () => {
      const r = await api(`/api/memories/${encodeURIComponent(m.id)}`, { method: 'PUT', body: { content } });
      this._editing = false;
      await this._loadList(true);
      // An edit makes a new version with a new id (pin kept): follow it.
      if (r && r.id) setQuery({ id: r.id }, { replace: true });
      else await this._loadDetail(m.id, true);
    }, 'Saved as a new version');
  }

  _drawer() {
    const id = this.query.id;
    if (!id) return nothing;
    const row = this.list.state === 'ok' ? this.list.data.rows.find((m) => m.id === id) : null;
    // GET /api/memories/{id} is the memory as stored (project, writer, pin),
    // whether or not it is among the rows listed. While it loads, a listed
    // row stands in; nothing can be changed until it has arrived.
    const loaded = this.detail.state === 'ok' ? this.detail.data.memory : null;
    const full = loaded && loaded.id === id ? loaded : null;
    const m = full || row;
    const title = html`Memory <span class="mono muted">${id.slice(0, 8)}</span>`;
    if (!m) {
      return drawer({ id: 'md-title', title, onClose: this._close,
        body: this.detail.state === 'error' ? errorState(this.detail.error, () => this.detail.reload()) : loading('Reading the memory') });
    }
    const project = this._projectOf(m);
    const current = full && !full.obsolete;
    const actions = current ? html`
      <button class="btn" type="button" aria-pressed=${String(!!full.pinned)} ?disabled=${this._busy} @click=${() => this._pin(full)}>${full.pinned ? 'Unpin' : 'Pin'}</button>
      <button class="btn" type="button" aria-pressed=${String(this._editing)} ?disabled=${this._busy} @click=${() => { this._editing = !this._editing; }}>Edit</button>
      <button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._forget(full)}>Forget</button>` : nothing;
    const body = html`
      ${this._editing && current ? html`<form class="col" @submit=${(e) => this._saveEdit(e, full)}>
          <label for="med" class="lbl">Content</label>
          <textarea id="med" name="content" class="in" rows="8" .value=${full.content} required></textarea>
          <div class="row"><button class="btn pri" type="submit" ?disabled=${this._busy}>Save as a new version</button>
            <button class="btn" type="button" @click=${() => { this._editing = false; }}>Cancel</button></div>
        </form>`
        : html`${m.subject ? html`<p class="strong">${m.subject}</p>` : nothing}<p class="pre">${m.content}</p>`}
      ${full && full.obsolete ? html`<p class="row tight">${chip('obsolete', 'warn')}
        <span class="muted">${full.current_id ? 'An older version, or forgotten.' : 'Forgotten, or replaced by another memory.'}</span>
        ${full.current_id && full.current_id !== id ? html`<a href=${href('memories', { ...this.query, id: full.current_id })}>Open the current version</a>` : nothing}</p>` : nothing}
      <dl class="kv">
        <dt>Id</dt><dd class="mono">${m.id}</dd>
        <dt>Kind</dt><dd>${m.kind}</dd>
        <dt>Project</dt><dd>${project ? html`<a class="mono" href=${href('memories', { project })}>${project}</a>` : html`<span class="muted">none</span>`}</dd>
        <dt>Written by</dt><dd>${this._by(m)} <span class="muted small">${m.written_by ? 'set by the server from the key' : ''}</span></dd>
        <dt>Pinned</dt><dd>${m.pinned ? chip('pinned', 'acc') : html`<span class="muted">no</span>`}</dd>
        <dt>Confidence</dt><dd>${typeof m.confidence === 'number' ? m.confidence.toFixed(2) : 'not set'}</dd>
        <dt>Version</dt><dd>${m.version ?? 1}${full && full.versions > 1 ? html` <span class="muted">of ${full.versions}</span>` : nothing}</dd>
        <dt>Created</dt><dd>${fullTime(m.created_at)}</dd>
        <dt>Tags</dt><dd class="row tight">${(m.tags || []).length ? m.tags.map((t) => chip(t, '', { mono: true, long: true })) : html`<span class="muted">none</span>`}</dd>
      </dl>
      <div class="col">
        <h3 class="lbl">Versions</h3>
        ${resourceView(this.detail, (d) => (d.versions || []).length ? html`<ol class="versions">
          ${[...d.versions].sort((a, b) => (b.version || 0) - (a.version || 0)).map((v) => html`<li>
            <details><summary>${chip(v.id === id ? `v${v.version} shown` : `v${v.version}`, v.id === id ? 'acc' : '')}
              <span class="muted">${fullTime(v.created_at)}</span></summary>
              <p class="pre">${v.content}</p>
              ${v.id === id ? nothing : html`<a href=${href('memories', { ...this.query, id: v.id })}>Open this version</a>`}
            </details></li>`)}</ol>` : html`<p class="muted">No versions recorded.</p>`, { label: 'Reading versions' })}
      </div>`;
    return drawer({ id: 'md-title', title, actions, body, onClose: this._close });
  }

  render() {
    const q = this.query;
    return html`<div class="page">
      <div class="row base">
        <h1>Memories</h1>
        <span class="muted">${q.q ? `Searching by meaning and keyword ${q.project ? `in ${q.project}` : (q.all ? 'in every project you can read' : 'in memories with no project')}`
          : 'Browsing the most recent'}</span>
      </div>
      ${this._filters()}
      <div class="split">
        <section class="card pane-main" aria-label="Results">
          ${resourceView(this.list, (d) => this._results(d), { label: q.q ? 'Searching' : 'Reading memories' })}
        </section>
        ${this._drawer()}
      </div>
    </div>`;
  }
}

customElements.define('ep-memories', EpMemories);
