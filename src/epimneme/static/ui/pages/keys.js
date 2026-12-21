// SPDX-License-Identifier: MIT
// Keys: every API key of this owner, flat. Make, edit, cycle, revoke, group.
// Agents & groups shows the same keys arranged by group.
// Address: /ui/keys?q=coord&revoked=1&new=1&key=<name>
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, fullTime, dataTable, drawer, resourceView, toast } from '../ui.js';
import { loadKeysAndGroups, keyState, roleChip, projectsText, isRevoked, cycleKey, revokeKey, groupPicker, secretDialog } from '../keys-shared.js';

const splitList = (s) => String(s || '').split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);

class EpKeys extends EpPage {
  static properties = { _busy: { state: true }, _role: { state: true } };

  constructor() {
    super();
    this.data = new Resource(this);
    this._busy = false;
    this._role = 'agent';     // the new-key form's role, so the projects field can hide
  }

  connectedCallback() {
    super.connectedCallback();
    this._load();
  }

  _load(quiet = false) {
    return this.data.load(() => loadKeysAndGroups(this.signal), { quiet });
  }

  _after = () => this._load(true);

  // ── new key ──

  async _create(e) {
    e.preventDefault();
    const f = new FormData(e.target);
    const name = String(f.get('name') || '').trim();
    const role = f.get('role');
    const days = parseInt(f.get('days'), 10);
    const group = f.get('group') || null;
    const body = { name, role, projects: role === 'admin' ? [] : splitList(f.get('projects')) };
    if (days > 0) body.expires_in_days = days;
    this._busy = true;
    try {
      const r = await api('/api/admin/keys', { method: 'POST', body });
      let note = '';
      if (group && role !== 'admin') {
        try {
          await api(`/api/admin/keys/${encodeURIComponent(name)}/group`, { method: 'PUT', body: { group } });
        } catch (err) {
          note = ` It could not be put in group ${group} (${err.message}).`;
        }
      }
      e.target.reset();
      this._role = 'agent';
      setQuery({ new: '' }, { replace: true });
      await secretDialog({ title: `Key ${name} made`,
        body: `Copy the secret now: it is not stored here and will not be shown again.${note}` }, r.key);
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  _newForm(groups) {
    const close = () => setQuery({ new: '' }, { replace: true });
    return html`<section class="card" aria-labelledby="nk-title">
      <div class="card-head"><h2 id="nk-title">New key</h2>
        <button class="btn" type="button" @click=${close}>Cancel</button></div>
      <form class="card-pad keys-form" @submit=${(e) => this._create(e)}>
        <div class="col tight"><label for="nk-name" class="lbl">Name</label>
          <input id="nk-name" name="name" class="in mono" required autocomplete="off" pattern="[A-Za-z0-9._\\-]+"
            title="Letters, digits, '.', '_' and '-'" placeholder="one per machine, e.g. gaming-pc-claude"></div>
        <div class="col tight"><label for="nk-role" class="lbl">Role</label>
          <select id="nk-role" name="role" class="in" @change=${(e) => { this._role = e.target.value; }}>
            <option value="agent" ?selected=${this._role === 'agent'}>agent</option>
            <option value="admin" ?selected=${this._role === 'admin'}>admin</option>
          </select></div>
        ${this._role === 'admin' ? html`<p class="muted small keys-wide">An admin key reaches every project of this owner and every admin action.</p>` : html`
          <div class="col tight keys-wide"><label for="nk-projects" class="lbl">Projects of its own</label>
            <input id="nk-projects" name="projects" class="in mono" autocomplete="off" placeholder="comma or space separated; may be empty in a group">
            <span class="faint small">An agent key with no projects and no group reaches nothing.</span></div>
          <div class="col tight"><label for="nk-group" class="lbl">Group</label>
            <select id="nk-group" name="group" class="in">
              <option value="">no group</option>
              ${groups.map((g) => html`<option value=${g.name}>${g.name}</option>`)}
            </select></div>`}
        <div class="col tight"><label for="nk-days" class="lbl">Expires after (days)</label>
          <input id="nk-days" name="days" class="in" type="number" min="1" placeholder="empty: never"></div>
        <div class="row keys-wide"><button class="btn pri" type="submit" ?disabled=${this._busy}>Make key</button>
          <span class="faint small">The secret is shown once, then only its hash is kept.</span></div>
      </form>
    </section>`;
  }

  // ── edit drawer ──

  async _save(e, k) {
    e.preventDefault();
    const f = new FormData(e.target);
    const role = f.get('role');
    const body = { role, projects: role === 'admin' ? ['*'] : splitList(f.get('projects')) };
    this._busy = true;
    try {
      await api(`/api/admin/keys/${encodeURIComponent(k.name)}`, { method: 'PUT', body });
      toast(`Saved ${k.name}`);
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  async _saveRunsOn(e, k) {
    e.preventDefault();
    const runs_on = String(new FormData(e.target).get('runs_on') || '').trim() || null;
    this._busy = true;
    try {
      await api(`/api/admin/keys/${encodeURIComponent(k.name)}/runs-on`, { method: 'PUT', body: { runs_on } });
      toast(runs_on ? `Noted: ${k.name} runs on ${runs_on}` : `Cleared the note on ${k.name}`);
      await this._load(true);
    } catch (err) {
      toast(err.message, 'bad');
    } finally {
      this._busy = false;
    }
  }

  updated(changed) {
    super.updated(changed);
    const r = this.querySelector('form[data-runs-for]');
    if (r && r.dataset.runsFor !== this._runsFor) r.elements.runs_on.value = r.dataset.runsOn;
    this._runsFor = r ? r.dataset.runsFor : null;
    // Unsaved edits belong to the key they were made on: Lit reuses the
    // drawer's form, so when another key opens, put its own values back.
    const f = this.querySelector('form[data-form-for]');
    const name = f ? f.dataset.formFor : null;
    if (f && name !== this._formFor) {
      f.elements.role.value = f.dataset.role;
      f.elements.projects.value = f.dataset.projects;
    }
    this._formFor = name;
  }

  _drawer(d) {
    const name = this.query.key;
    if (!name) return nothing;
    const close = () => setQuery({ key: '' });
    const k = d.keys.find((x) => x.name === name && !isRevoked(x)) || d.keys.find((x) => x.name === name);
    if (!k) {
      return drawer({ id: 'kd-title', title: html`Key <span class="mono">${name}</span>`, onClose: close,
        body: html`<p class="muted">No key of that name.</p>` });
    }
    const live = !isRevoked(k);
    const group = k.group_id ? d.groupName.get(k.group_id) : null;
    const actions = live ? html`
      <button class="btn" type="button" @click=${async () => { if (await cycleKey(k, group)) this._after(); }}>Cycle</button>
      <button class="btn danger" type="button" @click=${async () => { if (await revokeKey(k)) this._after(); }}>Revoke</button>` : nothing;
    const body = html`
      <dl class="kv">
        <dt>State</dt><dd>${keyState(k)}</dd>
        <dt>Prefix</dt><dd class="mono">${k.key_prefix || ''}</dd>
        <dt>Owner</dt><dd class="mono">${k.owner_id || ''}</dd>
        <dt>Group</dt><dd>${live ? groupPicker(k, d.groups, this._after, { id: 'kd-group' }) : (group || 'none')}</dd>
        <dt>Created</dt><dd>${fullTime(k.created_at)}</dd>
        <dt>Expires</dt><dd>${k.expires_at ? fullTime(k.expires_at) : 'never'}</dd>
        <dt>Last used</dt><dd>${k.last_used ? fullTime(k.last_used) : 'never'}</dd>
        <dt>Runs on</dt><dd>${k.runs_on || html`<span class="muted">no note</span>`}</dd>
        ${k.revoked_at ? html`<dt>Revoked</dt><dd>${fullTime(k.revoked_at)}</dd>` : nothing}
      </dl>
      ${live ? html`<form class="col" @submit=${(e) => this._save(e, k)} data-form-for=${k.name}
        data-role=${k.role} data-projects=${(k.projects || []).filter((p) => p !== '*').join(', ')}>
        <h3 class="lbl">Role and projects</h3>
        <label for="kd-role" class="lbl">Role</label>
        <select id="kd-role" name="role" class="in">
          <option value="agent" ?selected=${k.role === 'agent'}>agent</option>
          <option value="admin" ?selected=${k.role === 'admin'}>admin</option>
        </select>
        <label for="kd-projects" class="lbl">Projects of its own</label>
        <textarea id="kd-projects" name="projects" class="in mono" rows="4"
          .value=${(k.projects || []).filter((p) => p !== '*').join(', ')}></textarea>
        <span class="faint small">Ignored for an admin, which reaches every project. ${group ? `The group ${group} adds its own list.` : ''}</span>
        <div class="row"><button class="btn pri" type="submit" ?disabled=${this._busy}>Save</button></div>
      </form>
      <form class="col" @submit=${(e) => this._saveRunsOn(e, k)} data-runs-for=${k.name} data-runs-on=${k.runs_on || ''}>
        <h3 class="lbl">Runs on</h3>
        <label for="kd-runs-on" class="lbl">Where this key is used (a note shown to admins)</label>
        <input id="kd-runs-on" name="runs_on" class="in" maxlength="120" autocomplete="off"
          placeholder="e.g. gaming-pc, WSL" .value=${k.runs_on || ''}>
        <span class="faint small">A machine name or place, for you to tell keys apart. Every admin sees it: never put a secret here.
          Empty clears it.</span>
        <div class="row"><button class="btn" type="submit" ?disabled=${this._busy}>Save note</button></div>
      </form>` : html`<p class="muted">A revoked key cannot be changed. Make a new one instead.</p>`}`;
    return drawer({ id: 'kd-title', title: html`Key <span class="mono">${k.name}</span>`, actions, body, onClose: close });
  }

  // ── list ──

  _table(d) {
    const q = this.query;
    const needle = (q.q || '').trim().toLowerCase();
    const rows = d.keys.filter((k) => (q.revoked || !isRevoked(k))
      && (!needle || k.name.toLowerCase().includes(needle) || (k.runs_on || '').toLowerCase().includes(needle)
        || (k.projects || []).some((p) => p.toLowerCase().includes(needle))));
    const revokedCount = d.keys.filter(isRevoked).length;
    const table = dataTable({
      label: 'API keys',
      rows,
      rowHeader: 0,
      selected: (k) => k.name === q.key,
      empty: d.keys.length ? 'No key matches. Clear the filter, or show revoked keys.' : 'No API keys yet. Make one with New key.',
      columns: [
        { label: 'Key', cell: (k) => html`<a class="mono" href=${href('keys', { ...q, key: k.name })}>${k.name}</a>` },
        { label: 'State', cell: (k) => keyState(k) },
        { label: 'Role', cell: (k) => roleChip(k.role) },
        { label: 'Projects', cls: 'keys-proj', cell: (k) => html`<span class=${(k.projects || []).length ? 'mono' : 'muted'}>${projectsText(k)}</span>` },
        { label: 'Group', cls: 'nowrap', cell: (k) => (k.group_id
          ? html`<a class="mono" href=${href('agents')}>${d.groupName.get(k.group_id) || 'unknown'}</a>`
          : html`<span class="muted">none</span>`) },
        { label: 'Runs on', cell: (k) => (k.runs_on ? k.runs_on : html`<span class="faint">no note</span>`) },
        { label: 'Owner', cell: (k) => html`<span class="mono" title=${k.owner_id || ''}>${(k.owner_id || '').slice(0, 8)}</span>` },
        { label: 'Expires', cls: 'nowrap', cell: (k) => when(k.expires_at, 'never') },
        { label: 'Last used', cls: 'nowrap', cell: (k) => when(k.last_used) },
        { label: 'Actions', cls: 'nowrap', cell: (k) => (isRevoked(k) ? html`<span class="faint">none</span>` : html`<span class="row tight">
          <button class="btn" type="button" @click=${async () => { if (await cycleKey(k, d.groupName.get(k.group_id) || null)) this._after(); }}>Cycle</button>
          <button class="btn danger" type="button" @click=${async () => { if (await revokeKey(k)) this._after(); }}>Revoke</button>
        </span>`) },
      ],
    });
    return html`${table}<div class="card-foot">
      <span>${rows.length} shown of ${d.keys.length}${revokedCount ? `, ${revokedCount} revoked` : ''}</span>
    </div>`;
  }

  render() {
    const q = this.query;
    return html`<div class="page">
      <div class="row base">
        <h1>Keys</h1>
        <span class="muted">One key per machine. A name opens it.</span>
        <span class="push row tight">
          <a class="btn" href=${href('agents')}>By group</a>
          <button class="btn pri" type="button" aria-expanded=${String(!!q.new)} @click=${() => setQuery({ new: q.new ? '' : '1' }, { replace: true })}>New key</button>
        </span>
      </div>
      ${q.new && this.data.state === 'ok' ? this._newForm(this.data.data.groups) : nothing}
      <div class="card card-pad">
        <form class="row" role="search" @submit=${(e) => e.preventDefault()}>
          <label for="kq" class="lbl">Filter</label>
          <input id="kq" class="in grow" type="search" placeholder="Key, project or runs-on note" autocomplete="off"
            .value=${q.q || ''} @input=${(e) => setQuery({ q: e.target.value }, { replace: true })}>
          <button class="btn" type="button" aria-pressed=${String(!!q.revoked)}
            @click=${() => setQuery({ revoked: q.revoked ? '' : '1' }, { replace: true })}>Show revoked</button>
        </form>
      </div>
      <div class="split">
        <section class="card pane-main" aria-label="API keys">
          ${resourceView(this.data, (d) => this._table(d), { label: 'Reading keys' })}
        </section>
        ${this.data.state === 'ok' ? this._drawer(this.data.data) : nothing}
      </div>
    </div>`;
  }
}

customElements.define('ep-keys', EpKeys);
