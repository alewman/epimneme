// SPDX-License-Identifier: MIT
// Fetching boards. Shared by the Boards page and the Overview.
import { api } from './api.js';
import { buildThreads, threadFromIndex } from './boards-model.js';

const PAGE = 500;       // the server's maximum per call
const MAX = 2000;       // loadBoard stops here and says so; the Boards page uses the server's thread index instead

/** Projects in log mode, by name. */
export async function listBoards(signal) {
  const { projects } = await api('/api/projects', { signal });
  return projects.filter((p) => p.log_mode).map((p) => p.name).sort();
}

/** {threads, total, truncated} for one board, grouped in the browser (Overview and Waiting). */
export async function loadBoard(project, signal) {
  const rows = [];
  let truncated = false;
  for (let offset = 0; ; offset += PAGE) {
    const r = await api('/api/memories/recent', { params: { project, tags: 'msg', limit: PAGE, offset }, signal });
    rows.push(...(r.memories || []));
    if ((r.count ?? (r.memories || []).length) < PAGE) break;
    if (offset + PAGE >= MAX) { truncated = true; break; }
  }
  return { threads: buildThreads(rows), total: rows.length, truncated };
}

export const THREADS_PAGE = 100;

/**
 * One page of a board's thread index, grouped by the server:
 * {threads, total, messages, open, waiting: [{name, count, oldest}], offset, limit, log_mode}.
 * state 'open' | 'done' | 'all'; wait: a name or ''.
 */
export async function loadThreadIndex(project, { state = 'open', wait = '', offset = 0, limit = THREADS_PAGE } = {}, signal) {
  const r = await api(`/api/boards/${encodeURIComponent(project)}/threads`,
    { params: { state, wait, offset, limit }, signal });
  return { ...r, threads: (r.threads || []).map(threadFromIndex) };
}

/** One thread with its messages (buildThreads' shape), or null if it has none. */
export async function loadThread(project, slug, signal) {
  const rows = [];
  for (let offset = 0; ; offset += PAGE) {
    const r = await api(`/api/boards/${encodeURIComponent(project)}/messages`,
      { params: { thread: slug, limit: PAGE, offset }, signal });
    rows.push(...(r.memories || []));
    if ((r.count ?? 0) < PAGE) break;
  }
  return buildThreads(rows)[0] || null;
}

const KEY = 'epimneme.boardName';
export function savedBoardName() {
  try { return localStorage.getItem(KEY) || ''; } catch (e) { return ''; }
}
export function saveBoardName(name) {
  try { localStorage.setItem(KEY, name); } catch (e) { /* private mode */ }
}
