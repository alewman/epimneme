// SPDX-License-Identifier: MIT
// Projects: every project the caller can see, with its memory count, the
// group whose grant holds it, and the two switches (persistent, log mode).
// Address: /ui/projects?q=saturn&group=emu-agents&boards=1&sort=memories
//   group: a group name, or "-" for projects in no group's grant.
import { html, nothing } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href, setQuery } from '../router.js';
import { chip, when, count, dataTable, resourceView, toast, confirmDialog } from '../ui.js';

const NO_GROUP = '-';

class EpProjects extends EpPage {
  static properties = { _busy: { state: true } };

  constructor() {
    super();
    this.list = new Resource(this);     // [{name, persistent_memories, log_mode, created_at, ...}]
    this.counts = new Resource(this);   // {by_project} or null (not an admin)
    this.grants = new Resource(this);   // Map(project -> [group names]) or null (not an admin)
    this._busy = '';                    // "<switch>:<project>" while a switch is saving
  }

  connectedCallback() {
    super.connectedCallback();
    const signal = this.signal;
    this.list.load(async () => (await api('/api/projects', { signal })).projects
      .sort((a, b) => a.name.localeCompare(b.name)));
    // Admin-only extras: a key that may not read them still gets the list.
    this.counts.load(async () => {
      try { return (await api('/api/stats/detailed', { signal })).by_project || {}; } catch (e) { if (e.denied) return null; throw e; }
    });
    this.grants.load(async () => {
      try {
        const r = await api('/api/admin/group-grants', { signal });
        const m = new Map();
        for (const g of r.groups || []) for (const p of g.projects) m.set(p, [...(m.get(p) || []), g.name]);
        return { map: m, names: (r.groups || []).map((g) => g.name) };
      } catch (e) { if (e.denied) return null; throw e; }
    });
  }

  _groupsOf(name) {
    const g = this.grants.state === 'ok' && this.grants.data ? this.grants.data.map.get(name) : null;
    return g || [];
  }

  _count(name) {
    if (this.counts.state !== 'ok' || !this.counts.data) return null;
    return this.counts.data[name] || 0;
  }

  _rows(all) {
    const q = this.query;
    const needle = (q.q || '').trim().toLowerCase();
    let rows = all.filter((p) => (!needle || p.name.toLowerCase().includes(needle))
      && (!q.boards || p.log_mode)
      && (!q.group || (q.group === NO_GROUP ? !this._groupsOf(p.name).length : this._groupsOf(p.name).includes(q.group))));
    if (q.sort === 'memories') rows = [...rows].sort((a, b) => (this._count(b.name) || 0) - (this._count(a.name) || 0));
    return rows;
  }

  async _toggle(p, which) {
    const on = which === 'persistent' ? p.persistent_memories : p.log_mode;
    if (on) {
      const ok = await confirmDialog(which === 'persistent'
        ? { title: `Turn off Persistent for ${p.name}?`, body: 'Its memories start to fade and can be garbage-collected again.', confirmLabel: 'Turn off', danger: true }
        : { title: `Turn off log mode for ${p.name}?`, body: 'Near-duplicate writes are refused again and reflection may merge its memories. A message board needs log mode on.', confirmLabel: 'Turn off', danger: true });
      if (!ok) return;
    }
    this._busy = `${which}:${p.name}`;
    try {
      const path = which === 'persistent' ? 'persistent' : 'log-mode';
      await api(`/api/projects/${encodeURIComponent(p.name)}/${path}`, { method: on ? 'DELETE' : 'POST' });
      if (which === 'persistent') p.persistent_memories = !on; else p.log_mode = !on;
      toast(`${which === 'persistent' ? 'Persistent' : 'Log mode'} ${on ? 'off' : 'on'} for ${p.name}`);
    } catch (e) {
      toast(e.message, 'bad');
    } finally {
      this._busy = '';
    }
  }

  _switch(p, which) {
    const on = which === 'persistent' ? p.persistent_memories : p.log_mode;
    const label = which === 'persistent' ? 'Persistent' : 'Log mode';
    const onText = which === 'persistent' ? 'On: never fades' : 'On: kept as written';
    return html`<button class="btn" type="button" role="switch" aria-checked=${String(!!on)}
      aria-label=${`${label}, ${p.name}`} ?disabled=${this._busy === `${which}:${p.name}`}
      @click=${() => this._toggle(p, which)}>${on ? onText : 'Off'}</button>`;
  }

