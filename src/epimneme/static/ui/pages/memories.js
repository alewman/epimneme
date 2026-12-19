// SPDX-License-Identifier: MIT
// Memories: browse the most recent, or search; one memory opens in a drawer.
// Address: /ui/memories?q=log+mode&project=emu&kind=fact&pinned=1&offset=50&id=<memory id>
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, truncate, dataTable, drawer, resourceView, errorState, loading, toast, confirmDialog } from '../ui.js';

const KINDS = ['fact', 'decision', 'observation', 'procedure', 'pattern', 'preference', 'issue'];
const PAGE = 50;
const LIST_KEYS = ['q', 'project', 'kind', 'offset'];   // a change in these refetches; pinned and id do not

class EpMemories extends EpPage {
  static properties = {
    _editing: { state: true },
    _busy: { state: true },
  };

  constructor() {
    super();
    this.projects = new Resource(this);   // [{id, name}]
    this.list = new Resource(this);       // {rows, hasMore, mode}
    this.detail = new Resource(this);     // {versions}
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
      if (id) this.detail.load(() => api(`/api/memories/${encodeURIComponent(id)}/versions`, { signal: this.signal }));
    }
  }

  _loadList(quiet = false) {
    const q = this.query;
    const offset = Math.max(0, parseInt(q.offset || '0', 10) || 0);
    return this.list.load(async () => {
      if (q.q) {
        const r = await api('/api/memories/search', { signal: this.signal,
          params: { query: q.q, project: q.project, kind: q.kind, limit: PAGE, offset, update_access: false } });
        return { mode: 'search', rows: r.results || [], hasMore: !!r.has_more, offset };
      }
      const r = await api('/api/memories/recent', { signal: this.signal,
        params: { project: q.project, kind: q.kind, limit: PAGE, offset } });
      return { mode: 'recent', rows: r.memories || [], hasMore: (r.count ?? 0) >= PAGE, offset };
    }, { quiet });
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
        <select id="mproj" class="in" @change=${(e) => setQuery({ project: e.target.value, offset: '', id: '' })}>
          <option value="" ?selected=${!q.project}>${q.q ? 'memories in no project' : 'all projects'}</option>
          ${(this.projects.data || []).map((p) => html`<option value=${p.name} ?selected=${p.name === q.project}>${p.name}</option>`)}
          ${q.project && !(this.projects.data || []).some((p) => p.name === q.project) ? html`<option value=${q.project} selected>${q.project}</option>` : nothing}
        </select>
      </form>
      <div class="row">
        <div class="row tight" role="group" aria-label="Kind">
          ${['', ...KINDS].map((k) => html`<a class="btn" href=${href('memories', { ...q, kind: k, offset: '', id: '' })}
            aria-current=${k === kind ? 'true' : nothing}>${k || 'all'}</a>`)}
        </div>
        <button class="btn" type="button" aria-pressed=${String(!!q.pinned)} title="Filters the rows on this page"
          @click=${() => setQuery({ pinned: q.pinned ? '' : '1' }, { replace: true })}>Pinned only</button>
      </div>
    </div>`;
  }

  _results(d) {
    const q = this.query;
    const rows = q.pinned ? d.rows.filter((m) => m.pinned) : d.rows;
    const table = dataTable({
      label: 'Memories',
      rows,
      selected: (m) => m.id === q.id,
      empty: d.rows.length ? 'No pinned memory among these rows. Pinned only filters the page shown, not the whole store.'
        : (q.q ? (q.project ? 'Nothing matches that search. Try other words, or clear the filters.'
          : 'Nothing matches among memories that belong to no project. Pick a project above to search inside it.')
          : 'No memories here yet.'),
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
          const n = this._projectName(m.project_id);
          return n ? html`<span class="mono">${n}</span>` : html`<span class="muted">${m.project_id ? 'unknown' : 'none'}</span>`;
        } },
        { label: 'Written by', cls: 'nowrap', cell: (m) => this._by(m) },
        { label: 'Created', cls: 'nowrap', cell: (m) => when(m.created_at) },
        ...(d.mode === 'search' ? [{ label: 'Score', cls: 'c-num', cell: (m) => (typeof m.score === 'number' ? m.score.toFixed(3) : '') }] : []),
      ],
    });
    const page = (delta) => href('memories', { ...q, offset: Math.max(0, d.offset + delta) || '', id: '' });
    return html`${table}
      <div class="card-foot">
        <span>${rows.length} shown${q.pinned ? ` of ${d.rows.length} on this page` : ''}, from ${d.offset + 1}${d.mode === 'search' ? ', best match first' : ', newest first'}</span>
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
      await this._loadList(true);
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
      // An edit makes a new version with a new id: follow it.
      if (r && r.id) setQuery({ id: r.id }, { replace: true });
    }, 'Saved as a new version');
  }

  _drawer() {
    const id = this.query.id;
    if (!id) return nothing;
    const row = this.list.state === 'ok' ? this.list.data.rows.find((m) => m.id === id) : null;
    const versions = this.detail.state === 'ok' ? (this.detail.data.versions || []) : [];
    // Opened from a link, the memory may not be in the rows shown: the
    // versions call still has its text, but not its project, writer or pin.
    const fromVersions = versions.find((v) => v.id === id) || null;
    const m = row || fromVersions;
    const title = html`Memory <span class="mono muted">${id.slice(0, 8)}</span>`;
    if (!m) {
      return drawer({ id: 'md-title', title, onClose: this._close,
        body: this.detail.state === 'error' ? errorState(this.detail.error, () => this.detail.reload()) : loading('Reading the memory') });
    }
    const project = row ? this._projectName(row.project_id) : null;
    const actions = row ? html`
      <button class="btn" type="button" aria-pressed=${String(!!row.pinned)} ?disabled=${this._busy} @click=${() => this._pin(row)}>${row.pinned ? 'Unpin' : 'Pin'}</button>
      <button class="btn" type="button" aria-pressed=${String(this._editing)} ?disabled=${this._busy} @click=${() => { this._editing = !this._editing; }}>Edit</button>
      <button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._forget(row)}>Forget</button>` : nothing;
    const body = html`
      ${this._editing && row ? html`<form class="col" @submit=${(e) => this._saveEdit(e, row)}>
          <label for="med" class="lbl">Content</label>
          <textarea id="med" name="content" class="in" rows="8" .value=${row.content} required></textarea>
          <div class="row"><button class="btn pri" type="submit" ?disabled=${this._busy}>Save as a new version</button>
            <button class="btn" type="button" @click=${() => { this._editing = false; }}>Cancel</button></div>
        </form>`
        : html`${m.subject ? html`<p class="strong">${m.subject}</p>` : nothing}<p class="pre">${m.content}</p>`}
      <dl class="kv">
        <dt>Id</dt><dd class="mono">${m.id}</dd>
        <dt>Kind</dt><dd>${m.kind}</dd>
        ${row ? html`<dt>Project</dt><dd>${project ? html`<a class="mono" href=${href('memories', { project })}>${project}</a>` : html`<span class="muted">none</span>`}</dd>
          <dt>Written by</dt><dd>${this._by(row)} <span class="muted small">${row.written_by ? 'set by the server from the key' : ''}</span></dd>` : nothing}
        <dt>Confidence</dt><dd>${typeof m.confidence === 'number' ? m.confidence.toFixed(2) : 'not set'}</dd>
        <dt>Version</dt><dd>${m.version ?? 1}</dd>
        <dt>Created</dt><dd>${fullTime(m.created_at)}</dd>
        <dt>Tags</dt><dd class="row tight">${(m.tags || []).length ? m.tags.map((t) => chip(t, '', { mono: true, long: true })) : html`<span class="muted">none</span>`}</dd>
      </dl>
      ${row ? nothing : html`<p class="muted small">Opened by id: it is not among the rows listed, so its project, writer and pin are not shown and it cannot be changed from here.</p>`}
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
        <span class="muted">${q.q ? 'Searching by meaning and keyword' : 'Browsing the most recent'}</span>
        ${q.q && !q.project ? chip('Search covers one project at a time: with none picked, only memories in no project', 'warn', { long: true }) : nothing}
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
