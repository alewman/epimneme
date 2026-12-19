// SPDX-License-Identifier: MIT
// Owners: the tenants of this server. There is no owner endpoint yet, so
// this page says what it will hold and shows only what the keys list gives
// away: the owner id each of your keys belongs to.
import { html } from '../vendor/lit-core.min.js';
import { api } from '../api.js';
import { EpPage, Resource } from '../page.js';
import { href } from '../router.js';
import { dataTable, resourceView, when } from '../ui.js';

class EpOwners extends EpPage {
  constructor() {
    super();
    this.keys = new Resource(this);
  }

  connectedCallback() {
    super.connectedCallback();
    this.keys.load(async () => (await api('/api/admin/keys', { signal: this.signal })).keys || []);
  }

  _seen(keys) {
    const by = new Map();
    for (const k of keys) {
      const id = k.owner_id || '(none recorded)';
      const o = by.get(id) || { id, keys: 0, live: 0, first: k.created_at };
      o.keys += 1;
      if (!k.revoked_at) o.live += 1;
      if (k.created_at && (!o.first || k.created_at < o.first)) o.first = k.created_at;
      by.set(id, o);
    }
    return dataTable({
      label: 'Owners seen on your keys',
      rows: [...by.values()],
      rowHeader: 0,
      empty: 'You have no keys, so no owner id to show.',
      columns: [
        { label: 'Owner id', cell: (o) => html`<span class="mono wrap-any">${o.id}</span>` },
        { label: 'Keys', cls: 'c-num', cell: (o) => html`<a href=${href('keys', { revoked: '1' })}>${o.keys}</a>` },
        { label: 'Live keys', cls: 'c-num', cell: (o) => o.live },
        { label: 'Oldest key', cls: 'nowrap', cell: (o) => when(o.first) },
      ],
    });
  }

  render() {
    return html`<div class="page">
      <div class="row base"><h1>Owners</h1>
        <span class="muted">The tenants of this server. There is one today.</span></div>
      <section class="card card-pad prose" aria-labelledby="ow-what">
        <h2 id="ow-what">What this page will hold</h2>
        <p>Each owner has its own projects, memories and keys; a key works only inside its owner.
          This page is meant to list the owners with their names, how many projects and keys each holds,
          and when each was made.</p>
        <p class="muted">The server has no endpoint that lists owners yet, so none of that is shown.
          Below is only what the keys list already says: the owner id your own keys belong to.</p>
      </section>
      <section class="card" aria-label="Owners seen on your keys">
        ${resourceView(this.keys, (k) => this._seen(k), { label: 'Reading keys' })}
      </section>
    </div>`;
  }
}

customElements.define('ep-owners', EpOwners);
