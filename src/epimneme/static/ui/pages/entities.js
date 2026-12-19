// SPDX-License-Identifier: MIT
// Entities: the knowledge graph's named things (files, tools, concepts...),
// filtered by project and kind; one opens in a drawer with its relations and
// the memories linked to it.
// Address: /ui/entities?project=emu&kind=tool&q=pytest&offset=100&name=<entity>&in=<its project>&depth=2
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, truncate, count, dataTable, drawer, resourceView, toast } from '../ui.js';

export const ENTITY_KINDS = ['project', 'file', 'module', 'concept', 'tool', 'person', 'library', 'config', 'command'];
const PAGE = 200;
const LIST_KEYS = ['project', 'kind', 'offset'];        // q filters the rows shown, without a fetch

class EpEntities extends EpPage {
  static properties = { _busy: { state: true }, _adding: { state: true } };

  constructor() {
    super();
    this.projects = new Resource(this);   // [{id, name}]
    this.list = new Resource(this);       // /api/entities answer
    this.explore = new Resource(this);    // /api/entities/{name}/explore answer
    this.mems = new Resource(this);       // /api/entities/{name}/memories answer
    this._listKey = null;
    this._detailKey = null;
    this._busy = false;
    this._adding = false;
  }

  connectedCallback() {
    super.connectedCallback();
    this.projects.load(async () => (await api('/api/projects', { signal: this.signal })).projects
      .map((p) => ({ id: p.id, name: p.name })).sort((a, b) => a.name.localeCompare(b.name)));
  }

  willUpdate(changed) {
    if (!changed.has('query')) return;
    const q = this.query;
    const key = JSON.stringify(LIST_KEYS.map((k) => q[k] || ''));
    if (key !== this._listKey) { this._listKey = key; this._loadList(); }
    const dkey = q.name ? JSON.stringify([q.name, q.in || '', q.depth || '']) : null;
    if (dkey !== this._detailKey) {
      this._detailKey = dkey;
      if (q.name) this._loadDetail();
    }
  }

  _loadList(quiet = false) {
    const q = this.query;
    const offset = Math.max(0, parseInt(q.offset || '0', 10) || 0);
    return this.list.load(async () => ({ offset, ...(await api('/api/entities', { signal: this.signal,
      params: { project: q.project, kind: q.kind, limit: PAGE, offset } })) }), { quiet });
  }

  _loadDetail() {
    const q = this.query;
    const name = encodeURIComponent(q.name);
    const depth = ['1', '2', '3'].includes(q.depth) ? q.depth : '2';
    this.explore.load(() => api(`/api/entities/${name}/explore`, { signal: this.signal, params: { project: q.in, depth } }));
    this.mems.load(() => api(`/api/entities/${name}/memories`, { signal: this.signal, params: { project: q.in, limit: 50 } }));
  }

  _projectName(id) {
    if (!id || this.projects.state !== 'ok') return null;
    const p = this.projects.data.find((x) => x.id === id);
    return p ? p.name : null;
  }

  _entityHref(name, project) {
    return href('entities', { ...this.query, name, in: project || '', depth: '' });
  }

  _filters() {
    const q = this.query;
    const submit = (e) => {
      e.preventDefault();
      setQuery({ q: new FormData(e.target).get('q').trim() }, { replace: true });
    };
    return html`<div class="card card-pad">
      <form class="row" role="search" @submit=${submit}>
        <label for="eq" class="lbl">Name</label>
        <input id="eq" name="q" class="in grow" type="search" .value=${q.q || ''} placeholder="Part of a name: filters the page shown">
        <button class="btn" type="submit">Filter</button>
        <label for="eproj" class="lbl">Project</label>
        <select id="eproj" class="in" @change=${(e) => setQuery({ project: e.target.value, offset: '' })}>
          <option value="" ?selected=${!q.project}>all projects</option>
          ${(this.projects.data || []).map((p) => html`<option value=${p.name} ?selected=${p.name === q.project}>${p.name}</option>`)}
          ${q.project && !(this.projects.data || []).some((p) => p.name === q.project) ? html`<option value=${q.project} selected>${q.project}</option>` : nothing}
        </select>
        <label for="ekind" class="lbl">Kind</label>
        <select id="ekind" class="in" @change=${(e) => setQuery({ kind: e.target.value, offset: '' })}>
          <option value="" ?selected=${!q.kind}>all kinds</option>
          ${ENTITY_KINDS.map((k) => html`<option value=${k} ?selected=${k === q.kind}>${k}</option>`)}
        </select>
        <button class="btn" type="button" aria-expanded=${String(this._adding)} @click=${() => { this._adding = !this._adding; }}>Track an entity</button>
      </form>
      ${this._adding ? this._addForm() : nothing}
    </div>`;
  }

  _addForm() {
    const submit = async (e) => {
      e.preventDefault();
      const f = new FormData(e.target);
      const body = { name: f.get('name').trim(), kind: f.get('kind'), project: f.get('project') || undefined };
      if (!body.name) return;
      this._busy = true;
      try {
        await api('/api/entities', { method: 'POST', body });
        toast(`Tracking ${body.name}`);
        this._adding = false;
        await this._loadList(true);
      } catch (err) {
        toast(err.message, 'bad');
      } finally {
        this._busy = false;
      }
    };
    return html`<form class="row" @submit=${submit} aria-label="Track an entity">
      <label for="ne-name" class="lbl">New name</label>
      <input id="ne-name" name="name" class="in grow" required autocomplete="off">
      <label for="ne-kind" class="lbl">Kind</label>
      <select id="ne-kind" name="kind" class="in">${ENTITY_KINDS.map((k) => html`<option value=${k} ?selected=${k === 'concept'}>${k}</option>`)}</select>
      <label for="ne-proj" class="lbl">In</label>
      <select id="ne-proj" name="project" class="in">
        <option value="">no project</option>
        ${(this.projects.data || []).map((p) => html`<option value=${p.name} ?selected=${p.name === this.query.project}>${p.name}</option>`)}
      </select>
      <button class="btn pri" type="submit" ?disabled=${this._busy}>Track</button>
      <span class="muted small">Tracking a name that exists in that project updates it rather than adding a second.</span>
    </form>`;
  }

