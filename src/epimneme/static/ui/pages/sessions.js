// SPDX-License-Identifier: MIT
// Sessions: the ones still open (with a force-close), the 50 most recent, and
// one session's detail in a drawer.
// Address: /ui/sessions?older=24&id=<session id>
// Both lists come from admin-only endpoints; a scoped key is told so.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, truncate, dataTable, drawer, resourceView, empty, toast, confirmDialog } from '../ui.js';

const OLDER = [['', 'any age'], ['1', 'over 1 hour'], ['24', 'over a day'], ['168', 'over a week']];

class EpSessions extends EpPage {
  static properties = { _busy: { state: true } };

  constructor() {
    super();
    this.projects = new Resource(this);   // Map id -> name
    this.open = new Resource(this);       // {sessions}
    this.recent = new Resource(this);     // [session]
    this._older = null;
    this._busy = false;
  }

  connectedCallback() {
    super.connectedCallback();
    this.projects.load(async () => new Map((await api('/api/projects', { signal: this.signal })).projects
      .map((p) => [p.id, p.name])));
    this._loadRecent();
    this.every(60000, () => { this._loadOpen(true); this._loadRecent(true); });
  }

  willUpdate(changed) {
    if (!changed.has('query')) return;
    const older = this.query.older || '';
    if (older !== this._older) { this._older = older; this._loadOpen(); }
  }

  _loadOpen(quiet = false) {
    return this.open.load(() => api('/api/admin/sessions/open', { signal: this.signal,
      params: { older_than_hours: this._older } }), { quiet });
  }

  _loadRecent(quiet = false) {
    return this.recent.load(async () => (await api('/api/stats/detailed', { signal: this.signal })).recent_sessions || [], { quiet });
  }

  _project(s) {
    const name = s.project_name || (this.projects.state === 'ok' ? this.projects.data.get(s.project_id) : null);
    if (name) return html`<a class="mono" href=${href('memories', { project: name })}>${name}</a>`;
    return html`<span class="muted">${s.project_id ? 'unknown' : 'none'}</span>`;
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
      await Promise.all([this._loadOpen(true), this._loadRecent(true)]);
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
      <div class="card-head"><h2 id="sr-h">Recent sessions</h2><span class="muted small">the 50 most recently started</span></div>
      ${resourceView(this.recent, (rows) => dataTable({
        label: 'Recent sessions',
        rows,
        selected: (s) => s.id === this.query.id,
        empty: 'No session has been started yet. Agents start one with session_start.',
        columns: [
          { label: 'Task', cls: 'c-wide', cell: (s) => this._taskLink(s) },
          { label: 'Project', cell: (s) => this._project(s) },
          { label: 'Started', cls: 'nowrap', cell: (s) => when(s.started_at) },
          { label: 'Ended', cls: 'nowrap', cell: (s) => (s.ended_at ? when(s.ended_at) : chip('open', 'acc')) },
          { label: 'Summary', cell: (s) => (s.summary ? truncate(s.summary, 90) : html`<span class="muted">none</span>`) },
        ],
      }), { label: 'Reading recent sessions' })}
    </section>`;
  }

  _drawer() {
    const id = this.query.id;
    if (!id) return nothing;
    const onClose = () => setQuery({ id: '' });
    const title = html`Session <span class="mono muted">${id.slice(0, 8)}</span>`;
    const recent = this.recent.state === 'ok' ? this.recent.data.find((s) => s.id === id) : null;
    const open = this.open.state === 'ok' ? (this.open.data.sessions || []).find((s) => s.id === id) : null;
    const s = recent || open;
    if (!s) {
      const waiting = this.recent.state === 'loading' || this.open.state === 'loading';
      return drawer({ id: 'sd-title', title, onClose,
        body: waiting ? html`<p class="muted">Reading sessions…</p>`
          : empty('This session is not among the 50 most recent or the open ones shown, and the server has no call to read one session by id.') });
    }
    const ended = recent ? recent.ended_at : null;
    const body = html`
      <p class="strong">${s.task || '(no task given)'}</p>
      <dl class="kv">
        <dt>Id</dt><dd class="mono">${s.id}</dd>
        <dt>Project</dt><dd>${this._project(s)}</dd>
        <dt>Started</dt><dd>${fullTime(s.started_at)}</dd>
        <dt>Ended</dt><dd>${ended ? fullTime(ended) : (recent || open ? chip('still open', 'acc') : html`<span class="muted">not known</span>`)}</dd>
      </dl>
      <div class="col">
        <h3 class="lbl">Summary</h3>
        ${recent && recent.summary ? html`<p class="pre">${recent.summary}</p>`
          : html`<p class="muted">${recent ? 'None written.' : 'Not shown for an open session outside the 50 most recent.'}</p>`}
      </div>
      <div class="col">
        <h3 class="lbl">Hand-off</h3>
        ${recent && recent.handoff ? html`<p class="pre">${recent.handoff}</p>` : html`<p class="muted">None written.</p>`}
      </div>`;
    const actions = !ended && open ? html`<button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._close(s)}>Force-close</button>` : nothing;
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
