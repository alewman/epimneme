// SPDX-License-Identifier: MIT
// Diagnostics: server health, totals, and the write pipeline's dedup counters.
// Read-only, as the old tab was. Refreshes every 10 s.
//
// The dedup counters live in each worker process's memory since it started,
// so with several workers a refresh may show another worker's counts. The
// page says so instead of adding them up.
//
// /api/admin/diagnostics (admin) adds what nothing else reports: the worker
// count, the answering worker's pid and uptime, the Postgres version and
// database size, the connection pool, and the embedding model and dimension.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href } from '../router.js';
import { chip, count, dataTable, resourceView } from '../ui.js';

const POLL_MS = 10000;
const pct = (n, of) => (of > 0 ? `${((n / of) * 100).toFixed(1)}%` : '—');
const bytes = (n) => {
  if (typeof n !== 'number') return '?';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0; let v = n;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(i ? 1 : 0)} ${units[i]}`;
};
const span = (s) => {
  if (typeof s !== 'number') return '?';
  if (s >= 86400) return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`;
  if (s >= 3600) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  return `${Math.floor(s / 60)} min`;
};

class EpDiagnostics extends EpPage {
  constructor() {
    super();
    this.health = new Resource(this);
    this.stats = new Resource(this);
    this.detailed = new Resource(this);   // admin only
    this.diag = new Resource(this);       // admin only
  }

  connectedCallback() {
    super.connectedCallback();
    this._loadAll();
    this.every(POLL_MS, () => this._loadAll(true));
  }

  _loadAll(quiet = false) {
    const signal = this.signal;
    const opts = { quiet };
    // /health answers 503 with a body when the database is down: show that body.
    this.health.load(async () => {
      try { return await api('/health', { signal }); } catch (e) {
        if (e.status === 503) return { status: 'unhealthy', error: e.message };
        throw e;
      }
    }, opts);
    this.stats.load(() => api('/api/stats', { signal }), opts);
    this.detailed.load(() => api('/api/stats/detailed', { signal }), opts);
    this.diag.load(() => api('/api/admin/diagnostics', { signal }), opts);
  }

  _adminOnly(res, what) {
    return res.state === 'error' && res.error.denied
      ? html`<p class="muted">${what} are for admin keys.</p>` : null;
  }

  _process() {
    return html`<section class="card card-pad" aria-labelledby="dg-proc">
      <h2 id="dg-proc">Workers</h2>
      ${this._adminOnly(this.diag, 'Worker facts') || resourceView(this.diag, (g) => html`<div class="pairs">
        <div><span class="muted">Worker processes</span><span>${g.workers.count ?? 'unknown'}</span></div>
        <div><span class="muted">This answer from</span><span class="mono">pid ${g.worker.pid}</span></div>
        <div><span class="muted">That worker up for</span><span title=${g.worker.started_at}>${span(g.worker.uptime_seconds)}</span></div>
        ${g.pool ? html`<div><span class="muted">Its connections</span><span>${count(g.pool.pool_size)} open, ${count(g.pool.pool_available)} idle, of ${count(g.pool.pool_max)}</span></div>
          ${g.pool.requests_waiting ? html`<div><span class="muted">Waiting for one</span><span>${chip(count(g.pool.requests_waiting), 'warn')}</span></div>` : nothing}` : nothing}
        ${g.activity && g.activity.shared ? html`<div><span class="muted">Activity events it dropped</span><span>${g.activity.dropped
          ? chip(count(g.activity.dropped), 'warn') : '0'}</span></div>` : nothing}
      </div>
      <p class="muted small">Workers counted by: ${g.workers.how}. Each refresh may be answered by another worker.</p>`,
      { label: 'Reading the workers' })}
    </section>`;
  }

  _database() {
    return html`<section class="card card-pad" aria-labelledby="dg-db">
      <h2 id="dg-db">Database and embeddings</h2>
      ${this._adminOnly(this.diag, 'Database facts') || resourceView(this.diag, (g) => {
        const db = g.database || {};
        const e = g.embedding || {};
        const mismatch = db.embedding_column_dim && e.dimension && db.embedding_column_dim !== e.dimension;
        return html`<div class="pairs">
          ${db.error ? html`<div><span class="muted">Database</span><span>${chip(db.error, 'bad', { long: true })}</span></div>` : html`
            <div><span class="muted">PostgreSQL</span><span class="mono">${db.version}</span></div>
            <div><span class="muted">pgvector</span><span class="mono">${db.pgvector || 'not installed'}</span></div>
            <div><span class="muted">Database size</span><span><span class="mono">${db.name}</span> ${bytes(db.size_bytes)}</span></div>`}
          <div><span class="muted">Embedding model</span><span class="mono wrap-any">${e.model || '?'}</span></div>
          <div><span class="muted">Backend</span><span>${e.backend || '?'} ${e.enabled ? chip('on', 'ok') : chip('off', 'warn')}</span></div>
          <div><span class="muted">Dimension</span><span>${e.dimension ?? '?'}${db.embedding_column_dim
            ? html` <span class="muted">(vector column ${db.embedding_column_dim})</span>` : nothing}</span></div>
        </div>
        ${mismatch ? html`<p role="alert">${chip('mismatch', 'bad')} The configured dimension differs from the vector column's width: writes with vectors will fail.</p>` : nothing}
        <p class="muted small">The model is the configured one; whether it loaded shows as Embeddings under Server.</p>`;
      }, { label: 'Reading the database' })}
    </section>`;
  }

