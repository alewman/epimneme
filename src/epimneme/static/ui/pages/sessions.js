// SPDX-License-Identifier: MIT
// Sessions: the ones still open (with a force-close), every session a page
// of 50 at a time, newest first, and one session's detail in a drawer.
// Address: /ui/sessions?older=24&offset=50&id=<session id>
// Both lists come from admin-only endpoints; a scoped key is told so. The
// drawer reads the session by id, so a link opens any session.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, truncate, dataTable, drawer, resourceView, toast, confirmDialog } from '../ui.js';

const PAGE = 50;
const OLDER = [['', 'any age'], ['1', 'over 1 hour'], ['24', 'over a day'], ['168', 'over a week']];

class EpSessions extends EpPage {
  static properties = { _busy: { state: true } };

  constructor() {
    super();
    this.projects = new Resource(this);   // Map id -> name
    this.open = new Resource(this);       // {sessions}
    this.recent = new Resource(this);     // {sessions, has_more, offset}
    this.one = new Resource(this);        // GET /api/sessions/{id}
    this._older = null;
    this._offset = null;
    this._id = null;
    this._busy = false;
  }

  connectedCallback() {
    super.connectedCallback();
    this.projects.load(async () => new Map((await api('/api/projects', { signal: this.signal })).projects
      .map((p) => [p.id, p.name])));
    this.every(60000, () => { this._loadOpen(true); this._loadRecent(true); });
  }

  willUpdate(changed) {
    if (!changed.has('query')) return;
    const older = this.query.older || '';
    if (older !== this._older) { this._older = older; this._loadOpen(); }
    const offset = Math.max(0, parseInt(this.query.offset || '0', 10) || 0);
    if (offset !== this._offset) { this._offset = offset; this._loadRecent(); }
    const id = this.query.id || null;
    if (id !== this._id) { this._id = id; if (id) this._loadOne(); }
  }

  _loadOne(quiet = false) {
    const id = this._id;
    return this.one.load(() => api(`/api/sessions/${encodeURIComponent(id)}`, { signal: this.signal }), { quiet });
  }

  _loadOpen(quiet = false) {
    return this.open.load(() => api('/api/admin/sessions/open', { signal: this.signal,
      params: { older_than_hours: this._older } }), { quiet });
  }

  _loadRecent(quiet = false) {
    const offset = this._offset || 0;
    return this.recent.load(async () => ({ offset, ...(await api('/api/admin/sessions', { signal: this.signal,
      params: { limit: PAGE, offset } })) }), { quiet });
  }

  _project(s) {
    const name = s.project_name || (this.projects.state === 'ok' ? this.projects.data.get(s.project_id) : null);
    if (name) return html`<a class="mono" href=${href('memories', { project: name })}>${name}</a>`;
    return html`<span class="muted">${s.project_id && !s.no_project ? 'unknown' : 'none'}</span>`;
  }

  _taskLink(s) {
    return html`<a class="title" href=${href('sessions', { ...this.query, id: s.id })}
      aria-expanded=${String(s.id === this.query.id)}>${truncate(s.task, 90) || '(no task given)'}</a>`;
  }

