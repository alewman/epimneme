// SPDX-License-Identifier: MIT
// Diagnostics: server health, totals, and the write pipeline's dedup counters.
// Read-only, as the old tab was. Refreshes every 10 s.
//
// The dedup counters live in each worker process's memory since it started,
// so with several workers a refresh may show another worker's counts. The
// page says so instead of adding them up.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href } from '../router.js';
import { chip, count, dataTable, resourceView } from '../ui.js';

const POLL_MS = 10000;
const pct = (n, of) => (of > 0 ? `${((n / of) * 100).toFixed(1)}%` : '—');

class EpDiagnostics extends EpPage {
  constructor() {
    super();
    this.health = new Resource(this);
    this.stats = new Resource(this);
    this.detailed = new Resource(this);   // admin only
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
      <div class="ops-grid">${this._health()}${this._totals()}
        <section class="card card-pad" aria-labelledby="dg-gap">
          <h2 id="dg-gap">Not reported by the server</h2>
          <p class="muted prose">The server does not expose its worker count, uptime per worker, database version or size,
            connection pool, or which embedding model is loaded, so this page cannot show them.</p>
        </section>
      </div>
      <div class="split">${this._dedup()}${this._kinds()}</div>
    </div>`;
  }
}

customElements.define('ep-diagnostics', EpDiagnostics);
