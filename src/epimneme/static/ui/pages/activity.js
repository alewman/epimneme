// SPDX-License-Identifier: MIT
// Activity: the live event feed from /api/activity, with filters and a pause.
// Address: /ui/activity?types=write,forget&project=emu
//
// The feed is an in-memory ring buffer kept by each server worker process.
// With several workers each refresh may be answered by a different one, so
// the page says so rather than presenting the list as the whole server's log.
// The server scopes it: a non-admin key sees only events from its projects,
// and only an admin key gets the counters (stats).
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, count, dataTable, resourceView, truncate } from '../ui.js';

// The server's event types (activity.py EventType), in the order shown.
const TYPES = ['write', 'recall', 'session', 'entity', 'reflect', 'dedup', 'forget', 'conflict', 'handoff'];
const TONE = { write: 'ok', forget: 'bad', conflict: 'warn' };
const LIMIT = 200;
const POLL_MS = 5000;

function typesOf(query) {
  return (query.types || '').split(',').map((t) => t.trim()).filter((t) => TYPES.includes(t));
}

class EpActivity extends EpPage {
  static properties = { _paused: { state: true } };

  constructor() {
    super();
    this.projects = new Resource(this);
    this.feed = new Resource(this);
    this._key = null;
    this._paused = false;
  }

  connectedCallback() {
    super.connectedCallback();
    this.projects.load(async () => (await api('/api/projects', { signal: this.signal })).projects
      .map((p) => p.name).sort());
    this.every(POLL_MS, () => { if (!this._paused) this._load(true); });
  }

  willUpdate(changed) {
    if (!changed.has('query')) return;
    const key = JSON.stringify([typesOf(this.query).join(','), this.query.project || '']);
    if (key !== this._key) { this._key = key; this._load(); }
  }

  _load(quiet = false) {
    const types = typesOf(this.query);
    const project = this.query.project || '';
    return this.feed.load(() => api('/api/activity', { signal: this.signal,
      params: { limit: LIMIT, types: types.join(','), project } }), { quiet });
  }

  _togglePause() {
    this._paused = !this._paused;
    if (!this._paused) this._load(true);
  }

  _toggleType(t) {
    const on = typesOf(this.query);
    const next = on.includes(t) ? on.filter((x) => x !== t) : [...on, t];
    // Every type picked is the same as none picked: keep the address short.
    setQuery({ types: next.length === TYPES.length ? '' : TYPES.filter((x) => next.includes(x)).join(',') }, { replace: true });
  }

  _filters() {
    const q = this.query;
    const on = typesOf(q);
    const names = this.projects.state === 'ok' ? this.projects.data : [];
    return html`<div class="card card-pad">
      <div class="row">
        <span class="lbl" id="act-types">Event types</span>
        <div class="row tight" role="group" aria-labelledby="act-types">
          <a class="btn" href=${href('activity', { ...q, types: '' })} aria-current=${on.length === 0 ? 'true' : nothing}>all</a>
          ${TYPES.map((t) => html`<button class="btn mono" type="button" aria-pressed=${String(on.includes(t))}
            @click=${() => this._toggleType(t)}>${t}</button>`)}
        </div>
      </div>
      <div class="row">
        <label for="act-proj" class="lbl">Project</label>
        <select id="act-proj" class="in" @change=${(e) => setQuery({ project: e.target.value }, { replace: true })}>
          <option value="" ?selected=${!q.project}>all you can read</option>
          ${names.map((n) => html`<option value=${n} ?selected=${n === q.project}>${n}</option>`)}
          ${q.project && !names.includes(q.project) ? html`<option value=${q.project} selected>${q.project}</option>` : nothing}
        </select>
        <span class="push row tight">
          <span role="status">${this._paused ? chip('paused', 'warn') : chip(`live, every ${POLL_MS / 1000} s`, 'ok')}</span>
          <button class="btn" type="button" aria-pressed=${String(this._paused)} @click=${() => this._togglePause()}>
            ${this._paused ? 'Resume' : 'Pause'}</button>
        </span>
      </div>
    </div>`;
  }

