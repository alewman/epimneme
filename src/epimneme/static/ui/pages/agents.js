// SPDX-License-Identifier: MIT
// Agents & groups: live keys arranged by key group, with when each was last
// seen, and the keys outside any group. Keys (the flat list) makes and edits
// keys; this page is for who shares a grant with whom: groups are made,
// edited (projects, name) and deleted here, and board names are mapped to keys.
// Address: /ui/agents?newgroup=1&editgroup=<name>&renamegroup=<name>&alias=<board name>
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, dataTable, resourceView, toast, empty, confirmDialog } from '../ui.js';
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

  _load(quiet = false) {
    return this.data.load(async () => {
      const signal = this.signal;
      const [d, gg, al] = await Promise.all([
        loadKeysAndGroups(signal),
        api('/api/admin/group-grants', { signal }),
        api('/api/admin/key-aliases', { signal }),
      ]);
      return { ...d, grants: new Map((gg.groups || []).map((g) => [g.name, g.projects])), aliases: al.aliases || [] };
    }, { quiet });
  }
  _after = () => this._load(true);

  updated(changed) {
    super.updated(changed);
    // Arriving from Overview's "map it": bring the board-name form into view once.
    const a = this.query.alias || '';
    if (a && a !== this._aliasShown) {
      const el = this.querySelector('#al-name');
      if (el) { el.scrollIntoView({ block: 'center' }); el.focus(); this._aliasShown = a; }
    }
  }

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

  // ── group editing ──

  async _saveProjects(e, g, before) {
    e.preventDefault();
    const next = [...new Set(splitList(new FormData(e.target).get('projects')))];
    const removed = before.filter((p) => !next.includes(p));
    const added = next.filter((p) => !before.includes(p));
    if (!removed.length && !added.length) { setQuery({ editgroup: '' }, { replace: true }); return; }
    if (removed.length) {
      const ok = await confirmDialog({
        title: `Remove ${removed.length} project${removed.length === 1 ? '' : 's'} from group ${g.name}?`,
        body: `Members stop reaching ${removed.join(', ')} unless their own list holds it. `
          + 'The projects and their memories are not touched.'
          + (added.length ? ` ${added.join(', ')} will be added.` : ''),
        confirmLabel: 'Remove', danger: true,
      });
      if (!ok) return;
    }
    this._busy = true;
    try {
      // Send only what changed (PATCH, applied under a row lock), so a
      // project a member claimed since this form was filled is kept.
      const res = await api(`/api/admin/groups/${encodeURIComponent(g.name)}/projects`,
        { method: 'PATCH', body: { add: added, remove: removed } });
      const n = (res && res.projects ? res.projects : next).length;
      toast(`Group ${g.name} now holds ${n} project${n === 1 ? '' : 's'}`);
      setQuery({ editgroup: '' }, { replace: true });
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _editForm(d, g) {
    const before = d.grants.get(g.name) || [];
    return html`<form class="card-pad keys-form" aria-label=${`Projects of group ${g.name}`} @submit=${(e) => this._saveProjects(e, g, before)}>
      <div class="col tight keys-wide"><label for=${`gp-${g.id}`} class="lbl">Projects every member of ${g.name} reaches</label>
        <textarea id=${`gp-${g.id}`} name="projects" class="in mono" rows="3" .value=${before.join(', ')}></textarea>
        <span class="faint small">Comma or space separated. A group cannot hold <span class="mono">*</span>.
          A project a member claims later is added here by itself.</span></div>
      <div class="row keys-wide"><button class="btn pri" type="submit" ?disabled=${this._busy}>Save projects</button>
        <button class="btn" type="button" @click=${() => setQuery({ editgroup: '' }, { replace: true })}>Cancel</button></div>
    </form>`;
  }

  async _rename(e, g) {
    e.preventDefault();
    const name = String(new FormData(e.target).get('name') || '').trim();
    if (!name || name === g.name) { setQuery({ renamegroup: '' }, { replace: true }); return; }
    const bucket = this._bucket(g.name);
    if (bucket) {
      const ok = await confirmDialog({
        title: `Rename group ${g.name} to ${name}?`,
        body: `Hand-off bucket ${bucket} may be mapped to the name ${g.name} in the server's settings `
          + '(EPIMNEME_HANDOFF_KEY_BUCKETS). Members without an entry of their own lose that bucket until the setting names the new group.',
        confirmLabel: 'Rename',
      });
      if (!ok) return;
    }
    this._busy = true;
    try {
      const r = await api(`/api/admin/groups/${encodeURIComponent(g.name)}/name`, { method: 'PUT', body: { name } });
      toast(`Group ${g.name} is now ${name}`);
      if (r && r.handoff_note) toast(`Note: ${r.handoff_note}`, 'bad');
      setQuery({ renamegroup: '' }, { replace: true });
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _renameForm(g) {
    return html`<form class="card-pad keys-form" aria-label=${`Rename group ${g.name}`} @submit=${(e) => this._rename(e, g)}>
      <div class="col tight"><label for=${`gr-${g.id}`} class="lbl">New name</label>
        <input id=${`gr-${g.id}`} name="name" class="in mono" required autocomplete="off" pattern="[A-Za-z0-9._\\-]{1,64}"
          title="Letters, digits, '.', '_' and '-'" .value=${g.name}></div>
      <div class="row keys-wide"><button class="btn pri" type="submit" ?disabled=${this._busy}>Rename</button>
        <button class="btn" type="button" @click=${() => setQuery({ renamegroup: '' }, { replace: true })}>Cancel</button>
        <span class="faint small">Members keep their grant: they belong to the group, not to its name.</span></div>
    </form>`;
  }

  async _deleteGroup(g, members) {
    const names = members.map((k) => k.name);
    const ok = await confirmDialog(names.length ? {
      title: `Take ${names.length} key${names.length === 1 ? '' : 's'} out of ${g.name} and delete it?`,
      body: `A group with keys in it cannot be deleted. ${names.join(', ')} will be taken out first: `
        + 'each keeps only its own project list and loses the group\'s. Then the group is deleted. The projects are not touched.',
      confirmLabel: 'Take out and delete', danger: true,
    } : {
      title: `Delete group ${g.name}?`,
      body: 'It holds no live key. Its project list goes; the projects and their memories are not touched.',
      confirmLabel: 'Delete', danger: true,
    });
    if (!ok) return;
    this._busy = true;
    try {
      // One request: the server takes the members out and deletes the group
      // in a single transaction, so a failure leaves nothing half done.
      await api(`/api/admin/groups/${encodeURIComponent(g.name)}${names.length ? '?force=true' : ''}`,
        { method: 'DELETE' });
      toast(`Group ${g.name} deleted`);
      setQuery({ editgroup: '', renamegroup: '' }, { replace: true });
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
      await this._load(true);
    } finally {
      this._busy = false;
    }
  }

  // ── board names (aliases) ──

  async _mapAlias(e, d) {
    e.preventDefault();
    const f = new FormData(e.target);
    const alias = String(f.get('alias') || '').trim();
    const key = String(f.get('key') || '');
    if (!alias || !key) return;
    const prev = d.aliases.find((a) => a.alias === alias);
    if (prev && prev.key !== key) {
      const ok = await confirmDialog({
        title: `Move board name ${alias} to ${key}?`,
        body: `It is mapped to ${prev.key} now.`, confirmLabel: 'Move',
      });
      if (!ok) return;
    }
    this._busy = true;
    try {
      await api(`/api/admin/key-aliases/${encodeURIComponent(alias)}`, { method: 'PUT', body: { key } });
      toast(`${alias} now stands for ${key}`);
      e.target.reset();
      setQuery({ alias: '' }, { replace: true });
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  async _unmapAlias(a) {
    const ok = await confirmDialog({
      title: `Remove board name ${a.alias}?`,
      body: `Overview will no longer take ${a.alias} to be ${a.key}. The key is not touched.`,
      confirmLabel: 'Remove', danger: true,
    });
    if (!ok) return;
    try {
      await api(`/api/admin/key-aliases/${encodeURIComponent(a.alias)}`, { method: 'DELETE' });
      toast(`Removed ${a.alias}`);
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    }
  }

  _aliases(d, live) {
    const q = this.query;
    return html`<section class="card" aria-labelledby="al-title">
      <div class="card-head"><h2 id="al-title">Board names</h2>
        <span class="muted">Which key a <span class="mono">to:</span> or <span class="mono">from:</span> name on the boards stands for.
          Overview uses it for "Key last used".</span></div>
      ${dataTable({
        label: 'Board names',
        rows: d.aliases,
        rowHeader: 0,
        empty: 'No board name is mapped. Without one, a name counts only if a key has exactly that name.',
        columns: [
          { label: 'Board name', cell: (a) => html`<span class="mono">${a.alias}</span>` },
          { label: 'Key', cell: (a) => html`<a class="mono" href=${href('keys', { key: a.key })}>${a.key}</a>${a.revoked ? html` ${chip('revoked', 'bad')}` : nothing}` },
          { label: 'Key last used', cls: 'nowrap', cell: (a) => when(a.last_used) },
          { label: 'Actions', cls: 'nowrap', cell: (a) => html`<button class="btn danger" type="button" @click=${() => this._unmapAlias(a)}>Remove</button>` },
        ],
      })}
      <form class="card-pad keys-form" aria-label="Map a board name" @submit=${(e) => this._mapAlias(e, d)}>
        <div class="col tight"><label for="al-name" class="lbl">Board name</label>
          <input id="al-name" name="alias" class="in mono" required autocomplete="off" pattern="[A-Za-z0-9._\\-]{1,64}"
            title="Letters, digits, '.', '_' and '-'" placeholder="e.g. coordinator" .value=${q.alias || ''}></div>
        <div class="col tight"><label for="al-key" class="lbl">Key</label>
          <select id="al-key" name="key" class="in" required>
            <option value="">pick a key</option>
            ${live.map((k) => html`<option value=${k.name}>${k.name}</option>`)}
          </select></div>
        <div class="row keys-wide"><button class="btn pri" type="submit" ?disabled=${this._busy}>Map</button>
          <span class="faint small">A name stands for one key; mapping it again moves it.</span></div>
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
        { label: 'Runs on', cell: (k) => html`<a href=${href('keys', { key: k.name })} title="A note shown to admins; edit it on the key">${k.runs_on || html`<span class="faint">no note</span>`}</a>` },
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
    const q = this.query;
    return html`
      ${q.newgroup ? this._newGroup(d) : nothing}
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
            <span class="push row tight">
              <button class="btn" type="button" aria-expanded=${String(q.editgroup === g.name)}
                @click=${() => setQuery({ editgroup: q.editgroup === g.name ? '' : g.name, renamegroup: '' }, { replace: true })}>Projects</button>
              <button class="btn" type="button" aria-expanded=${String(q.renamegroup === g.name)}
                @click=${() => setQuery({ renamegroup: q.renamegroup === g.name ? '' : g.name, editgroup: '' }, { replace: true })}>Rename</button>
              <button class="btn danger" type="button" ?disabled=${this._busy} @click=${() => this._deleteGroup(g, members)}>Delete</button>
            </span>
          </div>
          ${q.editgroup === g.name ? this._editForm(d, g) : nothing}
          ${q.renamegroup === g.name ? this._renameForm(g) : nothing}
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
            <li>A group with live keys in it cannot be deleted; Delete offers to take them out first.</li>
          </ul>
        </section>
      </div>
      ${this._aliases(d, live)}`;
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
