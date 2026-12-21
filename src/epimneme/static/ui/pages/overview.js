// SPDX-License-Identifier: MIT
// Overview: totals, who the boards wait on, recent activity, upkeep.
// Each card loads on its own, so a key that may not read one of them (the
// admin-only ones) still gets the rest.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href } from '../router.js';
import { chip, when, count, dataTable, resourceView, empty, truncate } from '../ui.js';
import { listBoards, loadBoard, savedBoardName } from '../boards-data.js';
import { waitingSummary, boardName } from '../boards-model.js';
import { keyForName } from '../agents-model.js';

const KIND_ORDER = ['fact', 'decision', 'observation', 'procedure', 'pattern', 'preference', 'issue'];

class EpOverview extends EpPage {
  constructor() {
    super();
    this.stats = new Resource(this);      // detailed (admin) or basic
    this.health = new Resource(this);
    this.boards = new Resource(this);     // {rows, open, names}
    this.keys = new Resource(this);       // admin only
    this.activity = new Resource(this);
    this.upkeep = new Resource(this);     // admin only
  }

  connectedCallback() {
    super.connectedCallback();
    this._loadAll();
    this.every(60000, () => this._loadAll(true));
  }

  _loadAll(quiet = false) {
    const signal = this.signal;
    const opts = { quiet };
    this.health.load(() => api('/health', { signal }), opts);
    this.stats.load(async () => {
      try {
        return { detailed: true, ...(await api('/api/stats/detailed', { signal })) };
      } catch (e) {
        if (!e.denied) throw e;
        return { detailed: false, ...(await api('/api/stats', { signal })) };
      }
    }, opts);
    this.boards.load(async () => {
      const names = await listBoards(signal);
      const loaded = await Promise.all(names.map((n) => loadBoard(n, signal)));
      const rows = [];
      let open = 0;
      loaded.forEach((b, i) => {
        open += b.threads.filter((t) => !t.done).length;
        rows.push(...waitingSummary(names[i], b.threads));
      });
      rows.sort((a, b) => String(a.oldest).localeCompare(String(b.oldest)));
      return { names, rows, open };
    }, opts);
    this.keys.load(async () => {
      const [k, g, a] = await Promise.all([api('/api/admin/keys', { signal }), api('/api/admin/groups', { signal }),
        // Board name -> key mappings; an older server has none, so the exact-name match stands alone.
        api('/api/admin/key-aliases', { signal }).catch((e) => { if (e.name === 'AbortError') throw e; return { aliases: null }; })]);
      return { keys: (k.keys || []).filter((x) => !x.revoked_at), groups: g.groups || [], aliases: a.aliases };
    }, opts);
    this.activity.load(() => api('/api/activity', { params: { limit: 200 }, signal }), opts);
    this.upkeep.load(async () => {
      const [b, r, s] = await Promise.all([
        api('/api/admin/backups', { signal }),
        api('/api/admin/reflection/status', { signal }),
        api('/api/admin/sessions/open', { signal }),
      ]);
      return { backup: (b.backups || [])[0] || null, reflection: r, openSessions: s.count };
    }, opts);
  }

  // A stat card shows "?" rather than a wrong number while loading or refused.
  _num(res, pick) {
    return res.state === 'ok' ? count(pick(res.data)) : (res.state === 'error' ? 'n/a' : '…');
  }

  _sub(res, pick) {
    if (res.state === 'error') return res.error.denied ? 'admin only' : 'could not load';
    return res.state === 'ok' ? pick(res.data) : '';
  }

