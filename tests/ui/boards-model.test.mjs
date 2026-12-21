// SPDX-License-Identifier: MIT
// Run by tests/test_ui.py (skipped when Node is absent), or directly:
//   node tests/ui/boards-model.test.mjs
import assert from 'node:assert/strict';
import {
  parseMessage, buildThreads, filterThreads, waitNames, waitingSummary,
  verify, messageTags, boardName, NO_THREAD, threadFromIndex,
} from '../../src/epimneme/static/ui/boards-model.js';

const mem = (id, at, tags, extra = {}) => ({ id, created_at: at, content: `body ${id}`, tags, ...extra });

// Newest first, as /api/memories/recent returns them.
const rows = [
  mem('m6', '2026-12-18T12:00:00+00:00', ['msg', 'from:gaming', 'to:coordinator'], { written_by: 'gaming-pc-claude' }),
  mem('m5', '2026-12-18T11:00:00+00:00', ['msg', 'from:deepseek-pc', 'to:aubrey', 'thread:files', 'kind:blocked'], { written_by: 'deepseek-pc' }),
  mem('m4', '2026-12-18T10:00:00+00:00', ['msg', 'from:coordinator', 'to:all', 'thread:rollout', 'done'], { written_by: 'coordinator-emu' }),
  mem('m3', '2026-12-18T09:00:00+00:00', ['msg', 'from:coordinator', 'to:deepseek-pc', 'thread:files', 'kind:question', 'file:emu/t/hello.txt'], { written_by: 'coordinator-emu', subject: 'Fetch test' }),
  mem('m2', '2026-12-18T08:00:00+00:00', ['msg', 'from:gaming', 'to:coordinator', 'thread:rollout'], { written_by: null }),
  mem('m1', '2026-12-18T07:00:00+00:00', ['msg', 'from:coordinator', 'to:gaming', 'to:deepseek-pc', 'thread:rollout'], {}),
];

// parseMessage
{
  const m = parseMessage(rows[3]);
  assert.equal(m.from, 'coordinator');
  assert.deepEqual(m.to, ['deepseek-pc']);
  assert.equal(m.thread, 'files');
  assert.equal(m.kind, 'question');
  assert.deepEqual(m.files, ['emu/t/hello.txt']);
  assert.equal(m.done, false);
  assert.deepEqual(parseMessage(rows[5]).to, ['gaming', 'deepseek-pc']);
  assert.equal(parseMessage({ id: 'x' }).thread, NO_THREAD);       // no tags at all
  assert.equal(parseMessage(mem('y', null, ['to:', 'thread:'])).thread, NO_THREAD);  // empty values ignored
}

// buildThreads: grouping, order, done, waits
const threads = buildThreads(rows);
{
  assert.deepEqual(threads.map((t) => t.slug), [NO_THREAD, 'files', 'rollout']);   // most recently active first
  const files = threads[1];
  assert.deepEqual(files.messages.map((m) => m.id), ['m3', 'm5']);                  // oldest first inside a thread
  assert.equal(files.subject, 'Fetch test');
  assert.equal(files.done, false);
  assert.deepEqual(files.waits, ['aubrey']);                                        // the latest message's to:
  assert.equal(files.kind, 'blocked');
  assert.equal(files.hasFile, true);
  assert.deepEqual(files.people.sort(), ['aubrey', 'coordinator', 'deepseek-pc']);
  const rollout = threads[2];
  assert.equal(rollout.done, true);
  assert.deepEqual(rollout.waits, []);
  assert.equal(rollout.afterDone, 0);
  assert.equal(rollout.subject, 'body m1');                                         // no subject: first line of the first message
}

// A message after the closing one does not reopen the thread, but is counted.
{
  const t = buildThreads([
    mem('b', '2026-01-02T00:00:00Z', ['msg', 'thread:x', 'to:a']),
    mem('a', '2026-01-01T00:00:00Z', ['msg', 'thread:x', 'to:b', 'done']),
  ])[0];
  assert.equal(t.done, true);
  assert.equal(t.afterDone, 1);
}

// filters and summaries
{
  assert.deepEqual(filterThreads(threads, { state: 'open' }).map((t) => t.slug), [NO_THREAD, 'files']);
  assert.deepEqual(filterThreads(threads, { state: 'done' }).map((t) => t.slug), ['rollout']);
  assert.equal(filterThreads(threads, { state: 'all' }).length, 3);
  assert.deepEqual(filterThreads(threads, { state: 'open', wait: 'aubrey' }).map((t) => t.slug), ['files']);
  assert.deepEqual(waitNames(threads), ['aubrey', 'coordinator']);
  const sum = waitingSummary('emu', threads);
  assert.deepEqual(sum.map((r) => [r.agent, r.board, r.count]), [['aubrey', 'emu', 1], ['coordinator', 'emu', 1]]);
  assert.equal(sum[0].oldest, '2026-12-18T11:00:00+00:00');
}

// verify: only an exact match is "verified"; a different key is a warning, not an accusation
{
  assert.equal(verify(parseMessage(rows[1])).tone, 'ok');
  const differs = verify(parseMessage(rows[3]));
  assert.equal(differs.tone, 'warn');
  assert.match(differs.label, /coordinator-emu/);
  assert.match(differs.note, /from:coordinator/);
  assert.equal(verify(parseMessage(rows[4])).label, 'writer unknown');
  assert.equal(verify(parseMessage(mem('z', null, ['msg'], { written_by: 'k' }))).tone, '');
}

// messageTags
{
  assert.deepEqual(messageTags({ from: 'aubrey', to: 'all', thread: 'x-1', kind: 'ack', done: true }),
    ['msg', 'to:all', 'from:aubrey', 'thread:x-1', 'kind:ack', 'done']);
  assert.deepEqual(messageTags({ from: 'aubrey', to: 'b', thread: NO_THREAD, kind: '', done: false }), ['msg', 'to:b', 'from:aubrey']);
  assert.throws(() => messageTags({ from: 'two words', to: 'b' }), /From/);
  assert.throws(() => messageTags({ from: 'a', to: '' }), /To/);
  assert.throws(() => messageTags({ from: 'a', to: 'b', thread: 'bad,slug' }), /Thread/);
}

// boardName
{
  assert.equal(boardName({ name: 'aubrey@example.com' }, ''), 'aubrey');
  assert.equal(boardName({ name: 'coordinator-emu' }, ''), 'coordinator-emu');
  assert.equal(boardName({ name: 'aubrey@example.com' }, 'boss'), 'boss');
  assert.equal(boardName(null, ''), '');
}

// threadFromIndex: a server index row reads like a built thread (no messages)
{
  const t = threadFromIndex({ slug: 'files', count: 2, first_at: 'a', last_at: 'b', done: false, after_done: 0,
    waits: ['aubrey'], people: ['coordinator', 'deepseek-pc'], has_file: true, kind: 'blocked', subject: 'Fetch test' });
  const built = threads.find((x) => x.slug === 'files');
  for (const k of ['slug', 'done', 'afterDone', 'waits', 'hasFile', 'kind', 'subject']) {
    assert.deepEqual(t[k], built[k], k);
  }
  assert.equal(t.count, built.messages.length);
  assert.deepEqual(threadFromIndex({ slug: '-' }).waits, []);
}

console.log('boards-model: ok');
