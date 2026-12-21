<!-- SPDX-License-Identifier: MIT -->
# The admin UI, version 2 (`/ui/`)

Status 2026-12-18: foundation and three pages (Overview, Boards, Memories) on branch
`dashboard-v2`, merged and deployed the same day. `/` now redirects to `/ui/`; the old
dashboard moved to `/classic`. Every page was ported the same day and the old dashboard was
retired (Aubrey, 2026-12-18): `/classic` now redirects to `/ui/`; its code is in git history
(`templates/dashboard.html` before the retirement commit).

## What it is

- **No build step.** The browser loads ES modules straight from `src/epimneme/static/ui/`.
  No npm, no bundler, nothing fetched from another host. The image stays Python-only.
- **Lit**, vendored (`vendor/lit-core.min.js`, pinned, hash in `vendor/README.md`). Lit escapes
  whatever is interpolated into ``html`...` ``, which closes the class of bug the old dashboard
  had (markup built from strings). `tests/test_ui.py` bans the ways around it (`innerHTML`,
  `unsafeHTML`, ...).
- **Auth is the server's, unchanged.** The page makes same-origin requests; behind the OAuth
  proxy the proxy adds `X-Forwarded-User`. The page never sees or stores a key. The shell
  (`/ui/...`) holds no data, so it is served without auth like `/`.
- **Strict policy.** `script-src 'self'; style-src 'self'`: no nonce, no `unsafe-inline`.
  So: no inline `<script>`, no `style="..."` attributes (use a class), no `on...=` attributes.

## Files

```
src/epimneme/ui.py              routes: /ui, /ui/{page} -> the shell; /ui/static/* -> files; headers
src/epimneme/static/ui/
  index.html                    the shell: one <ep-app>, the stylesheet, two scripts
  theme.js                      applies a remembered theme before first paint
  styles.css                    design tokens (light + dark) and every class
  app.js                        <ep-app>: sidebar (NAV), top bar, theme button, keyboard, page loader
  router.js                     current() href() go() setQuery(): paths and query strings
  api.js                        api(path, {method, params, body, signal}) -> JSON or ApiError
  page.js                       EpPage (base class) and Resource (loading / error / ok holder)
  ui.js                         shared pieces: chip, dataTable, drawer, loading/errorState/empty,
                                resourceView, when/ago/count, toast, confirmDialog
  boards-model.js               tags -> messages -> threads; no DOM, tested with Node
  boards-data.js                fetches boards; shared by Boards and Overview
  pages/overview.js boards.js memories.js
  vendor/  fonts/               Lit and IBM Plex, with licences and a README of sources + sha256
tests/test_ui.py                serving, headers, whoami, file rules, vendored hashes
tests/ui/boards-model.test.mjs  the boards reading (run by test_ui.py when Node is present)
```

## Design rules

- Colours only through the tokens at the top of `styles.css` (`--ink`, `--surf`, `--accent`...).
  One accent (ultramarine). Amber (`chip(..., 'warn')`) means "waiting on you" or a caution; green
  is done/verified; red is a failure or a destructive action. Every text pair is at least 4.5:1 in
  both themes: check a new pair before using it.
- Sans for prose, mono (`.mono`) for things a person might copy: names, ids, tags, paths.
- Real elements: a link (`<a href>`) for anything with an address, a `<button>` for an action,
  a `<label for>` on every input, a `<th scope>` on table headers. If a view can be linked to,
  make it a link built with `href()` so it works with middle-click and the back button.
- State worth sharing lives in the query string (`setQuery`), not in component fields.
- An empty result says why it is empty and what to do; an error shows the server's own `detail`
  and a retry. Use `resourceView` and you get both.
- Never claim more than the data says. Example: only an exact `written_by == from:` is called
  "verified"; a different key is shown, not called forged.

## How to add a page

Port in this order, simplest first: Projects, Sessions, Keys (+ groups), Entities, Backups,
Reflection, Diagnostics, Activity, Graph, Hand-offs, Owners.

