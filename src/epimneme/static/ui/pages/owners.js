// SPDX-License-Identifier: MIT
// Owners: the tenant this admin works in, with what it holds. The server
// lists only the caller's own owner (GET /api/admin/owners): an admin's reach
// ends at its owner, so other tenants, and how many there are, are not shown.
import { html } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href } from '../router.js';
import { count, dataTable, resourceView, when } from '../ui.js';

class EpOwners extends EpPage {
  constructor() {
    super();
    this.owners = new Resource(this);
  }

  connectedCallback() {
    super.connectedCallback();
    this.owners.load(() => api('/api/admin/owners', { signal: this.signal }));
  }

  _table(d) {
    return dataTable({
      label: 'Your owner',
      rows: d.owners || [],
      rowHeader: 0,
      empty: 'The server named no owner for you.',
      columns: [
        { label: 'Name', cell: (o) => (o.name ? html`<span class="mono">${o.name}</span>`
          : html`<span class="muted" title="Your keys carry this owner id, but the owners table has no row for it">unknown</span>`) },
        { label: 'Owner id', cell: (o) => html`<span class="mono wrap-any">${o.id}</span>` },
        { label: 'Projects', cls: 'c-num', cell: (o) => html`<a href=${href('projects')}>${count(o.projects)}</a>` },
        { label: 'Memories', cls: 'c-num', cell: (o) => html`<a href=${href('memories')}>${count(o.memories)}</a>` },
        { label: 'Keys', cls: 'c-num', cell: (o) => html`<a href=${href('keys', { revoked: '1' })}>${count(o.keys)}</a>` },
        { label: 'Live keys', cls: 'c-num', cell: (o) => html`<a href=${href('keys')}>${count(o.live_keys)}</a>` },
        { label: 'Groups', cls: 'c-num', cell: (o) => html`<a href=${href('agents')}>${count(o.groups)}</a>` },
        { label: 'Made', cls: 'nowrap', cell: (o) => when(o.created_at, 'unknown') },
      ],
    });
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Owners</h1>
        <span class="muted">The tenant you work in.</span></div>
      <section class="card" aria-label="Your owner">
        ${resourceView(this.owners, (d) => this._table(d), { label: 'Reading your owner' })}
      </section>
      <section class="card card-pad prose" aria-labelledby="ow-what">
        <h2 id="ow-what">What an owner is</h2>
        <p>Each owner has its own projects, memories, keys and groups; a key works only inside its owner,
          and two owners may each have a project of the same name without seeing each other's.</p>
        <p class="muted">Only your own owner is listed. An admin's reach ends at its owner, so the server does not say
          which other owners exist, or how many. Memories counts those not marked obsolete; Projects leaves out the
          owner's built-in global project.</p>
      </section>
    </div>`;
  }
}

customElements.define('ep-owners', EpOwners);
