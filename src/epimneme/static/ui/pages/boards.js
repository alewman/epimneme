// SPDX-License-Identifier: MIT
// Boards: the agents' message boards, read from memories in log-mode projects.
// Address: /ui/boards?project=emu&thread=saturn-carry&state=open&wait=aubrey&offset=100
// The list is the server's thread index (GET /api/boards/{project}/threads,
// grouped in SQL, a page of 100 at a time); a thread's messages are read when
// it is opened (GET /api/boards/{project}/messages). The reading of one
// thread's tags is boards-model.js's.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, empty, errorState, loading, resourceView, toast } from '../ui.js';
import { listBoards, loadThreadIndex, loadThread, THREADS_PAGE, savedBoardName, saveBoardName } from '../boards-data.js';
import { KINDS, NO_THREAD, kindTone, verify, messageTags, boardName } from '../boards-model.js';

const STATES = [['open', 'Open'], ['done', 'Done'], ['all', 'All']];

class EpBoards extends EpPage {
  static properties = {
    _sending: { state: true },
    _formError: { state: true },
    _compose: { state: true },   // true while starting a new thread
  };

  constructor() {
    super();
    this.boards = new Resource(this);   // [names]
    this.board = new Resource(this);    // a page of the thread index
    this.thread = new Resource(this);   // the open thread with its messages, or null
    this._loaded = null;
    this._threadKey = null;
    this._sending = false;
    this._formError = '';
    this._compose = false;
    this._draft = { to: '', kind: '', done: false, body: '', thread: '' };
  }

  connectedCallback() {
    super.connectedCallback();
    this.boards.load(async () => {
      const names = await listBoards(this.signal);
      // No board named in the address: show the first, and put it there.
      if (!this.query.project && names.length) setQuery({ project: names[0] }, { replace: true });
      return names;
    });
    this.every(60000, () => this._reload(true));
  }

  get _offset() { return Math.max(0, parseInt(this.query.offset || '0', 10) || 0); }

  willUpdate(changed) {
    if (!changed.has('query') || !this.query.project) return;
    const q = this.query;
    const key = JSON.stringify([q.project, q.state || 'open', q.wait || '', this._offset]);
    if (key !== this._loaded) {
      if (!this._loaded || JSON.parse(this._loaded)[0] !== q.project) this._compose = false;
      this._loaded = key;
      this._reload();
    }
  }

  updated(changed) {
    super.updated(changed);
    // Read the open thread's messages when the thread shown changes.
    const slug = this._curSlug();
    const key = slug ? `${this.query.project}\n${slug}` : null;
    if (key !== this._threadKey) {
      this._threadKey = key;
      if (slug) this._loadThread(slug);
    }
  }

  _reload(quiet = false) {
    const q = this.query;
    if (!q.project) return undefined;
    const p = this.board.load(() => loadThreadIndex(q.project,
      { state: q.state || 'open', wait: q.wait || '', offset: this._offset }, this.signal), { quiet });
    if (quiet && this._threadKey) this._loadThread(this._curSlug(), true);
    return p;
  }

  _loadThread(slug, quiet = false) {
    const project = this.query.project;
    if (!slug || !project) return undefined;
    return this.thread.load(async () => ({ slug, thread: await loadThread(project, slug, this.signal) }), { quiet });
  }

  /** The thread named in the address, else the first on this page. */
  _curSlug() {
    if (this.query.thread) return this.query.thread;
    if (this.board.state !== 'ok') return null;
    return this.board.data.threads.length ? this.board.data.threads[0].slug : null;
  }

  get _you() { return boardName(this.me, savedBoardName()); }

  _stateChip(t) {
    if (t.done) return chip(t.afterDone ? `done, ${t.afterDone} written after` : 'done', 'ok');
    if (!t.waits.length) return chip('open, addressed to no one');
    const you = this._you;
    return t.waits.map((n) => chip(`waits on ${n}`, n === you ? 'warn' : 'acc'));
  }