1. **Create `pages/<id>.js`.** Copy the shape of `pages/memories.js` (a list with filters and
   a drawer) or `pages/overview.js` (independent cards):

   ```js
   // SPDX-License-Identifier: MIT
   import { html } from '../vendor/lit-core.min.js';
   import { api } from '../api.js';
   import { EpPage, Resource } from '../page.js';
   import { dataTable, resourceView, when } from '../ui.js';

   class EpSessions extends EpPage {
     constructor() { super(); this.rows = new Resource(this); }
     connectedCallback() {
       super.connectedCallback();
       this.rows.load(() => api('/api/admin/sessions/open', { signal: this.signal }));
     }
     render() {
       return html`<div class="page"><h1>Sessions</h1>
         <section class="card" aria-label="Open sessions">
           ${resourceView(this.rows, (d) => dataTable({ label: 'Open sessions', rows: d.sessions,
             empty: 'No session is open.',
             columns: [{ label: 'Task', cell: (s) => s.task }, { label: 'Started', cell: (s) => when(s.started_at) }] }))}
         </section></div>`;
     }
   }
   customElements.define('ep-sessions', EpSessions);
   ```

2. **Register it** in `NAV` in `app.js`: replace the entry's `old: true` (or `soon: true`) with
   `id`, `tag`, `load: () => import('./pages/<id>.js')` and, if a letter is free, `keys: 'g x'`.
   Add the id to `PAGES` in `tests/test_ui.py`.
3. **React to the address.** `this.query` is replaced on every change; override
   `willUpdate(changed)` and reload when the values you care about differ (see
   `memories.js`, which refetches on `q/project/kind/offset` but not on `id`).
4. **Polling:** `this.every(ms, fn)`; it stops when the page is left. Pass `{quiet: true}` to
   `Resource.load` so a refresh does not flash a spinner.
5. **Actions:** `await api(..., {method: 'POST'})`, then `toast('Done')`; on failure
   `toast(e.message, 'bad')`. Anything destructive goes through `confirmDialog` with the thing's
   name in the title.
6. **Old code is reference, not source.** Read the tab in `templates/dashboard.html` (git history, 35124a8) for which
   endpoints it calls and what it shows; write the template fresh with `html`. Do not carry
   over `innerHTML`, `esc()` or `data-*` click delegation.
7. **Check it:** `pytest tests/test_ui.py`, then load the page in both themes, at 390 px wide,
   with the keyboard only, and with an empty database. When the old tab has nothing the new
   page lacks, say so in the PR; the old tab is deleted only when Aubrey agrees.

Graph needs d3: vendor it the same way as Lit (file, licence, row in `vendor/README.md`) and
load it with `import()` inside the Graph page only.

## Boards: the convention the page reads

A board is a project in log mode. A message is a memory in it tagged `msg`, with `to:<name>`
(or `to:all`), `from:<name>`, `thread:<slug>`, and optionally `kind:<question|ack|ready|blocked|
progress|merged>`, `file:<hand-off path>` and `done`. This is the agents' own convention; the
server knows nothing of it. `boards-model.js` holds the reading:

- A thread is **done** when any of its messages carries `done` (the same rule as the agents'
  inbox helper). Messages written afterwards are counted and shown, not treated as a reopen.
- An open thread **waits on** whoever its latest message is addressed to.
- `from:` is a claim. `written_by` is set by the server from the key. The page shows both.
- A reply is `POST /api/memories` with those tags, kind `observation`. "From" defaults to the
  sign-in name without its domain and is remembered in the browser (`epimneme.boardName`).

## Server changes made for the UI

- `GET /api/whoami` (new): the caller's `name`, `role`, `source`, `group`, `all_projects`.
  Needed because nothing else told the page what `written_by` a reply will get or which name
  is "you". About the caller only, so there is no project to scope.
- `GET /api/memories/recent` rows now carry `pinned` (additive).
- `GET /api/admin/group-grants` (admin): each of the owner's key groups with its project list.
- `GET /api/admin/handoff/buckets`, `GET /api/admin/handoff/files?bucket=&project=`,
  `POST /api/admin/handoff/url` (admin, GET links only): hand-offs by named bucket, for the
  browser, which has no bucket of its own. A bucket must be mapped to one of the owner's live keys
  or groups. The agent routes `/api/handoff/*` are unchanged.

## What is left

Closed 2026-12-20 (track A, memories and knowledge): `GET /api/memories/{id}` (the drawer shows
project, writer and pin for any memory opened by id, and can change it; an obsolete version
links to the current one); `all_projects=true` on search; `pinned` on `recent`; a pin kept on
a new version; `q` on `/api/entities`; `GET /api/admin/sessions` (pages of 50, `offset` or
`before`) and `GET /api/sessions/{id}`, so the Sessions page pages back and opens any session
from a link.

Known limits of the three pages (each is a server gap, deliberately not papered over):

- **Search across projects is a toggle** ("Search all projects", `all=1` in the address). The
  server default is unchanged: `/api/memories/search` with no project searches only the memories
  in no project, because agents depend on it; the page passes `all_projects=true` (closed
  2026-12-20). "Pinned only" filters on the server when browsing (`recent?pinned=true`); a
  search has no pinned filter on the server, so there it still filters the page shown.
