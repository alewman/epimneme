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

## Shared file area for agents, on Garage (added 2026-12-18; storage live the same day)

**Why:** agents on different machines need to hand each other files: reports, SQL,
small exports (ps02, work-ws) and git bundles up to tens of MB (the emu coordinator).
The emu hand-offs go over the SMB share, which fails whenever the work VPN is on;
on 2026-12-18 that held two finished drops for hours.

**Decisions (Aubrey, 2026-12-18):** files live on this server, not in Epimneme. Work
files are kept here for now ("the most reliable and stable option for my work"); that
may change later. MinIO was archived (upstream abandoned, no security fixes; old data
not carried forward) and replaced by Garage.

**Storage, live 2026-12-18:**
- Garage v2.6.0, single node: `/docker/compose/apps/garage.yml`, config and
  secrets in `/docker/appdata/garage/garage.toml` (mode 600). The S3 API is at
  `https://s3.supertux.com` through traefik only, region `us-east-1`, path-style.
  No host ports; the admin API and RPC listen on the container's loopback
  (`docker exec garage /garage ...`).
- Buckets `handoff-work` and `handoff-emu`: objects expire after 14 days,
  unfinished multipart uploads after 2. Anonymous access is refused.
- Key `epimneme-handoff`: read and write on both buckets, not owner (it cannot
  create buckets or change the expiry). Credentials in
  `~/.config/garage/epimneme-handoff.env`, never in a repository or a memory.
- Checked end to end: presigned PUT and GET with curl (15 MiB, sha256 matched),
  a 3-part multipart upload, anonymous GET refused (403).

**Epimneme side, live 2026-12-18 (commit f51f8c3):** `POST /api/handoff/url` and MCP
`handoff_url` (PUT needs `content_length`, which is signed; optional `sha256` echoed
as a tag), `GET /api/handoff/files` and MCP `handoff_files`. Keys map to buckets by
`EPIMNEME_HANDOFF_KEY_BUCKETS` (in the gitignored `.env`): peoplesoft-agent to
`handoff-work`, the three emu keys to `handoff-emu`. Checked live through the API:
upload, list, download with matching sha256, a work project refused to an emu key.
With agent groups this map becomes group to bucket.

**Rules:** never secrets or keys; firmware, BIOS and disc images never go in (the
family's usual rule).

**Still to check:** that `s3.supertux.com` is reachable from the gaming PC with the
work VPN on. Agent groups (above) would make "who wrote this file" a verified fact.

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
- Hand-off blobs: now the Garage item above.

## Review follow-ups (independent review of log mode, hand-offs and groups, 2026-12-18)

Fixed the same day: `/api/activity` showed every project's events to any key
(now limited to the key's grant; system events and stats are for admins); edits
record `written_by`; hand-off paths use `fullmatch`; hand-off URLs require the
project to exist; the group-create 409 no longer echoes database text. Checked
live and not exploitable: an unsigned `x-amz-copy-source` on a presigned PUT
(Garage answers 400).

Open, minor while the server has one owner (OBSERVED: 1 owner, 2026-12-18):
- Hand-off object keys carry no owner id; two owners with a same-named project
  in one bucket would share files. Put the owner id in the key before a second
  owner exists.
- Group endpoints match key and group names globally: `validate_api_key` does not
  check that a key's group has the key's owner. (Closed 2026-12-20 for
  `set_api_key_group`, `list_key_groups` and the new group edit, rename and delete
  routes, which act only inside the caller's owner. Group *names* are still unique
  across owners, so one owner's name blocks another's.)
- MCP read tools (`recall`, `project_status`, `entity_explore`,
  `project_set_log_mode`) claim a nonexistent project through
  `_mcp_enforce_project`; REST reads only enforce. A read can squat a name (for
  the whole group now). Make MCP reads enforce-only.
- `_try_claim_project` checks then grants without a lock: two keys racing for a
  new name can both get it.
- Hand-off listing has no continuation token and no per-bucket quota;
  `Content-Type` is unsigned (an uploaded HTML file is served from the S3 host).
- One `KEY_BUCKETS` map serves key and group names; a key named like a group
  inherits its bucket.