  _health() {
    return html`<section class="card card-pad" aria-labelledby="dg-health">
      <h2 id="dg-health">Server</h2>
      ${resourceView(this.health, (h) => html`<div class="pairs">
        <div><span class="muted">Status</span><span>${h.status === 'healthy' ? chip('healthy', 'ok')
          : chip(h.status || 'unknown', 'bad')}</span></div>
        ${h.error ? html`<div><span class="muted">Error</span><span>${h.error}</span></div>` : nothing}
        <div><span class="muted">Version</span><span class="mono">${h.version || '?'}</span></div>
        <div><span class="muted">Database</span><span>${h.status === 'healthy' ? 'answering' : 'not answering'}</span></div>
        <div><span class="muted">Embeddings</span><span>${h.status !== 'healthy' ? '?'
          : h.embeddings ? chip('on', 'ok') : chip('off: keyword search only', 'warn')}</span></div>
      </div>`, { label: 'Checking /health' })}
    </section>`;
  }

  _totals() {
    const d = this.detailed.state === 'ok' ? this.detailed.data : null;
    return html`<section class="card card-pad" aria-labelledby="dg-totals">
      <h2 id="dg-totals">Totals</h2>
      ${resourceView(this.stats, (s) => html`<div class="pairs">
        <div><span class="muted">Memories</span><a href=${href('memories')}>${count(s.total_memories)}</a></div>
        <div><span class="muted">With a vector</span><span>${count(s.total_vectors)}</span></div>
        ${d ? html`<div><span class="muted">Obsolete, kept</span><span>${count(d.obsolete_memories)}</span></div>` : nothing}
        <div><span class="muted">Entities</span><span>${count(s.total_entities)}</span></div>
        <div><span class="muted">Projects</span><span>${count(s.total_projects)}</span></div>
        ${d ? html`<div><span class="muted">Sessions</span><span>${count(d.total_sessions)}</span></div>
          <div><span class="muted">Active API keys</span><span>${count(d.active_api_keys)}</span></div>` : nothing}
      </div>
      ${d ? nothing : html`<p class="muted small">Sessions, keys and obsolete counts are for admin keys.</p>`}`,
      { label: 'Reading totals' })}
    </section>`;
  }

  _dedup() {
    return html`<section class="card pane-main" aria-labelledby="dg-dedup">
      <div class="card-head"><h2 id="dg-dedup">Write pipeline: remember() calls</h2>${chip('this worker, since it started')}</div>
      ${resourceView(this.stats, (s) => {
        const x = s.dedup || {};
        const calls = x.remember_calls || 0;
        const sim = x.simhash_blocked || 0;
        const sem = x.semantic_blocked || 0;
        const conf = x.conflicts_surfaced || 0;
        const stored = calls - sim - sem;
        const rows = [
          { stage: 'Pass 1', what: 'Blocked as a duplicate by SimHash (same wording)', n: sim },
          { stage: 'Pass 2', what: 'Blocked as a duplicate by meaning (embedding similarity)', n: sem },
          { stage: 'Pass 3', what: 'Stored, with a possible conflict reported to the writer', n: conf },
          { stage: 'Result', what: 'Stored', n: stored },
        ];
        return html`${dataTable({
          label: 'Write pipeline counters',
          rows,
          rowHeader: 0,
          empty: '',
          columns: [
            { label: 'Stage', cell: (r) => r.stage },
            { label: 'What happened', cls: 'c-wide', cell: (r) => r.what },
            { label: 'Count', cls: 'c-num', cell: (r) => count(r.n) },
            { label: 'Of calls', cls: 'c-num', cell: (r) => pct(r.n, calls) },
          ],
        })}
        <div class="card-foot small"><span>${calls === 0
          ? 'No remember() call has reached this worker since it started, so there is nothing to read yet.'
          : `${count(calls)} calls; ${pct(sim + sem, calls)} were blocked as duplicates.`}
          Each worker counts on its own and a restart resets it, so a refresh may show another worker's numbers.</span></div>`;
      }, { label: 'Reading counters' })}
    </section>`;
  }

  _kinds() {
    return html`<section class="card pane-side" aria-labelledby="dg-kinds">
      <div class="card-head"><h2 id="dg-kinds">Live memories by kind</h2></div>
      ${this.detailed.state === 'error' && this.detailed.error.denied
        ? html`<div class="card-pad"><p class="muted">Counts by kind are for admin keys.</p></div>`
        : resourceView(this.detailed, (d) => {
          const by = Object.entries(d.memories_by_kind || {}).sort((a, b) => b[1] - a[1]);
          const total = by.reduce((a, [, n]) => a + n, 0);
          return dataTable({
            label: 'Memories by kind',
            rows: by,
            rowHeader: 0,
            empty: 'No live memories yet.',
            columns: [
              { label: 'Kind', cell: ([k]) => html`<a href=${href('memories', { kind: k })}>${k}</a>` },
              { label: 'Count', cls: 'c-num', cell: ([, n]) => count(n) },
              { label: 'Share', cls: 'c-num', cell: ([, n]) => pct(n, total) },
            ],
          });
        }, { label: 'Reading kinds' })}
    </section>`;
  }

  render() {
    return html`<div class="page">
      <div class="row base">
        <h1>Diagnostics</h1>
        <span class="muted">Read-only; refreshes every ${POLL_MS / 1000} s</span>
      </div>
      <div class="ops-grid">${this._health()}${this._totals()}${this._process()}${this._database()}</div>
      <div class="split">${this._dedup()}${this._kinds()}</div>
    </div>`;
  }
}

customElements.define('ep-diagnostics', EpDiagnostics);