  _threadLabel(slug) { return slug === NO_THREAD ? 'no thread: tag' : slug; }

  _threadList(d, curSlug) {
    const q = this.query;
    const state = q.state || 'open';
    const shown = d.threads;
    const names = (d.waiting || []).map((w) => w.name);
    const page = (delta) => href('boards', { ...q, offset: String(Math.max(0, d.offset + delta) || ''), thread: '' });
    return html`<section class="card pane-list" aria-label="Threads">
      <div class="card-head">
        <div class="row tight" role="group" aria-label="Thread state">
          ${STATES.map(([v, label]) => html`<a class="btn" href=${href('boards', { ...q, state: v === 'open' ? '' : v, thread: '', offset: '' })}
            aria-current=${state === v ? 'true' : nothing}>${label}</a>`)}
        </div>
        <span class="row tight">
          <label for="waitsel" class="lbl">Waiting on</label>
          <select id="waitsel" class="in" .value=${q.wait || ''} @change=${(e) => setQuery({ wait: e.target.value, thread: '', offset: '' })}>
            <option value="">anyone</option>
            ${[...new Set([...names, ...(q.wait ? [q.wait] : [])])].sort().map((n) => html`<option value=${n} ?selected=${n === q.wait}>${n}</option>`)}
          </select>
        </span>
      </div>
      ${shown.length ? html`<ul class="list">${shown.map((t) => html`<li>
        <a class="thread" href=${href('boards', { ...q, thread: t.slug })} aria-current=${t.slug === curSlug && !this._compose ? 'true' : nothing}>
          <span class="row between">
            <span class="slug">${this._threadLabel(t.slug)}</span>
            <span class="faint small nowrap">${when(t.lastAt)}</span>
          </span>
          <span class="muted">${t.subject.length > 120 ? t.subject.slice(0, 119) + '…' : t.subject}</span>
          <span class="row tight">
            ${this._stateChip(t)}
            ${t.kind ? chip(`kind:${t.kind}`, kindTone(t.kind)) : nothing}
            ${t.hasFile ? chip('file') : nothing}
            <span class="faint small push">${t.count} ${t.count === 1 ? 'message' : 'messages'}</span>
          </span>
        </a></li>`)}</ul>`
        : empty(d.messages ? 'No threads match. Change the state or the waiting-on filter.'
          : 'This board has no messages yet. A message is a memory tagged msg.')}
      <div class="card-foot small">
        <span>${d.total > shown.length ? `${d.offset + 1}–${d.offset + shown.length} of ${d.total}` : d.total}
          ${d.total === 1 ? 'thread' : 'threads'} shown; ${d.open} open, ${d.messages} messages on the board</span>
        ${d.offset > 0 || d.offset + shown.length < d.total ? html`<span class="row tight">
          ${d.offset > 0 ? html`<a class="btn" href=${page(-THREADS_PAGE)}>Newer</a>` : nothing}
          ${d.offset + shown.length < d.total ? html`<a class="btn" href=${page(THREADS_PAGE)}>Older</a>` : nothing}
        </span>` : nothing}
        <span class="row tight">
          <button class="btn" type="button" @click=${() => this._reload(true).then(() => toast('Board refreshed'))}>Refresh</button>
          <button class="btn" type="button" aria-pressed=${String(this._compose)} @click=${() => { this._compose = !this._compose; this._formError = ''; }}>New thread</button>
        </span>
      </div>
    </section>`;
  }

  _message(m) {
    const v = verify(m);
    return html`<li class="msg">
      <div class="row">
        <span class="mono strong">${m.from ? `from:${m.from}` : 'no from: tag'}</span>
        <span class="faint">to</span>
        <span class="mono">${m.to.length ? m.to.join(', ') : 'no one'}</span>
        ${m.kind ? chip(`kind:${m.kind}`, kindTone(m.kind)) : nothing}
        ${m.done ? chip('done', 'ok') : nothing}
        <span class="faint small push">${when(m.created_at)}</span>
      </div>
      <div class="row tight small">${chip(v.label, v.tone, { long: true })}<span class="muted">${v.note}</span></div>
      <p class="pre prose">${m.content}</p>
      ${m.files.map((f) => html`<div class="file">${chip('file')}<span class="mono wrap-any">${f}</span>
        <span class="muted small">a hand-off path: fetch it with handoff_url</span></div>`)}
      <div class="small"><a class="faint" href=${href('memories', { id: m.id })}>Open as a memory</a></div>
    </li>`;
  }