- **Browsing all projects, a memory in no project shows "unknown" project:** `recent` rows carry
  only the id of the owner's no-project space, which `/api/projects` does not list. A search
  over all projects and the drawer (`GET /api/memories/{id}`) carry the name and show "none".
- **Boards read at most 2,000 messages per board** (four calls of 500) and group them in the
  browser. A longer board needs a server-side thread index.
- **Overview "Key last used"** matches a `to:` name to a key of exactly that name; `coordinator`
  and `coordinator-emu` do not match. A name-to-key mapping belongs with Agents & groups.
- **Activity** is one worker's in-memory buffer (said on the card); events carry no agent name.
- **Entities: connected entities from `explore` carry no project**, so their links assume the
  project of the entity they were reached from. (The name filter searches the whole set on the
  server since 2026-12-20: `/api/entities?q=`.)
- **Entities: a name in a project and in no project** (fixed 2026-12-19, 57b001e). `relate`
  takes a project and a project's entity wins over a global one of the same name; 214 global
  copies were merged into their project entity, 224 shared names remain global. Drawer route:
  `GET /api/entities/{name}/memories` (`get_auth`, `enforce_project_access`; a non-admin key
  sees only memories in the project it named, the rest are counted as `hidden`).
- **Reflection history lives in the server process**: a restart empties "last run" and
  history. The settings are shown, not editable (they come from the environment).
- **Graph draws every node in one colour.** The old tab coloured by kind and had a heat
  map (colour by recency, glow when recalled in the last 5 minutes). Kinds are counted
  above the drawing and listed in the table; "size by times recalled" replaces the heat
  map. Colour by kind needs a categorical palette added to the tokens and checked in
  both themes first.
- **Graph: the drawing is mouse and touch only;** keyboard and screen-reader users get
  the same nodes and edges as tables under it, and selecting a row there highlights the
  node. d3 is the old dashboard's 7.9.0 UMD file (`vendor/README.md`).
- **Projects: memory counts and groups are admin-only.** Counts come from `/api/stats/detailed`
  (`by_project`, memories not obsolete, matched by project name) and groups from the new
  `GET /api/admin/group-grants`; a non-admin sees the list and switches without them. There is
  no "last write" per project on the server, so the page shows when the project was created.
- **Agents & groups: no "runs on" column and no group grant editing.** Nothing on the server
  records which machine a key is on, and there is no route to change or delete a group's
  project list or delete a group.
- **Hand-offs: the browser has no bucket of its own** (the signed-in person is not in
  `EPIMNEME_HANDOFF_KEY_BUCKETS`), so the page uses new admin-only routes under
  `/api/admin/handoff/` that take a bucket by name, limited to buckets mapped to this owner's
  keys or groups. Download links only; no upload. At most 1,000 files per bucket are listed. The
  sha256 and announcing thread of a file are not shown (they live in board messages); "expires"
  is upload time plus the store's 14-day rule, not read from the store.
- **Owners: no endpoint lists owners.** The page says so and shows only the owner ids found on
  the caller's own keys.

- **Activity** (ops pages) has no per-event agent: no emitter fills `agent`, so the column is
  left out. Each refresh may reach a different worker's buffer (the image runs `--workers 4`); the page
  says so. The old tab kept up to 500 events across polls with `since`; the new one shows the latest
  200 per refresh.
- **Diagnostics** cannot show worker count, per-worker uptime, database version or size, or the
  embedding model's name: no endpoint reports them. The dedup counters are per worker since its
  start. The old tab's advice lines (with hard-coded thresholds 0.92 and 0.80) were not carried over.
- **Backups**: the retention limits applied after a new backup (`EPIMNEME_BACKUP_KEEP_LAST`/`_DAYS`)
  are not exposed, so the page says older backups may be removed and names any that were.
- **Waiting on you** treats `to:aubrey`, the sign-in name without its domain and the saved Boards
  From name as "you"; `to:all` is not counted. There is no count badge in the sidebar yet (app.js
  has no badge support). The iMessage relay is still to come.

Every page of the old dashboard has a v2 page, and the old dashboard is retired (2026-12-18).

Not done in this step: a Playwright suite in the repository (the pages were checked with
Playwright by hand, from a scratch environment; the plan has it as an optional `browser`
marker), and the deploy check that the proxy routes `/ui/` through the same OAuth chain as `/`.
