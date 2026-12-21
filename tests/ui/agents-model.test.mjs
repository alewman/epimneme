// SPDX-License-Identifier: MIT
// Run by tests/test_ui.py (skipped when Node is absent), or directly:
//   node tests/ui/agents-model.test.mjs
import assert from 'node:assert/strict';
import { keyForName } from '../../src/epimneme/static/ui/agents-model.js';

const keys = [
  { name: 'coordinator-emu', last_used: '2026-12-20T10:00:00+00:00' },
  { name: 'deepseek-pc', last_used: '2026-12-19T09:00:00+00:00' },
  { name: 'coordinator', last_used: '2026-01-01T00:00:00+00:00' },
];
const aliases = [
  { alias: 'coordinator', key: 'coordinator-emu', last_used: '2026-12-20T10:00:00+00:00', revoked: false },
  { alias: 'gaming', key: 'gaming-pc-claude', last_used: null, revoked: true },
];

// The mapping wins over a key that happens to share the name.
assert.deepEqual(keyForName('coordinator', keys, aliases),
  { key: 'coordinator-emu', last_used: '2026-12-20T10:00:00+00:00', via: 'alias', revoked: false });
// Without a mapping, only an exact key name counts.
assert.deepEqual(keyForName('deepseek-pc', keys, aliases),
  { key: 'deepseek-pc', last_used: '2026-12-19T09:00:00+00:00', via: 'name', revoked: false });
// A mapping to a revoked key says so rather than falling back to a name.
assert.equal(keyForName('gaming', keys, aliases).revoked, true);
// No prefix guessing.
assert.equal(keyForName('deepseek', keys, aliases), null);
assert.equal(keyForName('coordinator-', keys, []), null);
// Before the mapping existed (no aliases readable), the old exact match holds.
assert.equal(keyForName('coordinator', keys, null).key, 'coordinator');
assert.equal(keyForName('', keys, aliases), null);

console.log('agents-model: ok');
