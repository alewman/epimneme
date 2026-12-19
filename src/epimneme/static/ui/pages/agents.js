// SPDX-License-Identifier: MIT
// Agents & groups: live keys arranged by key group, with when each was last
// seen, and the keys outside any group. Keys (the flat list) makes and edits
// keys; this page is for who shares a grant with whom.
// Address: /ui/agents?newgroup=1
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, dataTable, resourceView, toast, empty } from '../ui.js';
import { loadKeysAndGroups, keyState, roleChip, isRevoked, cycleKey, revokeKey, groupPicker } from '../keys-shared.js';

const splitList = (s) => String(s || '').split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);

class EpAgents extends EpPage {
  static properties = { _busy: { state: true } };

  constructor() {
    super();
    this.data = new Resource(this);
    this.buckets = new Resource(this);   // Map(key or group name -> bucket), or null
    this._busy = false;
  }

  connectedCallback() {
    super.connectedCallback();
    this._load();
    this.buckets.load(async () => {
      try {
        const r = await api('/api/admin/handoff/buckets', { signal: this.signal });
        const m = new Map();
        for (const b of r.buckets || []) for (const h of b.holders) m.set(h, b.name);
        return m;
      } catch (e) { return null; }   // storage not configured or unreachable: just leave buckets out
    });
  }

  _load(quiet = false) { return this.data.load(() => loadKeysAndGroups(this.signal), { quiet }); }
  _after = () => this._load(true);

  _bucket(name) {
    return this.buckets.state === 'ok' && this.buckets.data ? this.buckets.data.get(name) : null;
  }