  _totals() {
    const card = (label, link, num, sub) => html`<a class="card stat" href=${link}>
      <span class="lbl">${label}</span><span class="num">${num}</span><span class="sub">${sub}</span></a>`;
    return html`<section class="stats" aria-label="Totals">
      ${card('Memories', href('memories'), this._num(this.stats, (d) => d.total_memories),
        this._sub(this.stats, (d) => (d.detailed ? `${count(d.obsolete_memories)} obsolete kept` : `${count(d.total_vectors)} with vectors`)))}
      ${card('Projects', href('projects'), this._num(this.stats, (d) => d.total_projects),
        this._sub(this.boards, (d) => `${d.names.length} in log mode (boards)`))}
      ${card('Open threads', href('boards'), this._num(this.boards, (d) => d.open),
        this._sub(this.boards, (d) => (d.names.length ? `on ${d.names.join(', ')}` : 'no boards yet')))}
      ${card('Keys', href('keys'), this._num(this.keys, (d) => d.keys.length),
        this._sub(this.keys, (d) => `${d.keys.filter((k) => k.group_id).length} in ${d.groups.length} groups`))}
      ${card('Entities', href('entities'), this._num(this.stats, (d) => d.total_entities),
        this._sub(this.stats, (d) => (d.detailed ? `${count(d.total_sessions)} sessions` : '')))}
    </section>`;
  }

  _waiting() {
    const you = boardName(this.me, savedBoardName());
    const kd = this.keys.state === 'ok' ? this.keys.data : null;
    const keyCell = (name) => {
      const m = kd ? keyForName(name, kd.keys, kd.aliases) : null;
      if (!m) {
        return html`<span class="muted" title="No key has exactly this name and no board name maps it to a key, or keys are not readable">no key by this name</span>
          ${kd && kd.aliases ? html` <a href=${href('agents', { alias: name })}>map it</a>` : nothing}`;
      }
      if (m.revoked) return html`<span class="muted">mapped to <span class="mono">${m.key}</span>, revoked</span>`;
      return html`${when(m.last_used)}${m.via === 'alias'
        ? html` <span class="muted small">as <a class="mono" href=${href('keys', { key: m.key })}>${m.key}</a></span>` : nothing}`;
    };
    return html`<section class="card pane-main" aria-labelledby="ov-wait">
      <div class="card-head"><h2 id="ov-wait">Who the boards are waiting on</h2><a href=${href('boards')}>Open Boards</a></div>
      ${resourceView(this.boards, (d) => (d.names.length === 0
        ? empty('No project is in log mode, so there are no boards. Turn it on for a project with POST /api/projects/{name}/log-mode.')
        : dataTable({
          label: 'Who the boards are waiting on',
          rowHeader: 0,
          empty: 'No open thread is waiting on anyone.',
          rows: d.rows,
          columns: [
            { label: 'Name (from to:)', cell: (r) => html`<a class="mono" href=${href('boards', { project: r.board, wait: r.agent })}>${r.agent}</a>
              ${r.agent === you ? chip('you', 'warn') : nothing}` },
            { label: 'Board', cell: (r) => html`<span class="mono">${r.board}</span>` },
            { label: 'Threads waiting', cls: 'c-num', cell: (r) => count(r.count) },
            { label: 'Waiting since', cell: (r) => when(r.oldest) },
            { label: 'Key last used', cell: (r) => keyCell(r.agent) },
          ],
        })), { label: 'Reading the boards' })}
    </section>`;
  }

  _needs() {
    const you = boardName(this.me, savedBoardName());
    const mine = this.boards.state === 'ok' ? this.boards.data.rows.filter((r) => r.agent === you) : [];
    return html`<section class="card pane-side card-pad" aria-labelledby="ov-need">
      <div class="row"><h2 id="ov-need">Waiting on you</h2>${chip('queue coming')}</div>
      <p class="muted">One queue for every message addressed to you on any board, oldest first, is planned.
        Until it exists, each board can be filtered to what waits on <span class="mono">${you || 'you'}</span>.</p>
      <div class="dashed">
        ${mine.length ? mine.map((r) => html`<a href=${href('boards', { project: r.board, wait: r.agent })}>
            ${count(r.count)} on ${r.board}, oldest ${when(r.oldest)}</a>`)
          : html`<span>${this.boards.state === 'ok' ? 'Nothing is waiting on you.' : 'Reading the boards…'}</span>`}
      </div>
    </section>`;
  }

