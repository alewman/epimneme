// SPDX-License-Identifier: MIT
// Backups: list the archives on the server's disk, make one, and for one
// picked: download, restore (merge or clean) or delete. Admin only (the
// server refuses other keys, and the page shows its refusal).
// Address: /ui/backups?file=<backup filename>
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, count, dataTable, drawer, resourceView, empty, toast, confirmDialog } from '../ui.js';

// What a restore writes, from backup.py (TABLE_ORDER and _RESTORE_SQL).
const OVERWRITTEN = 'projects, sessions, memories and entities';
const ADDED_ONLY = 'relationships, memory links and access records';

function size(b) {
  if (typeof b !== 'number') return '?';
  if (b < 1024) return `${b} B`;
  if (b < 1048576) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / 1048576).toFixed(1)} MB`;
}

function contents(meta) {
  const t = (meta && meta.tables) || {};
  return Object.entries(t).filter(([, n]) => n > 0);
}

class EpBackups extends EpPage {
  static properties = {
    _busy: { state: true },
    _result: { state: true },   // {file, res} from the last restore made here
  };

  constructor() {
    super();
    this.list = new Resource(this);
    this._busy = false;
    this._result = null;
  }

  connectedCallback() {
    super.connectedCallback();
    this._load();
  }

  _load(quiet = false) {
    return this.list.load(() => api('/api/admin/backups', { signal: this.signal }), { quiet });
  }

  async _act(fn) {
    this._busy = true;
    try {
      await fn();
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _create(e) {
    e.preventDefault();
    const form = e.target;
    const label = new FormData(form).get('label').trim();
    return this._act(async () => {
      const r = await api('/api/admin/backup', { method: 'POST', body: { label } });
      form.reset();
      const rotated = (r && r.rotated) || [];
      toast(`Backup made: ${r.filename}${rotated.length ? `. Retention removed ${rotated.length} older: ${rotated.join(', ')}` : ''}`);
      await this._load(true);
      setQuery({ file: r.filename }, { replace: true });
    });
  }

  async _restore(b, mode) {
    const tables = contents(b.metadata).map(([t]) => t).join(', ') || 'the tables in the archive';
    const ok = await confirmDialog(mode === 'clean' ? {
      title: `Wipe and restore from ${b.filename}?`,
      body: `Clean mode first DELETES every row in ${tables}, then imports the backup. Everything written since it was made is lost, and this cannot be undone. API keys and groups are not in backups and are not touched. Make a fresh backup first if in doubt.`,
      confirmLabel: 'Wipe and restore', danger: true,
    } : {
      title: `Restore ${b.filename} by merging?`,
      body: `Rows in the backup replace rows with the same id in ${OVERWRITTEN}, so later edits to those rows (content, pins, obsolete flags) are undone. Its ${ADDED_ONLY} are added where missing. Rows that are not in the backup stay. API keys and groups are not touched.`,
      confirmLabel: 'Merge into the database', danger: true,
    });
    if (!ok) return;
    await this._act(async () => {
      const res = await api(`/api/admin/restore/${encodeURIComponent(b.filename)}`, { method: 'POST', body: { mode } });
      this._result = { file: b.filename, res };
      const errs = (res.errors || []).length;
      toast(`Restored ${count(res.total_restored)} rows (${mode})${errs ? `, ${errs} errors: see the panel` : ''}`, errs ? 'bad' : '');
    });
  }

  async _delete(b) {
    const ok = await confirmDialog({
      title: `Delete backup ${b.filename}?`,
      body: 'The file is removed from the server\'s disk. Download it first if you want to keep a copy.',
      confirmLabel: 'Delete', danger: true,
    });
    if (!ok) return;
    await this._act(async () => {
      await api(`/api/admin/backups/${encodeURIComponent(b.filename)}`, { method: 'DELETE' });
      toast('Backup deleted');
      if (this._result && this._result.file === b.filename) this._result = null;
      setQuery({ file: '' }, { replace: true });
      await this._load(true);
    });
  }

  _createForm() {
    return html`<section class="card card-pad" aria-labelledby="bk-new">
      <h2 id="bk-new">Make a backup</h2>
      <p class="muted prose">Writes every project, session, memory, entity, relationship and access record to a JSON
        file on the server's disk. API keys and groups are not included. After writing, the server's retention rule
        may delete the oldest backups (it keeps the most recent ones and those under its age limit); the message
        afterwards names any it removed.</p>
      <form class="row" @submit=${(e) => this._create(e)}>
        <label for="bk-label" class="lbl">Label (optional)</label>
        <input id="bk-label" name="label" class="in grow" maxlength="80" placeholder="for example pre-migration" autocomplete="off">
        <button class="btn pri" type="submit" ?disabled=${this._busy}>${this._busy ? 'Working…' : 'Make backup'}</button>
      </form>
    </section>`;
  }

  _table(d) {
    const file = this.query.file;
    return dataTable({
      label: 'Backups on disk',
      rows: d.backups || [],
      rowHeader: 0,
      selected: (b) => b.filename === file,
      empty: 'No backup on disk yet. Make one above.',
      columns: [
        { label: 'File', cell: (b) => html`<a class="mono wrap-any" href=${href('backups', { file: b.filename })}
          aria-expanded=${String(b.filename === file)}>${b.filename}</a>` },
        { label: 'Made', cls: 'nowrap', cell: (b) => when(b.created_at || b.modified_at) },
        { label: 'Size', cls: 'c-num', cell: (b) => size(b.size_bytes) },
        { label: 'Rows', cls: 'c-num', cell: (b) => count(b.metadata && b.metadata.total_rows) },
        { label: 'Format', cell: (b) => `v${b.format_version ?? '?'}` },
        { label: 'Server', cell: (b) => html`<span class="mono">${b.epimneme_version || '?'}</span>` },
      ],
    });
  }

  _drawer() {
    const file = this.query.file;
    if (!file || this.list.state !== 'ok') return nothing;
    const close = () => setQuery({ file: '' });
    const b = (this.list.data.backups || []).find((x) => x.filename === file);
    const title = html`Backup`;
    if (!b) {
      return drawer({ id: 'bk-title', title, onClose: close,
        body: empty(html`No backup named <span class="mono">${file}</span> is on disk. It may have been deleted or rotated away.`) });
    }
    const rows = contents(b.metadata);
    const r = this._result && this._result.file === b.filename ? this._result.res : null;
    const body = html`
      <p class="mono wrap-any">${b.filename}</p>
      <dl class="kv">
        <dt>Made</dt><dd>${fullTime(b.created_at || b.modified_at)}</dd>
        <dt>Size</dt><dd>${size(b.size_bytes)}</dd>
        <dt>Format</dt><dd>v${b.format_version ?? '?'} <span class="muted small">older formats are upgraded on restore</span></dd>
        <dt>Server</dt><dd class="mono">${b.epimneme_version || '?'}</dd>
        <dt>Contents</dt><dd>${rows.length ? html`<div class="pairs">${rows.map(([t, n]) => html`<div><span class="mono">${t}</span><span>${count(n)}</span></div>`)}</div>`
          : html`<span class="muted">not recorded in the file</span>`}</dd>
      </dl>
      <div class="row">
        <a class="btn" href=${`/api/admin/backups/${encodeURIComponent(b.filename)}/download`} download=${b.filename}>Download</a>
      </div>
      <div class="col">
        <h3 class="lbl">Restore</h3>
        <p class="muted small prose"><b>Merge</b> writes the backup's rows over rows with the same id and keeps everything
          else. <b>Clean</b> deletes the tables first, then imports. Both ask before doing anything.</p>
        <div class="row">
          <button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._restore(b, 'merge')}>Restore by merging…</button>
          <button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._restore(b, 'clean')}>Wipe and restore…</button>
        </div>
      </div>
      ${r ? html`<div class="col" role="status">
        <h3 class="lbl">Last restore from this file</h3>
        <p>${chip(r.mode, r.mode === 'clean' ? 'bad' : '')} ${count(r.total_restored)} rows written${r.upgraded_from_format
          ? html`, archive upgraded from format v${r.upgraded_from_format}` : nothing}.</p>
        <div class="pairs">${Object.entries(r.rows_restored || {}).map(([t, n]) => html`<div><span class="mono">${t}</span><span>${count(n)}</span></div>`)}</div>
        ${(r.errors || []).length ? html`<details><summary>${chip(`${r.errors.length} errors`, 'bad')}</summary>
          <ul class="ops-errors">${r.errors.map((e) => html`<li class="mono wrap-any">${e}</li>`)}</ul></details>` : chip('no errors', 'ok')}
      </div>` : nothing}`;
    const actions = html`<button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._delete(b)}>Delete</button>`;
    return drawer({ id: 'bk-title', title, actions, body, onClose: close });
  }

  render() {
    return html`<div class="page">
      <div class="row base">
        <h1>Backups</h1>
        ${this.list.state === 'ok' ? html`<span class="muted">${count((this.list.data.backups || []).length)} on the server's disk, newest first</span>` : nothing}
      </div>
      ${this.list.state === 'error' && this.list.error.denied ? nothing : this._createForm()}
      <div class="split">
        <section class="card pane-main" aria-label="Backups on disk">
          ${resourceView(this.list, (d) => this._table(d), { label: 'Reading backups' })}
        </section>
        ${this._drawer()}
      </div>
    </div>`;
  }
}

customElements.define('ep-backups', EpBackups);
