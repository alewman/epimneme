// SPDX-License-Identifier: MIT
// Boards are a reading of ordinary memories, not a server feature. This file
// is that reading, kept free of the DOM so it can be tested with plain Node
// (tests/test_ui.py runs tests/ui/boards-model.test.mjs).
//
// The convention (agents' own, see docs/dashboard-v2.md): a message is a
// memory in a log-mode project tagged
//   msg            marks it as a message
//   to:<name>      who should act next (to:all for everyone); may repeat
//   from:<name>    who the writer says they are: a CLAIM
//   thread:<slug>  the conversation it belongs to
//   kind:<word>    question | ack | ready | blocked | progress | merged
//   file:<path>    a hand-off file it refers to; may repeat
//   done           this message closes its thread
// written_by is not a tag: the server stamps it from the key that wrote the
// row, so it is what the claim in from: is checked against.

export const NO_THREAD = '-';   // slug used for messages with no thread: tag
export const KINDS = ['question', 'ack', 'ready', 'blocked', 'progress', 'merged'];

const KIND_TONE = { ready: 'ok', merged: 'ok', blocked: 'bad', question: 'warn' };
export const kindTone = (kind) => KIND_TONE[kind] || '';

function tagValues(tags, prefix) {
  return tags.filter((t) => t.startsWith(prefix) && t.length > prefix.length).map((t) => t.slice(prefix.length));
}

/** One memory row from /api/memories/recent, read as a message. */
export function parseMessage(m) {
  const tags = Array.isArray(m.tags) ? m.tags.map(String) : [];
  return {
    id: m.id,
    content: m.content || '',
    subject: m.subject || '',
    created_at: m.created_at || null,
    written_by: m.written_by || null,
    tags,
    to: tagValues(tags, 'to:'),
    from: tagValues(tags, 'from:')[0] || null,
    thread: tagValues(tags, 'thread:')[0] || NO_THREAD,
    kind: tagValues(tags, 'kind:')[0] || null,
    files: tagValues(tags, 'file:'),
    done: tags.includes('done'),
  };
}

/**
 * Is the claimed from: backed by the key that wrote the row?
 * Only an exact match is called verified. A different key is not called
 * forged either: one key may legitimately serve several names (a key
 * "coordinator-emu" writing from:coordinator, or one key shared by two
 * machines). The page shows both and lets the reader judge.
 */
export function verify(msg) {
  if (!msg.written_by) {
    return { tone: '', label: 'writer unknown', note: 'written before the server recorded written_by' };
  }
  if (!msg.from) {
    return { tone: '', label: `key ${msg.written_by}`, note: 'no from: tag, so nothing is claimed' };
  }
  if (msg.written_by === msg.from) {
    return { tone: 'ok', label: `verified: key ${msg.written_by}`, note: 'matches the claimed from:' };
  }
  return { tone: 'warn', label: `key ${msg.written_by}`, note: `differs from the claimed from:${msg.from}` };
}

function firstLine(text) {
  const line = (text || '').split('\n').find((l) => l.trim()) || '';
  return line.trim();
}

/**
 * Group messages into threads, most recently active first.
 * A thread is done when any of its messages carries done: that is how the
 * agents' own inbox helper reads it. Messages written after the closing one
 * are counted in afterDone so a reader can see the thread was written to again.
 * While open, a thread waits on whoever its latest message is addressed to.
 */
export function buildThreads(memories) {
  const by = new Map();
  for (const m of memories) {
    const msg = parseMessage(m);
    if (!by.has(msg.thread)) by.set(msg.thread, []);
    by.get(msg.thread).push(msg);
  }
  const threads = [];
  for (const [slug, messages] of by) {
    messages.sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
    const last = messages[messages.length - 1];
    const doneAt = messages.findIndex((x) => x.done);
    const done = doneAt >= 0;
    const people = new Set();
    for (const x of messages) {
      if (x.from) people.add(x.from);
      x.to.forEach((t) => people.add(t));
    }
    threads.push({
      slug,
      subject: messages[0].subject || firstLine(messages[0].content),
      messages,
      last,
      lastAt: last.created_at,
      done,
      afterDone: done ? messages.length - 1 - doneAt : 0,
      waits: done ? [] : last.to,
      people: [...people],
      hasFile: messages.some((x) => x.files.length > 0),
      kind: last.kind,
    });
  }
  threads.sort((a, b) => String(b.lastAt).localeCompare(String(a.lastAt)));
  return threads;
}

/**
 * One row of the server's thread index (GET /api/boards/{project}/threads),
 * in the shape buildThreads gives, without the messages. The server reads
 * the tags by the same rules (stores/ops.py board_threads); the one
 * difference is subject: the latest non-empty subject, else the first line
 * of the first message.
 */
export function threadFromIndex(row) {
  return {
    slug: row.slug,
    subject: row.subject || '',
    count: row.count || 0,
    firstAt: row.first_at || null,
    lastAt: row.last_at || null,
    done: !!row.done,
    afterDone: row.after_done || 0,
    waits: row.waits || [],
    people: row.people || [],
    hasFile: !!row.has_file,
    kind: row.kind || null,
    lastFrom: row.last_from || null,
  };
}

/** state: 'open' | 'done' | 'all'; wait: a name, or '' for anyone. */
export function filterThreads(threads, { state = 'open', wait = '' } = {}) {
  return threads.filter((t) => (state === 'all' || (state === 'done') === t.done)
    && (!wait || t.waits.includes(wait)));
}

/** Names that open threads wait on, sorted. */
export function waitNames(threads) {
  const names = new Set();
  threads.forEach((t) => t.waits.forEach((n) => names.add(n)));
  return [...names].sort();
}

/** [{agent, board, count, oldest}] : who each board's open threads wait on, longest wait first. */
export function waitingSummary(board, threads) {
  const by = new Map();
  for (const t of threads) {
    for (const name of t.waits) {
      const row = by.get(name) || { agent: name, board, count: 0, oldest: null };
      row.count += 1;
      if (t.lastAt && (!row.oldest || t.lastAt < row.oldest)) row.oldest = t.lastAt;
      by.set(name, row);
    }
  }
  return [...by.values()].sort((a, b) => String(a.oldest).localeCompare(String(b.oldest)));
}

/** A tag value must be one token: the server stores tags as given. */
export const validName = (s) => /^[A-Za-z0-9][A-Za-z0-9._@-]*$/.test(s || '');

/** The tags for a new message. Throws with a message fit to show the user. */
export function messageTags({ from, to, thread, kind, done }) {
  if (!validName(from)) throw new Error('From must be one word: letters, digits, dot, dash, underscore.');
  if (!validName(to)) throw new Error('To must be one word: an agent name, or all.');
  const tags = ['msg', `to:${to}`, `from:${from}`];
  if (thread && thread !== NO_THREAD) {
    if (!validName(thread)) throw new Error('Thread must be one word, like saturn-carry.');
    tags.push(`thread:${thread}`);
  }
  if (kind) tags.push(`kind:${kind}`);
  if (done) tags.push('done');
  return tags;
}

/** The name to mark as "you": the saved board name, else the sign-in name without its domain. */
export function boardName(me, saved) {
  if (saved) return saved;
  const n = (me && me.name) || '';
  return n.includes('@') ? n.split('@')[0] : n;
}