  async _close(s) {
    const ok = await confirmDialog({
      title: `Force-close session ${s.id.slice(0, 8)}?`,
      body: `"${truncate(s.task || 'no task', 80)}" is marked ended with the summary "Session force-closed by admin". The agent that opened it is not told; if it is still working, its own end call is then answered "already ended" and its summary and hand-off are not kept.`,
      confirmLabel: 'Force-close', danger: true,
    });
    if (!ok) return;
    this._busy = true;
    try {
      await api(`/api/admin/sessions/${encodeURIComponent(s.id)}/close`, { method: 'POST', body: { summary: 'Session force-closed by admin' } });
      toast('Session closed');
      await Promise.all([this._loadOpen(true), this._loadRecent(true), this._id ? this._loadOne(true) : null]);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _openCard() {
    const older = this.query.older || '';
    return html`<section class="card" aria-labelledby="so-h">
      <div class="card-head">
        <h2 id="so-h">Open sessions</h2>
        <span class="row tight">
          <label for="so-age" class="lbl">Started</label>
          <select id="so-age" class="in" @change=${(e) => setQuery({ older: e.target.value }, { replace: true })}>
            ${OLDER.map(([v, l]) => html`<option value=${v} ?selected=${v === older}>${l}</option>`)}
          </select>
        </span>
      </div>
      ${resourceView(this.open, (d) => dataTable({
        label: 'Open sessions',
        rows: d.sessions || [],
        selected: (s) => s.id === this.query.id,
        empty: older ? 'No session open that long. Pick a shorter age to see the rest.' : 'No session is open: every started session has been ended.',
        columns: [
          { label: 'Task', cls: 'c-wide', cell: (s) => this._taskLink(s) },
          { label: 'Project', cell: (s) => this._project(s) },
          { label: 'Started', cls: 'nowrap', cell: (s) => when(s.started_at) },
          { label: 'Action', cell: (s) => html`<button class="btn danger" type="button" ?disabled=${this._busy}
            @click=${() => this._close(s)} aria-label="Force-close session ${s.id.slice(0, 8)}">Force-close</button>` },
        ],
      }), { label: 'Reading open sessions' })}
      <div class="card-foot"><span>An open session was started and never ended: a finished agent that forgot to end it, or one still at work.</span></div>
    </section>`;
  }

  _recentCard() {
    return html`<section class="card" aria-labelledby="sr-h">
      <div class="card-head"><h2 id="sr-h">All sessions</h2><span class="muted small">newest started first, ${PAGE} a page</span></div>
      ${resourceView(this.recent, (d) => html`${dataTable({
        label: 'All sessions',
        rows: d.sessions || [],
        selected: (s) => s.id === this.query.id,
        empty: d.offset ? 'No sessions this far back.' : 'No session has been started yet. Agents start one with session_start.',
        columns: [
          { label: 'Task', cls: 'c-wide', cell: (s) => this._taskLink(s) },
          { label: 'Project', cell: (s) => this._project(s) },
          { label: 'Started', cls: 'nowrap', cell: (s) => when(s.started_at) },
          { label: 'Ended', cls: 'nowrap', cell: (s) => (s.ended_at ? when(s.ended_at) : chip('open', 'acc')) },
          { label: 'Summary', cell: (s) => (s.summary ? truncate(s.summary, 90) : html`<span class="muted">none</span>`) },
        ],
      })}
      <div class="card-foot">
        <span>${(d.sessions || []).length ? `${d.offset + 1} to ${d.offset + d.sessions.length}` : ''}</span>
        <span class="row tight">
          ${d.offset > 0 ? html`<a class="btn" href=${href('sessions', { ...this.query, offset: Math.max(0, d.offset - PAGE) || '', id: '' })}>Newer</a>` : nothing}
          ${d.has_more ? html`<a class="btn" href=${href('sessions', { ...this.query, offset: d.offset + PAGE, id: '' })}>Older</a>` : nothing}
        </span>
      </div>`, { label: 'Reading sessions' })}
    </section>`;
  }

  _drawer() {
    const id = this.query.id;
    if (!id) return nothing;
    const onClose = () => setQuery({ id: '' });
    const title = html`Session <span class="mono muted">${id.slice(0, 8)}</span>`;
    if (this.one.state !== 'ok') {
      return drawer({ id: 'sd-title', title, onClose,
        body: resourceView(this.one, () => nothing, { label: 'Reading the session' }) });
    }
    const s = this.one.data;
    const body = html`
      <p class="strong">${s.task || '(no task given)'}</p>
      <dl class="kv">
        <dt>Id</dt><dd class="mono">${s.id}</dd>
        <dt>Project</dt><dd>${this._project(s)}</dd>
        <dt>Started</dt><dd>${fullTime(s.started_at)}</dd>
        <dt>Ended</dt><dd>${s.ended_at ? fullTime(s.ended_at) : chip('still open', 'acc')}</dd>
      </dl>
      <div class="col">
        <h3 class="lbl">Summary</h3>
        ${s.summary ? html`<p class="pre">${s.summary}</p>` : html`<p class="muted">${s.ended_at ? 'None written.' : 'Written when the session ends.'}</p>`}
      </div>
      <div class="col">
        <h3 class="lbl">Hand-off</h3>
        ${s.handoff ? html`<p class="pre">${s.handoff}</p>` : html`<p class="muted">None written.</p>`}
      </div>`;
    const actions = !s.ended_at ? html`<button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._close(s)}>Force-close</button>` : nothing;
    return drawer({ id: 'sd-title', title, actions, body, onClose });
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Sessions</h1><span class="muted">An agent's working session: started, then ended with a summary and a hand-off.</span></div>
      <div class="split">
        <div class="stack pane-main">${this._openCard()}${this._recentCard()}</div>
        ${this._drawer()}
      </div>
    </div>`;
  }
}

customElements.define('ep-sessions', EpSessions);