  async _createGroup(e) {
    e.preventDefault();
    const f = new FormData(e.target);
    const body = { name: String(f.get('name') || '').trim(), projects: splitList(f.get('projects')) };
    if (f.get('copy')) body.copy_from_key = f.get('copy');
    this._busy = true;
    try {
      await api('/api/admin/groups', { method: 'POST', body });
      toast(`Group ${body.name} made`);
      setQuery({ newgroup: '' }, { replace: true });
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _newGroup(d) {
    const live = d.keys.filter((k) => !isRevoked(k) && k.role !== 'admin');
    return html`<section class="card" aria-labelledby="ng-title">
      <div class="card-head"><h2 id="ng-title">New group</h2>
        <button class="btn" type="button" @click=${() => setQuery({ newgroup: '' }, { replace: true })}>Cancel</button></div>
      <form class="card-pad keys-form" @submit=${(e) => this._createGroup(e)}>
        <div class="col tight"><label for="ng-name" class="lbl">Name</label>
          <input id="ng-name" name="name" class="in mono" required autocomplete="off" placeholder="e.g. emu-agents"></div>
        <div class="col tight"><label for="ng-copy" class="lbl">Start from a key's projects</label>
          <select id="ng-copy" name="copy" class="in">
            <option value="">no: list them below</option>
            ${live.map((k) => html`<option value=${k.name}>${k.name} (${(k.projects || []).length})</option>`)}
          </select></div>
        <div class="col tight keys-wide"><label for="ng-projects" class="lbl">Projects</label>
          <input id="ng-projects" name="projects" class="in mono" autocomplete="off" placeholder="comma or space separated; added to the copied list">
          <span class="faint small">A group cannot hold <span class="mono">*</span>. Put keys in it afterwards, below or on Keys.</span></div>
        <div class="row keys-wide"><button class="btn pri" type="submit" ?disabled=${this._busy}>Make group</button></div>
      </form>
    </section>`;
  }

  _members(d, keys, { grouped }) {
    return dataTable({
      label: grouped ? 'Members' : 'Keys outside a group',
      rows: keys,
      rowHeader: 0,
      empty: grouped ? 'No live key is in this group. Put one in with the group picker below.'
        : (d.keys.some((k) => !isRevoked(k)) ? 'Every live key is in a group.' : 'No live keys yet. Make one with New key.'),
      columns: [
        { label: 'Key', cell: (k) => html`<a class="mono strong" href=${href('keys', { key: k.name })}>${k.name}</a>` },
        { label: 'Role', cell: (k) => html`<span class="row tight">${roleChip(k.role)}${keyState(k)}</span>` },
        { label: grouped ? 'Own projects' : 'Projects', cls: 'keys-proj', cell: (k) => {
          const p = (k.projects || []);
          if (k.role === 'admin' || p.includes('*')) return 'all';
          if (!p.length) return html`<span class="muted">${grouped ? 'none: the group holds the list' : 'none: reaches nothing'}</span>`;
          return html`<span class="mono">${p.join(', ')}</span>${grouped ? html` <span class="muted">beyond the group</span>` : nothing}`;
        } },
        { label: 'Last seen', cls: 'nowrap', cell: (k) => when(k.last_used) },
        { label: 'Expires', cls: 'nowrap', cell: (k) => when(k.expires_at, 'never') },
        { label: 'Group', cell: (k) => groupPicker(k, d.groups, this._after) },
        { label: 'Actions', cls: 'nowrap', cell: (k) => html`<span class="row tight">
          <button class="btn" type="button" @click=${async () => { if (await cycleKey(k, d.groupName.get(k.group_id) || null)) this._after(); }}>Cycle</button>
          <button class="btn danger" type="button" @click=${async () => { if (await revokeKey(k)) this._after(); }}>Revoke</button>
        </span>` },
      ],
    });
  }

  _body(d) {
    const live = d.keys.filter((k) => !isRevoked(k)).sort((a, b) => a.name.localeCompare(b.name));
    const outside = live.filter((k) => !k.group_id || !d.groupName.has(k.group_id));
    return html`
      ${this.query.newgroup ? this._newGroup(d) : nothing}
      ${d.groups.length ? d.groups.map((g) => {
        const members = live.filter((k) => k.group_id === g.id);
        const bucket = this._bucket(g.name);
        return html`<section class="card" aria-labelledby=${`g-${g.id}`}>
          <div class="card-head agents-head">
            <h2 id=${`g-${g.id}`} class="mono">${g.name}</h2>
            ${chip('group')}
            <span><a href=${href('projects', { group: g.name })}>${g.project_count} project${g.project_count === 1 ? '' : 's'}</a> shared by every member</span>
            <span>${members.length} member${members.length === 1 ? '' : 's'}</span>
            ${bucket ? html`<span>bucket <a class="mono" href=${href('handoffs', { bucket })}>${bucket}</a></span>` : nothing}
          </div>
          ${this._members(d, members, { grouped: true })}
        </section>`;
      }) : html`<section class="card">${empty('No key groups yet. A group gives several keys one shared project list.',
        html`<button class="btn" type="button" @click=${() => setQuery({ newgroup: '1' }, { replace: true })}>New group</button>`)}</section>`}
      <div class="split">
        <section class="card pane-main" aria-labelledby="g-none">
          <div class="card-head"><h2 id="g-none">Keys outside a group</h2>
            <span class="muted">Reach only their own list, as before groups existed.</span></div>
          ${this._members(d, outside, { grouped: false })}
        </section>
        <section class="card card-pad pane-side" aria-labelledby="g-how">
          <h2 id="g-how">How a group behaves</h2>
          <ul class="agents-how muted">
            <li>A member reaches the group's projects plus its own list.</li>
            <li>A project any member claims joins the group, so members never drift apart.</li>
            <li>Members can see each other's last use without the admin key.</li>
            <li>Revoking one member leaves the others working.</li>
          </ul>
        </section>
      </div>`;
  }

  render() {
    const q = this.query;
    return html`<div class="page">
      <div class="row base">
        <h1>Agents &amp; groups</h1>
        <span class="muted">One key per machine, one shared grant per group.</span>
        <span class="push row tight">
          <button class="btn" type="button" aria-expanded=${String(!!q.newgroup)}
            @click=${() => setQuery({ newgroup: q.newgroup ? '' : '1' }, { replace: true })}>New group</button>
          <a class="btn pri" href=${href('keys', { new: '1' })}>New key</a>
        </span>
      </div>
      ${resourceView(this.data, (d) => this._body(d), { label: 'Reading keys and groups' })}
    </div>`;
  }
}

customElements.define('ep-agents', EpAgents);
