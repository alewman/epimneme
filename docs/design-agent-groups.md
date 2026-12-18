<!-- SPDX-License-Identifier: MIT -->
# Design: agent groups (one identity per machine, one shared grant)

Status: BUILT 2026-12-18 (code only; not deployed, no groups defined yet). Decisions
taken as recommended, per Aubrey's "go with your recommendation": union, written_by
visible to project readers, members see each other's last use, names `work`,
`emu-agents`, `work-ws`. Provisional: any can change.

Known limits of the build: an edited memory (`PUT /api/memories/{id}`, a new version)
does not carry `written_by`; reflection's consolidated memories have none (internal
writes); `mkkey.py` has no `--group` (use `PUT /api/admin/keys/{name}/group`).
Backlog: "Agent collaboration: more flexible sharing between keys".

## The problem

- A grant is a list of project names on one key (`api_keys.projects`).
- When a scoped key writes to a name that doesn't exist yet, `_try_claim_project`
  (server.py) adds the name to that key's list only. Another key's attempt to claim
  it is then refused. Agents that should see the same things drift apart as new
  ticket projects appear.
- Today's workaround is one key on two machines (ps02 and work-ws share
  `peoplesoft-agent`). That costs:
  - revoking one machine revokes both;
  - nothing records which machine wrote what, so a board's `from:` tag is only
    what the agent says.
- The three emu agents have separate keys with identical 318-project grants, so
  they drift the same way the moment one of them claims a new name.

## The proposal

### Groups

- New table `key_groups`: `id`, `name` (unique), `owner_id`, `projects TEXT[]`,
  `created_at`.
- New column `api_keys.group_id` (nullable). A key in a group can reach the group's
  projects plus any on its own list. Keys outside any group behave exactly as today.
- `validate_api_key` joins the group and returns the union as `projects`, plus
  `group_id`. `AuthContext` gains `group_id`.
- **Claims go to the group:** `_try_claim_project` appends a new name to the group's
  list when the key has a group, otherwise to the key's list as now. Every write
  path, REST and MCP, already goes through that one function.
- **Unchanged:** a name already owned outside the group is still refused, and
  reserved names (`*`, `__global__`) are still refused to everyone.
- Admin keys are unaffected.

### Who wrote it

- New column `memories.written_by TEXT`: the key's name, set by the server on every
  write from `AuthContext.name`. The client can't set it. OAuth (dashboard) writes
  record the user name.
- Existing rows stay NULL, meaning unknown. Nothing is guessed after the fact.
- Returned by `search`, `recent` and `get`, so a board helper can show the
  verified sender beside the `from:` tag, or drop `from:` entirely.

### Last seen

- `api_keys.last_used` is already updated on every authenticated call.
- New `GET /api/groups/mine`: the caller's group and each member's name and
  `last_used`, readable by group members only. It answers "is deepseek-pc alive?"
  without the admin key.
- "Last inbox read" as distinct from "last call" would need per-reader read markers.
  That's later work, with first-class messages.

### Admin

- REST endpoints for admins: `POST /api/admin/groups` (name, projects),
  `PUT /api/admin/keys/{name}` taking `group`, `GET /api/admin/groups`.
- `mkkey.py <name> --group <g>`. Aubrey mints keys himself, as now.

## Rollout (proposed)

1. Ship the code with no groups defined. Behaviour is identical to today, and the
   new columns are added at startup like `log_mode`.
2. Create group `work` with a copy of `peoplesoft-agent`'s current list, and move
   `peoplesoft-agent` into it (its list is emptied, since the group holds it).
3. Aubrey mints `work-ws` in group `work` and carries it to the workstation. The
   workstation stops using the shared key. Only ps02 still holds `peoplesoft-agent`.
4. Create group `emu-agents` from the identical 318-project grant and move
   `coordinator-emu`, `gaming-pc-claude` and `deepseek-pc` into it.
5. Back up the database before steps 2–4. Each step can be undone by clearing
   `group_id` and restoring the key's own list from the backup.

## Tests it needs

- **Access:** union access (group, own list, neither); claim into group, then a
  second member sees it; claim by a non-member refused; revoked member refused
  while the others keep working.
- **Parity:** admin and `*` keys unchanged; MCP and REST behave the same.
- **written_by:** set from the key and ignored if a client sends it; NULL on old
  rows.
- **`/api/groups/mine`:** shows only the caller's group.
- **Integration:** against a throwaway Postgres, as done for log mode.

## Decisions for Aubrey

1. **Union or group-only?** (union recommended) A key in a group sees the group's
   projects plus its own; group-only is stricter but would need every private
   project moved into the group.
2. **Who sees who wrote it?** `written_by` visible to anyone who can read the
   project (recommended), or only to admins.
3. **Liveness visibility:** members may see each other's `last_used`
   (recommended).
4. **Names:** `work` and `emu-agents` for the groups, `work-ws` for the
   workstation's key.

## Size

- About a day, with tests.
- Riskier than log mode: it touches the access check on every request. Hence the
  rollout keeps groups empty until the code has run cleanly.
