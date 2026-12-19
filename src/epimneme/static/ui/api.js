// SPDX-License-Identifier: MIT
// The one place the UI talks to the server.
//
// Auth is the server's, unchanged from the old dashboard: same-origin requests
// with the browser's own credentials. Behind the OAuth proxy that means the
// proxy adds X-Forwarded-User; the page never sees or stores a key.

export class ApiError extends Error {
  constructor(status, detail, path) {
    super(detail);
    this.name = 'ApiError';
    this.status = status;   // 0: the request never got an answer
    this.path = path;
  }
  get denied() { return this.status === 403; }
}

export const isAbort = (e) => e && e.name === 'AbortError';

let authLost = () => {};
/** The shell registers what to do when the sign-in is gone (it shows a banner). */
export function onAuthLost(fn) { authLost = fn; }

function detailOf(body, fallback) {
  if (body && typeof body === 'object') {
    const d = body.detail ?? body.error ?? body.message;
    if (typeof d === 'string') return d;
    // FastAPI validation errors: [{loc: [...], msg: "..."}]
    if (Array.isArray(d)) return d.map((x) => (x && x.msg ? `${(x.loc || []).slice(1).join('.')}: ${x.msg}` : String(x))).join('; ');
  }
  return fallback;
}

/**
 * api('/api/projects')
 * api('/api/memories/recent', {params: {project: 'emu', tags: 'msg'}, signal})
 * api('/api/memories', {method: 'POST', body: {...}})
 * Resolves to the parsed JSON; rejects with ApiError (or AbortError).
 * Empty, null and undefined params are left out.
 */
export async function api(path, { method = 'GET', params, body, signal } = {}) {
  const url = new URL(path, location.origin);
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null && v !== '') url.searchParams.set(k, String(v));
  }
  let resp;
  try {
    resp = await fetch(url, {
      method,
      signal,
      credentials: 'same-origin',
      // An expired OAuth session answers with a redirect to the sign-in host.
      // Following it would fail as an opaque CORS error; stopping here lets us
      // say what happened.
      redirect: 'manual',
      headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    if (isAbort(e)) throw e;
    throw new ApiError(0, 'Cannot reach the server. Check the connection and try again.', path);
  }
  if (resp.type === 'opaqueredirect') {
    authLost();
    throw new ApiError(401, 'Your sign-in has expired. Reload the page to sign in again.', path);
  }
  let data = null;
  const text = await resp.text();
  if (text) {
    try { data = JSON.parse(text); } catch (e) { data = null; }
  }
  if (!resp.ok) {
    if (resp.status === 401) authLost();
    throw new ApiError(resp.status, detailOf(data, `${resp.status} ${resp.statusText || 'error'}`), path);
  }
  return data;
}