  _activity() {
    return html`<section class="card pane-main" aria-labelledby="ov-act">
      <div class="card-head"><h2 id="ov-act">Recent activity</h2><a href=${href('activity')}>Full log</a></div>
      ${resourceView(this.activity, (d) => dataTable({
        label: 'Recent activity',
        empty: 'No activity since this server process started.',
        rows: (d.events || []).slice(0, 8),   // the API returns newest first
        columns: [
          { label: 'When', cls: 'nowrap', cell: (e) => when(e.ts) },
          { label: 'Agent', cell: (e) => (e.agent ? html`<span class="mono">${e.agent}</span>` : html`<span class="muted">not recorded</span>`) },
          { label: 'Action', cell: (e) => chip(e.type, '', { mono: true }) },
          { label: 'Project', cell: (e) => (e.project ? html`<span class="mono">${e.project}</span>` : html`<span class="muted">all</span>`) },
          { label: 'Detail', cls: 'c-wide', cell: (e) => truncate(e.summary, 110) },
        ],
      }), { label: 'Reading activity' })}
      <div class="card-foot small"><span>Kept in memory by one server process: with several workers this is a sample, and a restart clears it.</span></div>
    </section>`;
  }

  _kinds() {
    return html`<section class="card card-pad" aria-labelledby="ov-kind">
      <h2 id="ov-kind">Memories by kind</h2>
      ${resourceView(this.stats, (d) => {
        if (!d.detailed) return html`<p class="muted">Counts by kind are for admin keys.</p>`;
        const by = d.memories_by_kind || {};
        const kinds = [...KIND_ORDER.filter((k) => k in by), ...Object.keys(by).filter((k) => !KIND_ORDER.includes(k))];
        if (!kinds.length) return html`<p class="muted">No memories yet.</p>`;
        return html`<div class="kinds">${kinds.map((k) => html`<a href=${href('memories', { kind: k })}>
          <span>${k}</span><span class="muted">${count(by[k])}</span></a>`)}</div>`;
      })}
    </section>`;
  }

  _upkeep() {
    const h = this.health;
    return html`<section class="card card-pad" aria-labelledby="ov-sys">
      <h2 id="ov-sys">Upkeep</h2>
      ${resourceView(this.upkeep, (d) => {
        const last = d.reflection.last_run || {};
        const lastAt = last.finished_at || last.started_at || last.timestamp || null;
        return html`<div class="pairs">
          <div><span class="muted">Last backup</span><span>${d.backup
            ? html`${when(d.backup.created_at || d.backup.modified_at)}, format ${d.backup.format_version ?? '?'}` : 'none on disk'}</span></div>
          <div><span class="muted">Reflection</span><span>${d.reflection.running ? 'running now'
            : (lastAt ? html`last run ${when(lastAt)}` : 'not run since the server started')}</span></div>
          <div><span class="muted">Next reflection</span><span>${d.reflection.scheduler && d.reflection.scheduler.enabled
            ? when(d.reflection.scheduler.next_run, 'not scheduled') : 'scheduler off'}</span></div>
          <div><span class="muted">Open sessions</span><span>${count(d.openSessions)}</span></div>
        </div>`;
      })}
      <div class="pairs"><div><span class="muted">Embeddings</span><span>${h.state === 'ok'
        ? (h.data.embeddings ? 'on' : 'off: keyword search only') : '…'}</span></div></div>
      <p class="small muted"><a href=${href('backups')}>Backups</a> · <a href=${href('reflection')}>Reflection</a></p>
    </section>`;
  }

  render() {
    const h = this.health;
    return html`<div class="page">
      <div class="row base">
        <h1>Overview</h1>
        <span class="muted">${h.state === 'ok' ? html`Server <span class="mono">${h.data.version}</span>, ${h.data.status}`
          : h.state === 'error' ? html`${chip('server not answering /health', 'bad')}` : 'Checking the server…'}</span>
      </div>
      ${this._totals()}
      <div class="split">${this._waiting()}${this._needs()}</div>
      <div class="split">
        ${this._activity()}
        <div class="pane-side stack">${this._kinds()}${this._upkeep()}</div>
      </div>
    </div>`;
  }
}

customElements.define('ep-overview', EpOverview);
