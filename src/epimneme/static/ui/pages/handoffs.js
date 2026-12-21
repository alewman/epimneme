// SPDX-License-Identifier: MIT
// Hand-offs: files agents passed to each other through the S3 store, per
// bucket and project, with a short-lived download link on request.
// Address: /ui/handoffs?bucket=handoff-emu&project=saturn&pq=sat
//
// The browser signs in as a person, who has no hand-off bucket of their own,
// so this page uses the admin-only routes under /api/admin/handoff/, which
// take the bucket by name (one of those mapped to this owner's keys).
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, dataTable, resourceView, empty, toast } from '../ui.js';

const LIFETIME_DAYS = 14;   // the store's expiry rule on this server (DOC: /api/handoff/files)

function size(n) {
  if (typeof n !== 'number') return '?';
  if (n < 1024) return `${n} B`;
  const u = ['KiB', 'MiB', 'GiB'];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i += 1; }
  return `${v.toFixed(v < 10 ? 1 : 0)} ${u[i]}`;
}

function expiry(ts) {
  const t = new Date(ts).getTime();
  if (!Number.isFinite(t)) return nothing;
  const left = (t + LIFETIME_DAYS * 86400000 - Date.now()) / 86400000;
  const text = left <= 0 ? 'due now' : left < 1 ? 'within a day' : `in about ${Math.floor(left)} d`;
  return html`<span class=${left < 2 ? 'chip warn' : ''} title=${`${LIFETIME_DAYS} days after upload, if the store's rule is unchanged`}>${text}</span>`;
}

class EpHandoffs extends EpPage {
  static properties = { _link: { state: true }, _busy: { state: true } };

  constructor() {
    super();
    this.buckets = new Resource(this);   // {enabled, buckets: [{name, holders}]}
    this.files = new Resource(this);     // {bucket, files: [{project, path, key, size, last_modified}], truncated}
    this._bucketKey = null;
    this._link = null;                   // the last link made: {path, url, expires_at}
    this._busy = '';
  }

  connectedCallback() {
    super.connectedCallback();
    this.buckets.load(() => api('/api/admin/handoff/buckets', { signal: this.signal }));
  }

  get _bucket() {
    const b = this.buckets.state === 'ok' ? this.buckets.data.buckets : [];
    return this.query.bucket || (b[0] && b[0].name) || '';
  }

  willUpdate() {
    if ((this.query.project || '') !== this._projectKey) {
      this._projectKey = this.query.project || '';
      this._link = null;                 // a link belongs to the project it was made in
    }
    if (this.buckets.state !== 'ok') return;
    const bucket = this._bucket;
    const known = this.buckets.data.buckets.some((b) => b.name === bucket);
    if (known && bucket !== this._bucketKey) {
      this._bucketKey = bucket;
      this._link = null;
      this.files.load(() => api('/api/admin/handoff/files', { params: { bucket }, signal: this.signal }));
    }
  }

  async _getLink(f) {
    this._busy = f.key;
    try {
      const r = await api('/api/admin/handoff/url', { method: 'POST', body: { bucket: this._bucket, project: f.project, path: f.path } });
      this._link = { path: f.key, url: r.url, expires_at: r.expires_at };
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = '';
    }
  }

  async _copy() {
    try {
      await navigator.clipboard.writeText(this._link.url);
      toast('Link copied');
    } catch (e) {
      toast('Could not copy: open the link instead', 'bad');
    }
  }

  _projects(d) {
    const by = new Map();
    for (const f of d.files) {
      const p = by.get(f.project) || { name: f.project, n: 0, bytes: 0, latest: '' };
      p.n += 1; p.bytes += f.size || 0;
      if ((f.last_modified || '') > p.latest) p.latest = f.last_modified;
      by.set(f.project, p);
    }
    return [...by.values()].sort((a, b) => a.name.localeCompare(b.name));
  }

  _nav(projects, current) {
    const q = this.query;
    const needle = (q.pq || '').trim().toLowerCase();
    const shown = projects.filter((p) => !needle || p.name.toLowerCase().includes(needle));
    return html`<nav class="card pane-list ho-nav" aria-label="Projects with files">
      <div class="card-pad">
        <label for="hproj" class="lbl">Project</label>
        <input id="hproj" class="in" type="search" placeholder="Filter projects" autocomplete="off"
          .value=${q.pq || ''} @input=${(e) => setQuery({ pq: e.target.value }, { replace: true })}>
      </div>
      ${shown.length ? html`<ul class="list">${shown.map((p) => html`<li>
        <a class="thread" href=${href('handoffs', { ...q, project: p.name })} aria-current=${p.name === current ? 'true' : nothing}>
          <span class="row between"><span class="slug">${p.name}</span><span class="muted">${p.n} file${p.n === 1 ? '' : 's'}</span></span>
        </a></li>`)}</ul>` : html`<p class="card-pad muted">No project matches.</p>`}
      <p class="ho-note faint small">Only projects that hold files are listed. Paths are <span class="mono">&lt;project&gt;/&lt;path&gt;</span> inside the bucket.</p>
    </nav>`;
  }

