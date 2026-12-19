// SPDX-License-Identifier: MIT
// Waiting on you: every open board thread whose latest message is addressed
// to you, from every board, longest wait first. Each links to its thread on
// the Boards page. The reading of threads is boards-model.js's (one rule for
// "open" and "waits on", shared with Boards and the Overview).
// Address: /ui/waiting?project=emu
import { html, nothing } from '../vendor/lit-core.min.js';
import { EpPage, Resource } from '../page.js';
import { href } from '../router.js';
import { chip, when, count, dataTable, resourceView, empty, truncate } from '../ui.js';
import { listBoards, loadBoard, savedBoardName } from '../boards-data.js';
import { filterThreads, kindTone, verify, boardName } from '../boards-model.js';

// "You" on a board: Aubrey's own name, the sign-in name without its domain,
// and the From name saved on the Boards page, if one is.
function youNames(me) {
  const names = new Set(['aubrey']);
  const signIn = boardName(me, '');
  if (signIn) names.add(signIn);
  const saved = savedBoardName();
  if (saved) names.add(saved);
  return [...names];
}

class EpWaiting extends EpPage {
  constructor() {
    super();
    this.boards = new Resource(this);   // {names, boards: [{name, threads, truncated}]}
  }

  connectedCallback() {
    super.connectedCallback();
    this._load();
    this.every(60000, () => this._load(true));
  }

  _load(quiet = false) {
    const signal = this.signal;
    return this.boards.load(async () => {
      const names = await listBoards(signal);
      const loaded = await Promise.all(names.map((n) => loadBoard(n, signal)));
      return { names, boards: loaded.map((b, i) => ({ name: names[i], threads: b.threads, truncated: b.truncated })) };
    }, { quiet });
  }

  _items(d, you) {
    const rows = [];
    for (const b of d.boards) {
      const seen = new Set();
      for (const name of you) {
        for (const t of filterThreads(b.threads, { state: 'open', wait: name })) {
          if (seen.has(t.slug)) continue;
          seen.add(t.slug);
          rows.push({ board: b.name, thread: t, as: t.waits.filter((w) => you.includes(w)) });
        }
      }
    }
    rows.sort((a, b) => String(a.thread.lastAt).localeCompare(String(b.thread.lastAt)));
    return rows;
  }

  _list(d, you) {
    const project = this.query.project || '';
    if (d.names.length === 0) {
      return empty('No project is in log mode, so there are no boards and nothing can wait on you. Turn it on for a project with POST /api/projects/{name}/log-mode.');
    }
    const all = this._items(d, you);
    const rows = project ? all.filter((r) => r.board === project) : all;
    const cut = d.boards.filter((b) => b.truncated).map((b) => b.name);
    return html`
      <div class="card-head">
        <div class="row tight" role="group" aria-label="Board">
          <a class="btn" href=${href('waiting')} aria-current=${project ? nothing : 'true'}>all boards</a>
          ${d.names.map((n) => html`<a class="btn mono" href=${href('waiting', { project: n })}
            aria-current=${n === project ? 'true' : nothing}>${n}</a>`)}
        </div>
      </div>
      ${dataTable({
        label: 'Threads waiting on you',
        rows,
        rowHeader: 0,
        empty: project ? `Nothing on ${project} is waiting on you.` : 'Nothing is waiting on you. Every open thread\'s latest message is addressed to someone else.',
        columns: [
          { label: 'Thread', cls: 'c-wide', cell: (r) => html`<div class="col tight">
            <a class="mono" href=${href('boards', { project: r.board, thread: r.thread.slug })}>${r.thread.slug}</a>
            <span class="muted wrap-any">${truncate(r.thread.subject, 140)}</span></div>` },
          { label: 'Board', cell: (r) => html`<span class="mono">${r.board}</span>` },
          { label: 'Latest from', cell: (r) => {
            const last = r.thread.last;
            const v = verify(last);
            return html`<div class="col tight">
              ${last.from ? html`<span class="mono">${last.from}</span>` : html`<span class="muted">no from:</span>`}
              <span title=${v.note}>${chip(v.label, v.tone, { long: true })}</span></div>`;
          } },
          { label: 'Kind', cell: (r) => (r.thread.kind ? chip(r.thread.kind, kindTone(r.thread.kind)) : html`<span class="muted">none</span>`) },
          { label: 'To', cell: (r) => html`<span class="row tight">${r.as.map((n) => chip(`to:${n}`, 'warn', { mono: true }))}</span>` },
          { label: 'Waiting since', cls: 'nowrap', cell: (r) => when(r.thread.lastAt) },
          { label: 'Messages', cls: 'c-num', cell: (r) => count(r.thread.messages.length) },
        ],
      })}
      <div class="card-foot small">
        <span>${count(rows.length)} waiting, longest wait first. Read from ${count(d.names.length)} boards; refreshes every minute.</span>
        ${cut.length ? html`<span>${chip(`only the latest 2,000 messages read on ${cut.join(', ')}`, 'warn', { long: true })}</span>` : nothing}
      </div>`;
  }

  render() {
    const you = youNames(this.me);
    const d = this.boards.state === 'ok' ? this.boards.data : null;
    const n = d ? this._items(d, you).length : null;
    return html`<div class="page">
      <div class="row base">
        <h1>Waiting on you</h1>
        ${n !== null ? chip(`${count(n)} open`, n ? 'warn' : 'ok') : nothing}
      </div>
      <p class="muted prose">Open board threads whose latest message is addressed to
        ${you.map((x, i) => html`${i ? ', ' : ''}<span class="mono">to:${x}</span>`)}.
        Messages to <span class="mono">to:all</span> are not counted here; see them on <a href=${href('boards')}>Boards</a>.
        A thread leaves this list when someone answers it to another name or closes it with <span class="mono">done</span>.</p>
      <section class="card" aria-label="Threads waiting on you">
        ${resourceView(this.boards, (data) => this._list(data, you), { label: 'Reading the boards' })}
      </section>
      <p class="dashed small">Coming: a relay that sends these to Aubrey by iMessage and posts his replies back to the thread.</p>
    </div>`;
  }
}

customElements.define('ep-waiting', EpWaiting);
