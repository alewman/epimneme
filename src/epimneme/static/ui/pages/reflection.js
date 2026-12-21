// SPDX-License-Identifier: MIT
// Reflection: the scheduled compaction of memory (fade-out GC, consolidation
// of near-duplicates, conflict resolution): what the last runs did, when the
// next is due, a "run now", and the purge of obsolete memories.
// Address: /ui/reflection
// Everything here is admin-only on the server.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { chip, when, fullTime, count, dataTable, resourceView, toast, confirmDialog } from '../ui.js';

const num = (v, fallback = 'not set') => (v === undefined || v === null || v === '' ? fallback : String(v));
const secs = (s) => (typeof s === 'number' ? `${s.toFixed(1)} s` : '');

class EpReflection extends EpPage {
  static properties = { _busy: { state: true }, _purged: { state: true } };

  constructor() {
    super();
    this.status = new Resource(this);
    this._busy = false;
    this._purged = null;
  }

  connectedCallback() {
    super.connectedCallback();
    this._load();
    this.every(15000, () => this._load(true));
  }

  _load(quiet = false) {
    return this.status.load(() => api('/api/admin/reflection/status', { signal: this.signal }), { quiet });
  }

  async _run(st) {
    const c = st.config || {};
    const ok = await confirmDialog({
      title: 'Run reflection now?',
      body: `This changes memories. Memories that have faded below retrievability ${num(c.gc_threshold)} are marked obsolete; groups of ${num(c.min_cluster_size)} or more alike above ${num(c.consolidation_threshold)} are merged into summaries (at most ${num(c.max_consolidations)} groups); stale conflicts are resolved. Obsolete memories are not erased, but they stop appearing in search and recall.`,
      confirmLabel: 'Run reflection',
    });
    if (!ok) return;
    this._busy = true;
    try {
      await api('/api/admin/reflection/run', { method: 'POST' });
      toast('Reflection started');
      setTimeout(() => this._load(true), 2000);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  async _purge() {
    const ok = await confirmDialog({
      title: 'Purge every obsolete memory?',
      body: 'Memories marked obsolete (forgotten, faded, or replaced by a newer version) are deleted from the database with their entity links. This cannot be undone: make a backup first if you may want them.',
      confirmLabel: 'Purge permanently', danger: true,
    });
    if (!ok) return;
    this._busy = true;
    try {
      const r = await api('/api/admin/purge-obsolete', { method: 'POST' });
      this._purged = r.purged;
      toast(`Purged ${r.purged} obsolete memories`);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _view(st) {
    const last = st.last_run || {};
    const sched = st.scheduler || {};
    const c = st.config || {};
    const running = !!st.running;
    const stat = (n, label) => html`<div class="card stat"><span class="num">${count(n || 0)}</span><span class="sub">${label}</span></div>`;
    return html`
      <section aria-labelledby="rl-h" class="col">
        <h2 id="rl-h">Last run ${last.finished_at ? html`<span class="muted">· ${when(last.finished_at)}</span>` : nothing}</h2>
        ${last.finished_at || last.started_at ? html`<div class="stats">
            ${stat(last.gc_obsoleted, 'faded, marked obsolete')}
            ${stat(last.consolidated, 'consolidated')}
            ${stat(last.conflicts_resolved, 'conflicts resolved')}
            <div class="card stat"><span class="num">${secs(last.duration_seconds) || '?'}</span><span class="sub">duration</span></div>
          </div>
          ${last.error ? html`<div class="state err" role="alert"><span class="what">The last run failed</span><span class="pre">${last.error}</span></div>` : nothing}`
          : html`<div class="card"><div class="state"><span>${st.history_source === 'database'
            ? 'No run recorded yet.' : 'No run since the server last started: the record is kept in memory, so a restart clears it.'}</span></div></div>`}
      </section>

      <div class="split">
        <section class="card pane-main" aria-labelledby="rs-h">
          <div class="card-head">
            <h2 id="rs-h">Scheduler</h2>
            <button class="btn pri" type="button" ?disabled=${running || this._busy} @click=${() => this._run(st)}>${running ? 'Running…' : 'Run now'}</button>
          </div>
          <div class="card-pad">
            <dl class="kv">
              <dt>Status</dt><dd>${sched.enabled ? chip('enabled', 'ok') : chip('disabled')} ${running ? chip('running now', 'acc') : nothing}</dd>
              <dt>Every</dt><dd>${sched.interval_hours ? `${sched.interval_hours} h` : 'not set'}</dd>
              <dt>Next run</dt><dd>${sched.next_run ? html`${fullTime(sched.next_run)} <span class="muted">(${when(sched.next_run)})</span>` : html`<span class="muted">none scheduled</span>`}</dd>
            </dl>
          </div>
        </section>
        <section class="card pane-side" aria-labelledby="rp-h">
          <div class="card-head"><h2 id="rp-h">Hard forget</h2>
            <button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._purge()}>Purge obsolete memories</button></div>
          <div class="card-pad">
            <p class="muted">Reflection and Forget only mark memories obsolete. A purge deletes them for good.</p>
            ${this._purged !== null ? html`<p role="status">${count(this._purged)} memories were deleted by the last purge from this page.</p>` : nothing}
          </div>
        </section>
      </div>

      <section class="card" aria-labelledby="rc-h">
        <div class="card-head"><h2 id="rc-h">Settings</h2><span class="muted small">set on the server; read only here</span></div>
        ${dataTable({
          label: 'Reflection settings',
          rowHeader: 0,
          rows: [
            ['Fade-out threshold', c.gc_threshold, 'Retrievability below which a memory is marked obsolete'],
            ['Fade-out minimum age', c.gc_min_age_days !== undefined ? `${c.gc_min_age_days} d` : null, 'Younger memories are never collected'],
            ['Never collected', (c.gc_exempt_kinds || []).join(', ') || null, 'Kinds the fade-out leaves alone'],
            ['Consolidation similarity', c.consolidation_threshold, 'Cosine similarity above which memories are merged'],
            ['Smallest group', c.min_cluster_size, 'Memories needed to form a group to merge'],
            ['Groups per run', c.max_consolidations, 'Safety cap on merges in one run'],
            ['Conflict similarity', c.conflict_similarity, 'How alike two memories must be to count as a conflict'],
            ['Conflict age gap', c.conflict_age_gap_days !== undefined ? `${c.conflict_age_gap_days} d` : null, 'How much newer the winner must be'],
          ],
          columns: [
            { label: 'Setting', cell: (r) => r[0] },
            { label: 'Value', cls: 'nowrap', cell: (r) => html`<span class="mono">${num(r[1])}</span>` },
            { label: 'Meaning', cell: (r) => html`<span class="muted">${r[2]}</span>` },
          ],
        })}
      </section>

      ${last.log ? html`<section class="card" aria-labelledby="rlog-h">
        <div class="card-head"><h2 id="rlog-h">Last run's log</h2></div>
        <div class="card-pad"><pre class="pre mono refl-log">${last.log}</pre></div>
      </section>` : nothing}

      <section class="card" aria-labelledby="rh-h">
        <div class="card-head"><h2 id="rh-h">History</h2><span class="muted small">${st.history_source === 'database'
          ? 'the last 20 runs, from every worker, kept across restarts' : 'the last 20 runs since the server started'}</span></div>
        ${dataTable({
          label: 'Reflection history',
          rows: st.history || [],
          empty: st.history_source === 'database' ? 'No run recorded yet.' : 'No run recorded since the server started.',
          columns: [
            { label: 'Finished', cls: 'nowrap', cell: (h) => when(h.finished_at, 'not finished') },
            { label: 'Faded', cls: 'c-num', cell: (h) => count(h.gc_obsoleted || 0) },
            { label: 'Consolidated', cls: 'c-num', cell: (h) => count(h.consolidated || 0) },
            { label: 'Conflicts', cls: 'c-num', cell: (h) => count(h.conflicts_resolved || 0) },
            { label: 'Duration', cls: 'c-num', cell: (h) => secs(h.duration_seconds) },
            { label: 'Started by', cell: (h) => (h.trigger ? html`${h.trigger}${h.pid ? html` <span class="faint mono">pid ${h.pid}</span>` : nothing}` : html`<span class="muted">?</span>`) },
            { label: 'Result', cell: (h) => (h.error ? chip('failed', 'bad', { long: true }) : chip('done', 'ok')) },
          ],
        })}
      </section>`;
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Reflection</h1>
        <span class="muted prose">Periodic compaction: fades out memories no longer recalled, merges near-duplicates into summaries, resolves stale conflicts.</span></div>
      ${resourceView(this.status, (st) => this._view(st), { label: 'Reading reflection status' })}
    </div>`;
  }
}

customElements.define('ep-reflection', EpReflection);