  _stats(s) {
    if (!s) {
      return html`<p class="muted small">Counters are shown to admin keys only. You see events from the projects your key can read.</p>`;
    }
    const by = Object.entries(s.by_type || {}).sort((a, b) => b[1] - a[1]);
    const up = s.uptime_seconds || 0;
    const upText = up >= 86400 ? `${Math.floor(up / 86400)} d` : up >= 3600 ? `${Math.floor(up / 3600)} h` : `${Math.floor(up / 60)} min`;
    return html`<div class="pairs">
      <div><span class="muted">Events per minute</span><span>${typeof s.events_per_minute === 'number' ? s.events_per_minute.toFixed(1) : '?'}</span></div>
      <div><span class="muted">In this worker's buffer</span><span>${count(s.buffer_size)} of ${count(s.buffer_capacity)}</span></div>
      <div><span class="muted">Events since it started</span><span>${count(s.total_events)}</span></div>
      <div><span class="muted">Worker up for</span><span>${upText}</span></div>
    </div>
    ${by.length ? html`<div class="row tight">${by.map(([t, n]) => chip(`${t} ${count(n)}`, TONE[t] || '', { mono: true }))}</div>` : nothing}`;
  }

  _table(d) {
    const q = this.query;
    const filtered = typesOf(q).length > 0 || !!q.project;
    return dataTable({
      label: 'Activity events',
      rows: d.events || [],
      empty: filtered ? 'No event matches these filters in the buffer this worker holds. Clear the filters, or wait: the list refreshes on its own.'
        : 'No event in this worker\'s buffer yet. Events appear as agents write, recall and track entities; a restart clears the buffer.',
      columns: [
        { label: 'When', cls: 'nowrap', cell: (e) => when(e.ts) },
        { label: 'Type', cell: (e) => chip(e.type, TONE[e.type] || '', { mono: true }) },
        { label: 'Project', cell: (e) => (e.project ? html`<a class="mono" href=${href('activity', { ...q, project: e.project })}>${e.project}</a>`
          : html`<span class="muted">none</span>`) },
        { label: 'Event', cls: 'c-wide', cell: (e) => html`<div class="col tight">
          <span class="wrap-any">${e.summary || ''}</span>
          ${e.detail ? html`<span class="mono muted wrap-any" title=${e.detail}>${truncate(e.detail, 200)}</span>` : nothing}
        </div>` },
        { label: 'Memory', cell: (e) => (e.memory_id ? html`<a class="mono" href=${href('memories', { id: e.memory_id })}>${String(e.memory_id).slice(0, 8)}</a>` : nothing) },
      ],
    });
  }

  render() {
    return html`<div class="page">
      <div class="row base">
        <h1>Activity</h1>
        <span class="muted">What the server's tools did, newest first</span>
      </div>
      <p class="ops-note prose">This is one server worker's in-memory buffer, not a log. The server runs several worker
        processes, each with its own buffer; each refresh may be answered by a different one, so rows can come and go
        between refreshes without anything new happening. A restart clears it. No event records which agent or key caused it (the server never fills that in).</p>
      ${this._filters()}
      <div class="split">
        <section class="card pane-main" aria-label="Events">
          ${resourceView(this.feed, (d) => html`${this._table(d)}
            <div class="card-foot small"><span>${count((d.events || []).length)} shown, newest first; at most ${LIMIT} per refresh.</span></div>`,
            { label: 'Reading activity' })}
        </section>
        <section class="card card-pad pane-side" aria-labelledby="act-stats">
          <h2 id="act-stats">This worker</h2>
          ${resourceView(this.feed, (d) => this._stats(d.stats), { label: 'Reading counters' })}
        </section>
      </div>
    </div>`;
  }
}

customElements.define('ep-activity', EpActivity);
