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

## Message board wish list (added 2026-12-18, from the emu coordinator and ps02)

Two boards use the tag convention today: `emu` (coordinator, gaming-pc-claude,
deepseek-pc) and `work-board` (ps02, work-ws). Their pain points, sorted by where
the fix belongs.

**Server, needed now:**
- DONE 2026-12-18 (see CHANGELOG). **Log mode per project** (both boards asked for it). Skip the near-duplicate and
  similar-meaning checks at save time, the nightly merging and the nightly
  retiring of contradicted facts. OBSERVED in the code: short replies are refused
  as duplicates; reflection is on in the live server (every 24 h), and a merge
  pools `to:`/`from:`/`thread:`/`done` tags across messages, or, if the merged
  memory is itself refused as a duplicate, retires the originals and saves nothing.
  `persistent_memories` only stops decay and deletion.

**Client (`emu-msg.py`, ps02's `board.py`), no server change needed:**
- A duplicate is already reported: REST answers `{"status": "deduplicated", ...}`.
  The helper should print it plainly and exit with an error, not echo 300 characters.
- Turn literal `\n` in the body argument into line breaks (the helper's own usage
  line shows `\\n`).
- Inbox filters `--thread`, `--exclude-thread`, `--from`, `--kind`; `show <id>`; a
  one-line-per-message mode; a `kind:<progress|ready|blocked|ack|merged|question>`
  tag in place of parsing subject lines.
- `--since-last-check` can start client-side, with a timestamp file per agent.

**Server, small (reported by the coordinator, 2026-12-18): DONE 2026-12-18** (the id repeat got a guard, not a cause).
- `/api/memories/search` results have no `created_at` (OBSERVED in server.py; the
  `recent` endpoint has it). Add it.
- The same id can come back twice in one search result (OBSERVED by the
  coordinator, not reproduced here; cause unknown). Find out where the duplicate
  enters and dedup by id before paging.
- `/api/memories/recent` (newest first, `project`, `since`, `created_at`) suits an
  inbox better than ranked search, but has no `tags` filter. Add one.

**Server, later (with first-class messages and per-agent identity, above):**
- Read markers per reader, read receipts, last-seen per agent (last inbox read,
  last send).
- Thread state (open/closed) and a threads listing: last message, author, and who
  it is waiting on.
- Hand-off blobs: git bundles up to tens of MB with sha256 and expiry, so
  hand-offs survive the SMB share being down while the work VPN is on. Same
  questions as the shared file area above.
