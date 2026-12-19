// SPDX-License-Identifier: MIT
// What the Keys and Agents & groups pages share: reading keys and groups,
// the destructive actions (cycle, revoke) and the one-time secret dialog.
import { html } from './vendor/lit-core.min.js';
import { api } from './api.js';
import { chip, confirmDialog, toast } from './ui.js';

/** {keys, groups, groupName: Map(group id -> name)} */
export async function loadKeysAndGroups(signal) {
  const [k, g] = await Promise.all([
    api('/api/admin/keys', { signal }),
    api('/api/admin/groups', { signal }),
  ]);
  const groups = g.groups || [];
  return { keys: k.keys || [], groups, groupName: new Map(groups.map((x) => [x.id, x.name])) };
}

export const isRevoked = (k) => !!k.revoked_at;
export const isExpired = (k) => !!k.expires_at && new Date(k.expires_at).getTime() < Date.now();

export function keyState(k) {
  if (isRevoked(k)) return chip('revoked', 'bad');
  if (isExpired(k)) return chip('expired', 'warn');
  return chip('active', 'ok');
}

export function roleChip(role) {
  return chip(role, role === 'admin' ? 'warn' : '');
}

/** What a key's own list grants, in words. */
export function projectsText(k) {
  const p = k.projects || [];
  if (k.role === 'admin' || p.includes('*')) return 'all projects';
  if (!p.length) return k.group_id ? 'none of its own' : 'none: reaches nothing';
  return p.join(', ');
}

/**
 * Show a new secret once: a read-only field, a copy button, and Done. Built
 * with DOM calls (textContent and .value), never markup strings. The secret
 * lives only in this dialog and is dropped when it closes.
 */
export function secretDialog({ title, body }, secret) {
  return new Promise((resolve) => {
    const dlg = document.createElement('dialog');
    dlg.className = 'dlg';
    dlg.setAttribute('aria-labelledby', 'secret-title');
    const h = document.createElement('h2');
    h.id = 'secret-title';
    h.textContent = title;
    const p = document.createElement('p');
    p.className = 'muted';
    p.textContent = body;
    const lbl = document.createElement('label');
    lbl.className = 'lbl';
    lbl.htmlFor = 'secret-value';
    lbl.textContent = 'Secret';
    const input = document.createElement('input');
    input.id = 'secret-value';
    input.className = 'in mono secret';
    input.readOnly = true;
    input.autocomplete = 'off';
    input.spellcheck = false;
    input.value = secret;
    input.addEventListener('focus', () => input.select());
    const row = document.createElement('div');
    row.className = 'row';
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'btn';
    copy.textContent = 'Copy';
    const done = document.createElement('button');
    done.type = 'button';
    done.className = 'btn pri';
    done.textContent = 'Done';
    row.append(copy, done);
    dlg.append(h, p, lbl, input, row);
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(input.value);
        toast('Copied');
      } catch (e) {
        input.focus();
        toast('Could not copy: select the field and copy it by hand', 'bad');
      }
    });
    done.addEventListener('click', () => dlg.close());
    dlg.addEventListener('close', () => { input.value = ''; dlg.remove(); resolve(); });
    document.body.append(dlg);
    dlg.showModal();
    input.focus();
  });
}

/**
 * Rotate a key; resolves true when done. The server's cycle deletes the row
 * and makes a new one, which drops the key's group (OBSERVED in
 * cycle_api_key, 2026-12-18), so a grouped key is put back in its group here.
 */
export async function cycleKey(k, groupName = null) {
  const ok = await confirmDialog({
    title: `Cycle key ${k.name}?`,
    body: 'The current secret stops working at once and a new one is made with the same name, role and projects. '
      + 'The new secret is shown once, for you to carry to the machine that uses it.',
    confirmLabel: 'Cycle', danger: true,
  });
  if (!ok) return false;
  try {
    const r = await api(`/api/admin/keys/${encodeURIComponent(k.name)}/cycle`, { method: 'POST' });
    let note = '';
    if (groupName) {
      try {
        await api(`/api/admin/keys/${encodeURIComponent(k.name)}/group`, { method: 'PUT', body: { group: groupName } });
      } catch (e) {
        note = ` It could not be put back in group ${groupName} (${e.message}): do that from Agents & groups.`;
      }
    }
    await secretDialog({ title: `New secret for ${k.name}`,
      body: `Copy it now: it is not stored here and will not be shown again.${note}` }, r.key);
    return true;
  } catch (e) {
    toast(e.message, 'bad');
    return false;
  }
}

/** Revoke a key; resolves true when done. */
export async function revokeKey(k) {
  const ok = await confirmDialog({
    title: `Revoke key ${k.name}?`,
    body: k.group_id
      ? 'Whatever uses it stops working at once. The other members of its group keep working.'
      : 'Whatever uses it stops working at once. This cannot be undone; make a new key instead.',
    confirmLabel: 'Revoke', danger: true,
  });
  if (!ok) return false;
  try {
    await api(`/api/admin/keys/${encodeURIComponent(k.name)}`, { method: 'DELETE' });
    toast(`Revoked ${k.name}`);
    return true;
  } catch (e) {
    toast(e.message, 'bad');
    return false;
  }
}

/** Put a key in a group, or take it out with group null. */
export async function setGroup(k, group) {
  try {
    await api(`/api/admin/keys/${encodeURIComponent(k.name)}/group`, { method: 'PUT', body: { group } });
    toast(group ? `${k.name} is now in ${group}` : `${k.name} left its group`);
    return true;
  } catch (e) {
    toast(e.message, 'bad');
    return false;
  }
}

/** A <select> of groups for one key; changes on pick (taking a key out asks first). */
export function groupPicker(k, groups, after, { id } = {}) {
  const cur = k.group_id ? (groups.find((g) => g.id === k.group_id) || {}).name || '' : '';
  const change = async (e) => {
    const next = e.target.value || null;
    if (!next && cur) {
      const ok = await confirmDialog({
        title: `Take ${k.name} out of ${cur}?`,
        body: 'It keeps only its own project list and loses the group\'s.',
        confirmLabel: 'Take out', danger: true,
      });
      if (!ok) { e.target.value = cur; return; }
    }
    if (await setGroup(k, next)) after();
    else e.target.value = cur;
  };
  return html`<select class="in" id=${id || `grp-${k.name}`} aria-label=${`Group of ${k.name}`} @change=${change}>
    <option value="" ?selected=${!cur}>no group</option>
    ${groups.map((g) => html`<option value=${g.name} ?selected=${g.name === cur}>${g.name}</option>`)}
  </select>`;
}