  _results(d) {
    const q = this.query;
    const needle = (q.q || '').toLowerCase();
    const rows = needle ? d.entities.filter((e) => e.name.toLowerCase().includes(needle)) : d.entities;
    const table = dataTable({
      label: 'Entities',
      rows,
      rowHeader: 0,
      selected: (e) => e.name === q.name && (this._projectName(e.project_id) || '') === (q.in || ''),
      empty: d.entities.length ? 'No name on this page contains that text. The name filter covers the page shown; page on, or narrow by project or kind.'
        : (q.project || q.kind ? 'No entity matches these filters.' : 'No entities yet. Agents add them with track_entity, or as they remember things.'),
      columns: [
        { label: 'Name', cls: 'c-wide', cell: (e) => html`<a class="title mono" href=${this._entityHref(e.name, this._projectName(e.project_id))}
          aria-expanded=${String(e.name === q.name)}>${e.name}</a>` },
        { label: 'Kind', cell: (e) => chip(e.kind) },
        { label: 'Project', cell: (e) => {
          const n = this._projectName(e.project_id);
          return n ? html`<span class="mono">${n}</span>` : html`<span class="muted">none</span>`;
        } },
        { label: 'Properties', cell: (e) => {
          const keys = Object.keys(e.properties || {});
          return keys.length ? html`<span class="mono small">${truncate(JSON.stringify(e.properties), 60)}</span>` : html`<span class="muted">none</span>`;
        } },
        { label: 'Created', cls: 'nowrap', cell: (e) => when(e.created_at) },
      ],
    });
    const page = (delta) => href('entities', { ...q, offset: Math.max(0, d.offset + delta) || '', name: '', in: '' });
    return html`${table}
      <div class="card-foot">
        <span>${rows.length} shown${needle ? ` of ${d.entities.length} on this page` : ''}; ${count(d.total)} in all, newest first</span>
        <span class="row tight">
          ${d.offset > 0 ? html`<a class="btn" href=${page(-PAGE)}>Newer</a>` : nothing}
          ${d.offset + d.count < d.total ? html`<a class="btn" href=${page(PAGE)}>Older</a>` : nothing}
        </span>
      </div>`;
  }

  _drawer() {
    const q = this.query;
    if (!q.name) return nothing;
    const onClose = () => setQuery({ name: '', in: '', depth: '' });
    const depth = ['1', '2', '3'].includes(q.depth) ? q.depth : '2';
    const body = html`
      <dl class="kv">
        <dt>Name</dt><dd class="mono">${q.name}</dd>
        <dt>Project</dt><dd>${q.in ? html`<a class="mono" href=${href('memories', { project: q.in })}>${q.in}</a>` : html`<span class="muted">none</span>`}</dd>
      </dl>
      <div class="col">
        <div class="row between">
          <h3 class="lbl" id="ed-rel">Connected entities</h3>
          <span class="row tight" role="group" aria-label="Steps away">
            ${['1', '2', '3'].map((n) => html`<a class="btn" href=${href('entities', { ...q, depth: n === '2' ? '' : n })}
              aria-current=${n === depth ? 'true' : nothing}>${n} ${n === '1' ? 'step' : 'steps'}</a>`)}
          </span>
        </div>
        ${resourceView(this.explore, (d) => dataTable({
          label: 'Connected entities',
          rows: d.connections || [],
          empty: 'No relation recorded to or from this entity.',
          columns: [
            { label: 'Entity', cell: (c) => html`<a class="mono" href=${this._entityHref(c.entity.name, q.in)}>${c.entity.name}</a> ${chip(c.entity.kind)}` },
            { label: 'Relations', cell: (c) => html`<div class="row tight">${c.relationships.map((r) => chip(`${r.relation} → ${r.to}`, '', { mono: true, long: true }))}</div>` },
          ],
        }), { label: 'Reading relations' })}
      </div>
      <div class="col">
        <h3 class="lbl">Memories linked to it</h3>
        ${resourceView(this.mems, (d) => (d.memories || []).length ? html`<ul class="list ent-mems">
          ${d.memories.map((m) => html`<li><a href=${href('memories', { id: m.id, project: q.in || '' })}>${truncate(m.subject || m.content, 120) || '(empty)'}</a>
            <span class="row tight">${chip(m.kind)}${when(m.created_at)}</span></li>`)}
        </ul>
        ${d.hidden ? html`<p class="muted small">${d.hidden} more linked from other projects are not shown to this key.</p>` : nothing}
        ${d.memories.length >= 50 ? html`<p class="muted small">The 50 newest are shown.</p>` : nothing}`
          : html`<p class="muted">No current memory is linked to it. Forgotten (obsolete) memories are not counted.</p>`, { label: 'Reading memories' })}
      </div>`;
    return drawer({ id: 'ed-title', title: html`Entity <span class="mono muted">${truncate(q.name, 40)}</span>`, body, onClose });
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Entities</h1><span class="muted">Named things the agents track, and how they relate</span></div>
      ${this._filters()}
      <div class="split">
        <section class="card pane-main" aria-label="Entities">
          ${resourceView(this.list, (d) => this._results(d), { label: 'Reading entities' })}
        </section>
        ${this._drawer()}
      </div>
    </div>`;
  }
}

customElements.define('ep-entities', EpEntities);