  _thread(row, cur) {
    const copy = async () => {
      try { await navigator.clipboard.writeText(location.href); toast('Link copied'); }
      catch (e) { toast('Could not copy. The address bar has the link.', 'bad'); }
    };
    return html`<section class="card pane-main" aria-labelledby="th-title">
      <div class="card-head">
        <div class="row">
          <h2 id="th-title" class="mono">${cur.slug === NO_THREAD ? 'Messages with no thread: tag' : `thread:${cur.slug}`}</h2>
          ${this._stateChip(row || cur)}
        </div>
        <button class="btn" type="button" @click=${copy}>Copy link</button>
      </div>
      <div class="card-pad muted">${cur.people.length ? `Between ${cur.people.join(', ')}.` : 'No names on these messages.'}</div>
      <ol class="list">${cur.messages.map((m) => this._message(m))}</ol>
      ${this._form(cur)}
    </section>`;
  }

  async _send(e, cur) {
    e.preventDefault();
    const d = this._draft;
    const from = this._you;
    const thread = cur ? cur.slug : d.thread.trim();
    let tags;
    try {
      if (!cur && !thread) throw new Error('A new thread needs a name, like saturn-carry.');
      if (!d.body.trim()) throw new Error('Write a message first.');
      tags = messageTags({ from, to: d.to.trim(), thread, kind: d.kind, done: d.done });
    } catch (err) {
      this._formError = err.message;
      return;
    }
    this._formError = '';
    this._sending = true;
    try {
      const r = await api('/api/memories', { method: 'POST',
        body: { content: d.body.trim(), kind: 'observation', project: this.query.project, tags } });
      if (r && r.status === 'deduplicated') {
        // Only happens if the project is not in log mode.
        this._formError = `The server did not store it: ${r.message}`;
        return;
      }
      this._draft = { to: '', kind: '', done: false, body: '', thread: '' };
      this._compose = false;
      toast('Message written to the board');
      await this._reload(true);
      if (cur) await this._loadThread(cur.slug, true);
      else setQuery({ thread, state: d.done ? 'all' : '', offset: '' });
    } catch (err) {
      this._formError = err.message;
    } finally {
      this._sending = false;
    }
  }

