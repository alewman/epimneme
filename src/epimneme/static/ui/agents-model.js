// SPDX-License-Identifier: MIT
// Which key a board name stands for. No DOM: tested with Node
// (tests/ui/agents-model.test.mjs).
//
// A board name (`to:coordinator`) is the agents' own convention; a key name
// (`coordinator-emu`) is the server's. An admin maps one to the other on
// Agents & groups (GET /api/admin/key-aliases). The mapping wins; without
// one, only a key of exactly that name counts. Nothing is guessed from a
// shared prefix: `coordinator` is never taken to be `coordinator-emu`.

/**
 * keyForName('coordinator', keys, aliases)
 *   keys:    live keys [{name, last_used}]
 *   aliases: [{alias, key, last_used, revoked}]
 * -> {key, last_used, via: 'alias' | 'name', revoked} or null
 */
export function keyForName(name, keys, aliases) {
  if (!name) return null;
  const a = (aliases || []).find((x) => x.alias === name);
  if (a) return { key: a.key, last_used: a.last_used || null, via: 'alias', revoked: !!a.revoked };
  const k = (keys || []).find((x) => x.name === name);
  if (k) return { key: k.name, last_used: k.last_used || null, via: 'name', revoked: false };
  return null;
}