  _filters(all) {
    const q = this.query;
    const grants = this.grants.state === 'ok' ? this.grants.data : null;
    const groupBtn = (value, label) => html`<a class="btn" href=${href('projects', { ...q, group: value })}
      aria-current=${(q.group || '') === value ? 'true' : nothing}>${label}</a>`;
    return html`<div class="card card-pad">
      <form class="row" role="search" @submit=${(e) => e.preventDefault()}>
        <label for="pq" class="lbl">Filter</label>
        <input id="pq" class="in grow" type="search" placeholder="Part of a project name" autocomplete="off"
          .value=${q.q || ''} @input=${(e) => setQuery({ q: e.target.value }, { replace: true })}>
        <button class="btn" type="button" aria-pressed=${String(!!q.boards)} title="Projects in log mode"
          @click=${() => setQuery({ boards: q.boards ? '' : '1' }, { replace: true })}>Boards only</button>
        <label for="psort" class="lbl">Sort</label>
        <select id="psort" class="in" @change=${(e) => setQuery({ sort: e.target.value }, { replace: true })}>
          <option value="" ?selected=${q.sort !== 'memories'}>by name</option>
          <option value="memories" ?selected=${q.sort === 'memories'} ?disabled=${!this.counts.data}>most memories first</option>
        </select>
      </form>
      ${grants && grants.names.length ? html`<div class="row tight" role="group" aria-label="Group">
        ${groupBtn('', 'All groups')}
        ${grants.names.map((g) => groupBtn(g, g))}
        ${groupBtn(NO_GROUP, 'No group')}
      </div>` : nothing}
      <span class="faint small">${all.length.toLocaleString()} project${all.length === 1 ? '' : 's'} you can see${grants && grants.names.length
        ? `: ${grants.names.map((g) => `${all.filter((p) => this._groupsOf(p.name).includes(g)).length} in ${g}`).join(', ')}` : ''}.</span>
    </div>`;
  }

  _table(all) {
    const rows = this._rows(all);
    const q = this.query;
    const countsKnown = this.counts.state === 'ok' && !!this.counts.data;
    const grantsKnown = this.grants.state === 'ok' && !!this.grants.data;
    const table = dataTable({
      label: 'Projects',
      rows,
      rowHeader: 0,
      empty: all.length ? 'No project matches. Clear the filter or pick another group.'
        : 'No projects yet. A project appears when an agent first writes to it.',
      columns: [
        { label: 'Project', cell: (p) => html`<span class="row tight">
          <a class="mono" href=${href('memories', { project: p.name })} title="Its memories">${p.name}</a>
          ${p.log_mode ? html`<a class="chip acc proj-board" href=${href('boards', { project: p.name })}>board</a>` : nothing}
        </span>${p.description ? html`<div class="faint small">${p.description}</div>` : nothing}` },
        ...(grantsKnown ? [{ label: 'Group', cell: (p) => {
          const g = this._groupsOf(p.name);
          return g.length ? html`<span class="mono">${g.join(', ')}</span>` : html`<span class="muted">none</span>`;
        } }] : []),
        ...(countsKnown ? [{ label: 'Memories', cls: 'c-num', cell: (p) => count(this._count(p.name)) }] : []),
        { label: 'Persistent', cell: (p) => this._switch(p, 'persistent') },
        { label: 'Log mode', cell: (p) => this._switch(p, 'log') },
        { label: 'Created', cls: 'nowrap', cell: (p) => when(p.created_at) },
      ],
    });
    return html`${table}
      <div class="card-foot">
        <span>${rows.length.toLocaleString()} shown of ${all.length.toLocaleString()}${q.sort === 'memories' ? ', most memories first' : ', by name'}</span>
        ${countsKnown ? html`<span class="faint small">Counts are memories not marked obsolete.</span>` : nothing}
      </div>`;
  }

  render() {
    return html`<div class="page">
      <div class="row base">
        <h1>Projects</h1>
        <span class="muted">Every project you can see. A name opens its memories.</span>
      </div>
      ${this.list.state === 'ok' ? this._filters(this.list.data) : nothing}
      ${this.counts.state === 'ok' && !this.counts.data ? html`<p class="muted small">Memory counts and groups need an admin sign-in; they are not shown.</p>` : nothing}
      <div class="split">
        <section class="card pane-main" aria-label="Project list">
          ${resourceView(this.list, (all) => this._table(all), { label: 'Reading projects' })}
        </section>
        <aside class="card card-pad pane-side proj-help" aria-labelledby="pr-sw">
          <h2 id="pr-sw">The two switches</h2>
          <div class="col tight">
            <span class="strong">Persistent</span>
            <span class="muted">Memories in the project never fade and are never garbage-collected. For reference material that must stay.</span>
          </div>
          <div class="col tight">
            <span class="strong">Log mode</span>
            <span class="muted">Every write is kept as written: no near-duplicate check, no merging by reflection. For message boards. Independent of Persistent.</span>
          </div>
          <div class="col tight">
            <span class="strong">Groups</span>
            <span class="muted">A project first written by a group member joins that group's grant. Reserved names (<span class="mono">*</span>, <span class="mono">__global__</span>) are refused to everyone.</span>
          </div>
        </aside>
      </div>
    </div>`;
  }
}

customElements.define('ep-projects', EpProjects);