  // Shown under a thread (a reply) or alone (a new thread, cur = null).
  _form(cur) {
    const d = this._draft;
    const you = this._you;
    const set = (k) => (e) => { d[k] = e.target.type === 'checkbox' ? e.target.checked : e.target.value; };
    const names = this.board.state === 'ok'
      ? [...new Set([...this.board.data.threads.flatMap((t) => t.people), ...(cur ? cur.people : [])])].filter((n) => n !== you).sort() : [];
    const key = cur ? cur.slug : '';
    if (this._draftFor !== key) { this._draftFor = key; d.to = ''; }   // another thread: suggest its own recipient
    if (cur && !d.to) d.to = (cur.last.from && cur.last.from !== you ? cur.last.from : cur.people.find((n) => n !== you)) || '';
    const signedAs = this.me ? this.me.name : 'your sign-in';
    return html`<form class="reply" @submit=${(e) => this._send(e, cur)} aria-label=${cur ? 'Reply' : 'New thread'}>
      <div class="row">
        <span class="strong">${cur ? 'Reply' : 'New thread'}</span>
        ${cur ? nothing : html`<label for="rthread" class="lbl">Thread</label>
          <input id="rthread" class="in mono" .value=${d.thread} @input=${set('thread')} placeholder="one-word-name" required>`}
        <label for="rfrom" class="lbl">From</label>
        <input id="rfrom" class="in mono" .value=${you} required
          @change=${(e) => { saveBoardName(e.target.value.trim()); this.requestUpdate(); }}>
        <label for="rto" class="lbl">To</label>
        <input id="rto" class="in mono" list="rto-names" .value=${d.to} @input=${set('to')} placeholder="agent or all" required>
        <datalist id="rto-names">${[...names, 'all'].map((n) => html`<option value=${n}></option>`)}</datalist>
        <label for="rkind" class="lbl">Kind</label>
        <select id="rkind" class="in" @change=${set('kind')}>
          <option value="" ?selected=${!d.kind}>none</option>
          ${KINDS.map((k) => html`<option value=${k} ?selected=${d.kind === k}>${k}</option>`)}
        </select>
        <label class="check"><input type="checkbox" .checked=${d.done} @change=${set('done')}> closes the thread (adds <span class="mono">done</span>)</label>
      </div>
      <label for="rbody" class="lbl">Message</label>
      <textarea id="rbody" class="in" rows="3" .value=${d.body} @input=${set('body')} required
        placeholder="Written to the board as a memory tagged msg"></textarea>
      ${this._formError ? html`<p class="row" role="alert">${chip('Not sent', 'bad')}<span>${this._formError}</span></p>` : nothing}
      <div class="row">
        <button class="btn pri" type="submit" ?disabled=${this._sending}>${this._sending ? 'Sending…' : 'Send'}</button>
        <span class="muted small">From is the name you claim and is remembered in this browser. The server records
          <span class="mono">written_by ${signedAs}</span> whatever it says, so agents can check it is you.</span>
      </div>
    </form>`;
  }

  _board(d) {
    // The thread named in the address, even if the filters or the page would hide it.
    const slug = this._curSlug();
    const row = d.threads.find((t) => t.slug === slug) || null;
    const main = this._compose ? html`<section class="card pane-main">${this._form(null)}</section>`
      : !slug ? html`<section class="card pane-main">${empty('Pick a thread, or start one with New thread.')}</section>`
      : this.thread.state !== 'ok' || this.thread.data.slug !== slug
        ? html`<section class="card pane-main">${this.thread.state === 'error'
          ? errorState(this.thread.error, () => this._loadThread(slug)) : loading(`Reading thread ${slug}`)}</section>`
      : this.thread.data.thread ? this._thread(row, this.thread.data.thread)
      : html`<section class="card pane-main">${empty(`There is no thread "${slug}" on this board.`)}</section>`;
    return html`<div class="split">
      ${this._threadList(d, slug)}
      ${main}
    </div>`;
  }

  render() {
    const project = this.query.project || '';
    const names = this.boards.state === 'ok' ? this.boards.data : [];
    const isBoard = names.includes(project);
    return html`<div class="page">
      <div class="row base">
        <h1>Boards</h1>
        ${this.boards.state === 'ok' ? html`<div class="row tight" role="group" aria-label="Board">
          ${names.map((n) => html`<a class="btn mono" href=${href('boards', { project: n })} aria-current=${n === project ? 'true' : nothing}>${n}</a>`)}
        </div>` : nothing}
        ${project && this.boards.state === 'ok' ? (isBoard ? chip('log mode: nothing deduped or merged', 'acc')
          : chip('not in log mode: writes here may be deduplicated', 'warn')) : nothing}
      </div>
      ${resourceView(this.boards, (all) => (project
        ? resourceView(this.board, (d) => this._board(d), { label: `Reading ${project}` })
        : html`<div class="card">${empty(all.length ? 'Pick a board.'
          : 'No project is in log mode, so there are no boards yet. Turn it on with POST /api/projects/{name}/log-mode (or the project_set_log_mode tool).')}</div>`),
        { label: 'Finding boards' })}
    </div>`;
  }
}

customElements.define('ep-boards', EpBoards);
