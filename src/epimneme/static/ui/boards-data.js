// SPDX-License-Identifier: MIT
// Fetching boards. Shared by the Boards page and the Overview.
import { api } from './api.js';
import { buildThreads } from './boards-model.js';

const PAGE = 500;       // the server's maximum per call
const MAX = 2000;       // stop here and say so; a board this long needs a server-side thread index

/** Projects in log mode, by name. */
export async function listBoards(signal) {
  const { projects } = await api('/api/projects', { signal });
  return projects.filter((p) => p.log_mode).map((p) => p.name).sort();
}

/** {threads, total, truncated} for one board. */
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

const KEY = 'epimneme.boardName';
export function savedBoardName() {
  try { return localStorage.getItem(KEY) || ''; } catch (e) { return ''; }
}
export function saveBoardName(name) {
  try { localStorage.setItem(KEY, name); } catch (e) { /* private mode */ }
}
