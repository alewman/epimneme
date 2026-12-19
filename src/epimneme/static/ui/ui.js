// SPDX-License-Identifier: MIT
// Shared pieces: every page builds from these, so they look and behave alike.
// All are functions returning Lit templates. Values are escaped by Lit: never
// build markup from strings.
import { html, nothing } from './vendor/lit-core.min.js';

// ── formatting ──────────────────────────────────────────────────────────────

export function ago(ts) {
  if (!ts) return 'never';
  const s = Math.floor((Date.now() - new Date(ts).getTime()) / 1000);
  if (!Number.isFinite(s)) return String(ts);
  if (s < -60) {
    const f = -s;
    if (f < 3600) return `in ${Math.floor(f / 60)} min`;
    if (f < 86400) return `in ${Math.floor(f / 3600)} h`;
    return `in ${Math.floor(f / 86400)} d`;
  }
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  if (s < 86400 * 60) return `${Math.floor(s / 86400)} d ago`;
  return new Date(ts).toLocaleDateString();
}

export function fullTime(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  return Number.isFinite(d.getTime()) ? d.toLocaleString() : String(ts);
}

/** <time> showing "3 h ago" with the exact time as its title. */
export function when(ts, fallback = 'never') {
  if (!ts) return html`<span class="muted">${fallback}</span>`;
  return html`<time datetime=${ts} title=${fullTime(ts)}>${ago(ts)}</time>`;
}

export function truncate(s, n = 140) {
  s = s || '';
  return s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s;
}

export const count = (n) => (typeof n === 'number' ? n.toLocaleString() : '?');

// ── badge ───────────────────────────────────────────────────────────────────

/** tone: '' | 'ok' | 'warn' | 'bad' | 'acc'. Amber ('warn') means "waiting on you", or a caution. */
export function chip(text, tone = '', { mono = false, long = false } = {}) {
  return html`<span class="chip ${tone} ${mono ? 'mono' : ''} ${long ? 'long' : ''}">${text}</span>`;
}

// ── loading / error / empty ─────────────────────────────────────────────────

export function loading(label = 'Loading') {
  return html`<div class="state" role="status"><span class="row"><span class="spin" aria-hidden="true"></span>${label}…</span></div>`;
}

/** Says what failed in the server's own words, and offers a retry when given one. */
export function errorState(error, retry) {
  const status = error && error.status;
  const what = status === 403 ? 'Not allowed' : status === 401 ? 'Signed out' : 'Could not load this';
  return html`<div class="state err" role="alert">
    <span class="what">${what}</span>
    <span>${(error && error.message) || 'Unknown error'}</span>
    ${retry ? html`<button class="btn" type="button" @click=${retry}>Try again</button>` : nothing}
  </div>`;
}

/** An empty result is not an error: say why it is empty and what to do next. */
export function empty(text, action = nothing) {
  return html`<div class="state"><span>${text}</span>${action}</div>`;
}

/** Render a Resource (page.js): spinner, error with retry, or ok(data). */
export function resourceView(res, ok, { label } = {}) {
  if (res.state === 'error') return errorState(res.error, () => res.reload());
  if (res.state !== 'ok') return loading(label);
  return ok(res.data);
}

// ── table ───────────────────────────────────────────────────────────────────

/**
 * dataTable({
 *   label: 'Results',                       // accessible name
 *   columns: [{label: 'Memory', cls: 'c-wide', cell: (row) => html`...`}, ...],
 *   rows,                                   // rows are reused by position, not by key: a control
 *                                           // in a cell sets data-sync-value (EpPage re-syncs it)
 *   rowHeader: 0,                           // index of the column that names the row (a <th scope=row>)
 *   selected: (row) => bool,                // optional highlight
 *   empty: 'Nothing matches.',
 * })
 */
export function dataTable({ label, columns, rows, rowHeader = -1, selected, empty: emptyText = 'Nothing here.' }) {
  if (!rows.length) return empty(emptyText);
  return html`<div class="scroll-x" tabindex="0" role="region" aria-label=${label}>
    <table class="t">
      <thead><tr>${columns.map((c) => html`<th scope="col" class=${c.cls || ''}>${c.label}</th>`)}</tr></thead>
      <tbody>${rows.map((r) => html`<tr class=${selected && selected(r) ? 'sel' : ''}>
        ${columns.map((c, i) => (i === rowHeader
          ? html`<th scope="row" class=${c.cls || ''}>${c.cell(r)}</th>`
          : html`<td class=${c.cls || ''}>${c.cell(r)}</td>`))}
      </tr>`)}</tbody>
    </table>
  </div>`;
}

// ── drawer ──────────────────────────────────────────────────────────────────

/**
 * A detail panel: beside the list on a wide screen, over it on a narrow one.
 * Esc closes it. The caller owns open/closed (usually a query value, so an
 * open drawer is linkable) and renders this only while open.
 */
export function drawer({ id, title, actions = nothing, body, onClose }) {
  const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); onClose(); } };
  return html`<aside class="card drawer" aria-labelledby=${id} @keydown=${onKey}>
    <div class="card-head">
      <h2 id=${id} tabindex="-1">${title}</h2>
      <span class="row tight">${actions}<button class="btn" type="button" data-drawer-close @click=${onClose}>Close</button></span>
    </div>
    <div class="card-pad">${body}</div>
  </aside>`;
}

// ── toast and confirm ───────────────────────────────────────────────────────

/** A short message in the polite live region. tone 'bad' for a failure. */
export function toast(message, tone = '') {
  const host = document.getElementById('toasts');
  if (!host) return;
  const el = document.createElement('div');
  el.className = `toast ${tone}`;
  el.textContent = message;
  host.append(el);
  setTimeout(() => el.remove(), tone === 'bad' ? 8000 : 4000);
}

/**
 * A native <dialog> (focus trap and Esc for free). Resolves true if confirmed.
 * Put the thing acted on in the title: "Forget memory 38f8174d?".
 */
export function confirmDialog({ title, body = '', confirmLabel = 'Confirm', danger = false }) {
  return new Promise((resolve) => {
    const dlg = document.createElement('dialog');
    dlg.className = 'dlg';
    const h = document.createElement('h2');
    h.textContent = title;
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = body;
    const row = document.createElement('div');
    row.className = 'row';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn';
    cancel.textContent = 'Cancel';
    const ok = document.createElement('button');
    ok.type = 'button';
    ok.className = `btn ${danger ? 'danger' : 'pri'}`;
    ok.textContent = confirmLabel;
    row.append(cancel, ok);
    dlg.append(h, p, row);
    cancel.addEventListener('click', () => dlg.close('cancel'));
    ok.addEventListener('click', () => dlg.close('ok'));
    dlg.addEventListener('close', () => { dlg.remove(); resolve(dlg.returnValue === 'ok'); });
    document.body.append(dlg);
    dlg.showModal();
    cancel.focus();
  });
}
