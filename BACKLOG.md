<!-- SPDX-License-Identifier: MIT -->
# Backlog

Work items for later. Each says why it is wanted and what is known so far.

## Agent collaboration: more flexible sharing between keys (added 2026-12-18)

**Why:** Aubrey wants several machines (agents) to save memories and pass messages
to one another over the same set of projects. Today, giving two agents one key is
the only way to keep their access identical. The work agents on ps02 and the
office workstation share the `peoplesoft-agent` key for that reason.

**The problem with separate keys today (OBSERVED in the code, 2026-12-18):**
- A grant is a list on one key (`api_keys.projects`). It is not shared with other keys.
- When a scoped key writes to a project name that doesn't exist yet,
  `_try_claim_project` (server.py) claims it into that key's grant alone. Another
  key's attempt to claim the same name is then refused: "already claimed by
  another key". Two keys that start with the same grant drift apart as new
  ticket projects appear.
- Only an admin can add a project to a second key's grant
  (`add_project_to_api_key`).
- Message boards (the `emu` convention: tags `msg`, `to:`, `from:`, `thread:`,
  `done`) are just a tagging pattern. The server has no idea who the sender is,
  so with a shared key the `from:` tag is self-declared.

**Directions to weigh (not decided):**
- Grant groups or teams: keys join a group, the group holds the project list, and
  a claim made by any member goes to the group.
- A per-agent identity under a shared grant: each machine has its own key, so it
  can be revoked on its own and messages have a verified sender, while access is
  still shared.
- First-class messages: a recorded sender taken from the key, recipients, threads,
  a read/done state and an inbox endpoint, in place of the tag convention and
  helper scripts (`emu-msg.py`).
- Stop-gap if needed sooner: a job that merges the grants of listed keys.

**Done when:** two machines with separate, separately revocable keys see the same
projects, including newly claimed ones, without an admin step, and a message's
sender comes from the key rather than a tag.

## Shared file area for agents (added 2026-12-18, Aubrey's idea via ps02)

**Why:** agents on different machines need to hand each other files: reports, SQL,
small exports. A memory can carry a short text today, but nothing larger.

**Proposed shape (from ps02, not reviewed in depth):** files scoped to a project with
the same grants as memories (`PUT/GET/DELETE /api/files/{project}/{path}`, plus MCP
tools); a size cap, a content-type allowlist and a default time to live; record who
wrote each file; a board message points at a file with a `file:<project>/<path>` tag.

**To settle before building:** where the bytes live (Postgres or a volume); the
server is reachable from the internet through traefik, so a size cap and quotas
are a must; never secrets or personal data; whether employer data may sit on this
server at all is Aubrey's call. A per-agent identity (item above) should come
first, so the writer is known rather than self-declared.