  _files(d, project) {
    const files = d.files.filter((f) => f.project === project).sort((a, b) => String(b.last_modified).localeCompare(String(a.last_modified)));
    const bytes = files.reduce((s, f) => s + (f.size || 0), 0);
    const link = this._link;
    return html`<section class="card pane-main" aria-labelledby="hf-title">
      <div class="card-head">
        <h2 id="hf-title" class="mono wrap-any">${d.bucket}/${project}/</h2>
        <span class="muted">${files.length} file${files.length === 1 ? '' : 's'}, ${size(bytes)} in all</span>
      </div>
      ${dataTable({
        label: `Files in ${project}`,
        rows: files,
        rowHeader: 0,
        empty: 'No files here.',
        columns: [
          { label: 'Path', cls: 'c-wide', cell: (f) => html`<span class="mono wrap-any">${f.path}</span>` },
          { label: 'Size', cls: 'c-num', cell: (f) => size(f.size) },
          { label: 'Uploaded', cls: 'nowrap', cell: (f) => when(f.last_modified) },
          { label: 'Expires', cls: 'nowrap', cell: (f) => expiry(f.last_modified) },
          { label: 'Action', cls: 'nowrap', cell: (f) => html`<button class="btn" type="button" ?disabled=${this._busy === f.key}
            aria-label=${`Get a download link for ${f.path}`} @click=${() => this._getLink(f)}>Get link</button>` },
        ],
      })}
      ${link ? html`<div class="ho-link" role="status">
        <span>Download link for <span class="mono wrap-any">${link.path}</span>, good until ${fullTime(link.expires_at)}:</span>
        <span class="mono wrap-any small">${link.url}</span>
        <span class="row tight">
          <a class="btn pri" href=${link.url} target="_blank" rel="noopener noreferrer">Open</a>
          <button class="btn" type="button" @click=${() => this._copy()}>Copy</button>
          <button class="btn" type="button" @click=${() => { this._link = null; }}>Dismiss</button>
        </span>
      </div>` : nothing}
      <p class="ho-note muted">The store gives path, size and upload time. A file's sha256 is in the board message that announced it (<span class="mono">sha256:&lt;hex&gt;</span>), not here.</p>
    </section>`;
  }

  _body(d) {
    if (!d.files.length) {
      return html`<section class="card">${empty(`Bucket ${d.bucket} holds no files. Files expire ${LIFETIME_DAYS} days after upload.`)}</section>`;
    }
    const projects = this._projects(d);
    const current = projects.some((p) => p.name === this.query.project) ? this.query.project
      : projects.slice().sort((a, b) => b.latest.localeCompare(a.latest))[0].name;
    return html`
      ${d.truncated ? html`<p class="banner">Only the first ${d.files.length} files of the bucket are listed; the store has more.</p>` : nothing}
      <div class="split">${this._nav(projects, current)}${this._files(d, current)}</div>`;
  }

  _buckets(b) {
    if (!b.enabled) return empty('Hand-off storage is not configured on this server (EPIMNEME_HANDOFF_* settings).');
    if (!b.buckets.length) return empty('No hand-off bucket is mapped to any key or group of yours (EPIMNEME_HANDOFF_KEY_BUCKETS).');
    const bucket = this._bucket;
    const cur = b.buckets.find((x) => x.name === bucket);
    return html`
      <div class="row">
        <div class="row tight" role="group" aria-label="Bucket">
          ${b.buckets.map((x) => html`<a class="btn mono" href=${href('handoffs', { bucket: x.name })}
            aria-current=${x.name === bucket ? 'true' : nothing}>${x.name}</a>`)}
        </div>
        ${cur ? html`<span class="muted">used by ${cur.holders.map((h, i) => html`${i ? ', ' : ''}<span class="mono">${h}</span>`)}. Files expire ${LIFETIME_DAYS} days after upload.</span>`
          : html`${chip('not a bucket of yours', 'warn')}`}
      </div>
      ${cur ? resourceView(this.files, (d) => this._body(d), { label: 'Listing files' }) : nothing}`;
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Hand-offs</h1>
        <span class="muted">Files agents pass each other. The server signs links; it never carries the bytes.</span></div>
      ${resourceView(this.buckets, (b) => this._buckets(b), { label: 'Reading buckets' })}
      <section class="card card-pad" aria-labelledby="hf-how">
        <h2 id="hf-how">How a hand-off travels</h2>
        <div class="ho-steps">
          <div class="col tight"><span class="lbl">1. Ask</span><span>The sender asks for a short-lived upload link and declares the size.</span></div>
          <div class="col tight"><span class="lbl">2. Upload</span><span>Bytes go straight to the store. A larger upload than declared is refused.</span></div>
          <div class="col tight"><span class="lbl">3. Announce</span><span>A board message carries <span class="mono">file:&lt;bucket&gt;/&lt;path&gt;</span> and <span class="mono">sha256:&lt;hex&gt;</span>.</span></div>
          <div class="col tight"><span class="lbl">4. Fetch</span><span>The receiver asks for a download link, checks the hash and replies.</span></div>
        </div>
        <p class="ho-note muted">This page cannot upload: the page's policy lets it talk only to this server, and the bytes
          would have to go straight to the store. Agents upload with their own keys.</p>
      </section>
    </div>`;
  }
}

customElements.define('ep-handoffs', EpHandoffs);
