# SPDX-License-Identifier: MIT
"""Operations tables and reads for the admin UI (dashboard v2, track C).

Kept apart from postgresql.py so the main store stays readable: this mixin
holds the shared activity feed, the reflection run history, the server
diagnostics read and the board thread index. ``PostgresStore`` inherits it and
calls ``_init_ops_schema`` from its own schema init.

- ``activity_events``: every worker's activity, written in batches by the
  activity bus (never on a request's path) and pruned to the last N rows or
  D days, whichever keeps less.
- ``reflection_runs``: one row per reflection cycle, so "last run" and the
  history survive a restart and read the same from every worker.
- The thread index reads the boards convention (tags ``msg``, ``thread:``,
  ``from:``, ``to:``, ``done``, ``kind:``, ``file:``; see docs/dashboard-v2.md)
  in SQL, so a board of any length is grouped without shipping its messages.
"""

from __future__ import annotations

import json
from typing import Any, Optional

# Postgres advisory-lock key a worker holds while it runs a reflection cycle
# (scheduler.py takes it; list_reflection_runs reads it as "running"). Any
# fixed number works; this is "refl" in ASCII.
_REFLECTION_LOCK_KEY = 0x7265666C

# Slug for messages with no thread: tag (the same as boards-model.js NO_THREAD).
NO_THREAD = "-"

# Board thread index: messages of one project tagged msg, each with its slug.
# The slug is the first thread: tag, as boards-model.js reads it.
_BOARD_MSGS = """
    SELECT m.id, m.created_at, m.subject, m.content, m.written_by, m.tags,
           COALESCE((SELECT substr(t, 8) FROM jsonb_array_elements_text(m.tags) AS t
                      WHERE t LIKE 'thread:_%%' LIMIT 1), %s) AS slug
      FROM memories m
     WHERE m.project_id = %s AND NOT m.obsolete AND m.tags @> '["msg"]'::jsonb
"""


class OpsStoreMixin:
    """Mixed into PostgresStore; uses its ``pool``."""

    pool: Any

    # ── Schema ────────────────────────────────────────────────────────────

    async def _init_ops_schema(self, conn) -> None:
        """Idempotent DDL for the tables above. Runs inside _init_schema."""
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS activity_events (
                id          BIGSERIAL PRIMARY KEY,
                ts          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                type        TEXT NOT NULL,
                summary     TEXT NOT NULL,
                project     TEXT,
                agent       TEXT,
                detail      TEXT,
                memory_id   TEXT,
                owner_id    TEXT,
                pid         INTEGER
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_events_ts ON activity_events(ts)")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_events_owner "
            "ON activity_events(owner_id, id DESC)")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS reflection_runs (
                id          BIGSERIAL PRIMARY KEY,
                started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMPTZ,
                trigger     TEXT,
                pid         INTEGER,
                result      JSONB NOT NULL DEFAULT '{}'::jsonb
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reflection_runs_started "
            "ON reflection_runs(started_at DESC)")

    # ── Activity ──────────────────────────────────────────────────────────

    async def insert_activity_events(self, events: list[dict]) -> None:
        """Write a batch of events (dicts from ActivityBus) in one transaction."""
        if not events:
            return
        rows = [(e["ts"], e["type"], e["summary"], e.get("project"), e.get("agent"),
                 e.get("detail"), e.get("memory_id"), e.get("owner_id"), e.get("pid"))
                for e in events]
        async with self.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "INSERT INTO activity_events "
                    "(ts, type, summary, project, agent, detail, memory_id, owner_id, pid) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    rows,
                )
            await conn.commit()

    async def prune_activity_events(self, keep_rows: int, keep_days: float) -> int:
        """Keep at most ``keep_rows`` rows and nothing older than ``keep_days``."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """DELETE FROM activity_events
                    WHERE ts < NOW() - make_interval(secs => %s)
                       OR id <= (SELECT id FROM activity_events
                                  ORDER BY id DESC OFFSET %s LIMIT 1)""",
                (float(keep_days) * 86400.0, int(keep_rows)),
            )
            n = cur.rowcount or 0
            await conn.commit()
        return n

    async def list_activity_events(
        self,
        owner_id: str,
        since: int = 0,
        before: int = 0,
        types: Optional[list[str]] = None,
        project: Optional[str] = None,
        projects_in: Optional[list[str]] = None,
        agent: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict]:
        """Events newest first. ``projects_in`` limits a scoped key to its grant
        (events with no project are left out for it)."""
        cond = ["owner_id = %s"]
        params: list = [owner_id]
        if since:
            cond.append("id > %s")
            params.append(since)
        if before:
            cond.append("id < %s")
            params.append(before)
        if types:
            cond.append("type = ANY(%s)")
            params.append(types)
        if project:
            cond.append("project = %s")
            params.append(project)
        if projects_in is not None:
            cond.append("project = ANY(%s)")
            params.append(projects_in)
        if agent:
            cond.append("agent = %s")
            params.append(agent)
        params.append(limit)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, ts, type, summary, project, agent, detail, memory_id "
                f"FROM activity_events WHERE {' AND '.join(cond)} "
                "ORDER BY id DESC LIMIT %s",
                params,
            )
            rows = await cur.fetchall()
        for r in rows:
            r["ts"] = r["ts"].isoformat() if r["ts"] else None
        return rows

    async def activity_stats(self, owner_id: str) -> dict:
        """Counts over the kept events of one owner."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT COUNT(*) AS kept,
                          MIN(ts) AS oldest,
                          COUNT(*) FILTER (WHERE ts > NOW() - INTERVAL '1 hour') AS last_hour
                     FROM activity_events WHERE owner_id = %s""",
                (owner_id,),
            )
            head = await cur.fetchone()
            cur = await conn.execute(
                "SELECT type, COUNT(*) AS n FROM activity_events "
                "WHERE owner_id = %s AND ts > NOW() - INTERVAL '24 hours' GROUP BY type",
                (owner_id,),
            )
            by_type = {r["type"]: r["n"] for r in await cur.fetchall()}
        return {
            "kept": head["kept"],
            "oldest": head["oldest"].isoformat() if head["oldest"] else None,
            "last_hour": head["last_hour"],
            "by_type_24h": by_type,
        }

    # ── Reflection history ────────────────────────────────────────────────

    async def start_reflection_run(self, trigger: str, pid: int) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO reflection_runs (trigger, pid) VALUES (%s, %s) RETURNING id",
                (trigger, pid),
            )
            row = await cur.fetchone()
            await conn.commit()
        return row["id"]

    async def finish_reflection_run(self, run_id: int, result: dict, keep: int = 200) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE reflection_runs SET finished_at = NOW(), result = %s::jsonb WHERE id = %s",
                (json.dumps(result), run_id),
            )
            await conn.execute(
                "DELETE FROM reflection_runs WHERE id <= "
                "(SELECT id FROM reflection_runs ORDER BY id DESC OFFSET %s LIMIT 1)",
                (keep,),
            )
            await conn.commit()

    async def list_reflection_runs(self, limit: int = 20) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                # A run is "running" only while a worker holds the reflection
                # advisory lock (scheduler._LOCK_KEY), and only the newest
                # unfinished row. A run whose worker was killed or cancelled
                # mid-cycle (a deploy) never finished its row; it used to
                # read as running for 6 h and disable "Run now" (Fable
                # review 2026-12-20). A bigint key k is held as classid = k>>32,
                # objid = k & 0xffffffff, objsubid = 1.
                """WITH held AS (
                       SELECT EXISTS (SELECT 1 FROM pg_locks
                                      WHERE locktype = 'advisory' AND granted
                                        AND database = (SELECT oid FROM pg_database
                                                        WHERE datname = current_database())
                                        AND classid = (%s::bigint >> 32)::oid
                                        AND objid = (%s::bigint & 4294967295)::oid
                                        AND objsubid = 1) AS on),
                   newest AS (SELECT max(id) AS id FROM reflection_runs WHERE finished_at IS NULL)
                   SELECT r.id, r.started_at, r.finished_at, r.trigger, r.pid, r.result,
                          (r.finished_at IS NULL AND held.on AND r.id = newest.id) AS running
                   FROM reflection_runs r, held, newest
                   ORDER BY r.id DESC LIMIT %s""",
                (_REFLECTION_LOCK_KEY, _REFLECTION_LOCK_KEY, limit),
            )
            rows = await cur.fetchall()
        out = []
        for r in rows:
            res = r["result"] if isinstance(r["result"], dict) else json.loads(r["result"] or "{}")
            if r["finished_at"] is None and not r["running"]:
                # Started, never finished, and no worker holds the lock: its
                # worker stopped or was killed mid-cycle.
                res = {**res, "error": res.get("error") or "did not finish (its worker stopped?)"}
            out.append({
                **res,
                "id": r["id"],
                "started_at": res.get("started_at") or (r["started_at"].isoformat() if r["started_at"] else None),
                "finished_at": res.get("finished_at") or (r["finished_at"].isoformat() if r["finished_at"] else None),
                "trigger": r["trigger"],
                "pid": r["pid"],
                "running": bool(r["running"]),
            })
        return out

    # ── Diagnostics ───────────────────────────────────────────────────────

    async def database_diagnostics(self) -> dict:
        """Postgres version, database size, and the vector column's width."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT current_setting('server_version') AS version,
                          current_database() AS name,
                          pg_database_size(current_database()) AS size_bytes,
                          (SELECT extversion FROM pg_extension WHERE extname = 'vector') AS pgvector,
                          (SELECT atttypmod FROM pg_attribute
                            WHERE attrelid = 'memories'::regclass AND attname = 'embedding'
                              AND NOT attisdropped) AS embedding_column_dim"""
            )
            row = await cur.fetchone()
        dim = row["embedding_column_dim"]
        return {
            "version": row["version"],
            "name": row["name"],
            "size_bytes": row["size_bytes"],
            "pgvector": row["pgvector"],
            "embedding_column_dim": dim if dim and dim > 0 else None,
        }

    # ── Board thread index ────────────────────────────────────────────────

    async def board_threads(
        self,
        project_id: str,
        state: str = "all",
        wait: Optional[str] = None,
        thread: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        """One board's threads, most recently active first, with paging.

        The reading is boards-model.js's: a thread is done when any message
        carries ``done``; while open it waits on the ``to:`` names of its
        latest message; people are every ``from:`` and ``to:`` on it.
        ``subject`` is the latest non-empty subject, else the first line of
        the first message.
        """
        filt: list[str] = []
        fparams: list = []
        if state == "open":
            filt.append("NOT done")
        elif state == "done":
            filt.append("done")
        if wait:
            filt.append("%s = ANY(waits)")
            fparams.append(wait)
        if thread:
            filt.append("slug = %s")
            fparams.append(thread)
        where = f"WHERE {' AND '.join(filt)}" if filt else ""
        sql = f"""
            WITH msgs AS ({_BOARD_MSGS}),
            agg AS (
                SELECT slug,
                       COUNT(*) AS count,
                       MIN(created_at) AS first_at,
                       MAX(created_at) AS last_at,
                       BOOL_OR(tags ? 'done') AS done,
                       MIN(created_at) FILTER (WHERE tags ? 'done') AS done_at,
                       BOOL_OR(EXISTS (SELECT 1 FROM jsonb_array_elements_text(tags) t
                                        WHERE t LIKE 'file:_%%')) AS has_file
                  FROM msgs GROUP BY slug
            ),
            last AS (
                SELECT DISTINCT ON (slug) slug, id AS last_id, written_by AS last_written_by,
                       ARRAY(SELECT substr(t, 4) FROM jsonb_array_elements_text(tags) t
                              WHERE t LIKE 'to:_%%') AS last_to,
                       (SELECT substr(t, 6) FROM jsonb_array_elements_text(tags) t
                         WHERE t LIKE 'from:_%%' LIMIT 1) AS last_from,
                       (SELECT substr(t, 6) FROM jsonb_array_elements_text(tags) t
                         WHERE t LIKE 'kind:_%%' LIMIT 1) AS kind
                  FROM msgs ORDER BY slug, created_at DESC, id DESC
            ),
            subj AS (
                SELECT DISTINCT ON (slug) slug, subject
                  FROM msgs WHERE COALESCE(subject, '') <> ''
                 ORDER BY slug, created_at DESC, id DESC
            ),
            firstline AS (
                SELECT DISTINCT ON (slug) slug,
                       left(btrim(substring(content FROM '[^\\n]*\\S[^\\n]*')), 300) AS line
                  FROM msgs ORDER BY slug, created_at ASC, id ASC
            ),
            people AS (
                SELECT slug, ARRAY_AGG(DISTINCT substring(t FROM '^(?:from|to):(.+)$')) AS people
                  FROM msgs, jsonb_array_elements_text(tags) t
                 WHERE t ~ '^(from|to):.'
                 GROUP BY slug
            ),
            after_done AS (
                SELECT m.slug, COUNT(*) AS n
                  FROM msgs m JOIN agg a USING (slug)
                 WHERE a.done_at IS NOT NULL AND m.created_at > a.done_at
                 GROUP BY m.slug
            ),
            threads AS (
                SELECT a.slug, a.count, a.first_at, a.last_at, a.done, a.has_file,
                       COALESCE(ad.n, 0) AS after_done,
                       CASE WHEN a.done THEN ARRAY[]::text[] ELSE l.last_to END AS waits,
                       l.last_to, l.last_from, l.last_written_by, l.last_id, l.kind,
                       COALESCE(s.subject, f.line, '') AS subject,
                       COALESCE(p.people, ARRAY[]::text[]) AS people
                  FROM agg a
                  JOIN last l USING (slug)
                  LEFT JOIN subj s USING (slug)
                  LEFT JOIN firstline f USING (slug)
                  LEFT JOIN people p USING (slug)
                  LEFT JOIN after_done ad USING (slug)
            ),
            shown AS (SELECT * FROM threads {where})
            SELECT (SELECT COUNT(*) FROM shown) AS total,
                   (SELECT COALESCE(SUM(count), 0) FROM threads) AS messages,
                   (SELECT COUNT(*) FROM threads WHERE NOT done) AS open,
                   (SELECT COALESCE(JSON_AGG(w ORDER BY w.oldest), '[]'::json) FROM (
                        SELECT name, COUNT(*) AS count, MIN(last_at) AS oldest
                          FROM threads, UNNEST(waits) AS name GROUP BY name) w) AS waiting,
                   (SELECT COALESCE(JSON_AGG(row_to_json(pg) ORDER BY pg.last_at DESC, pg.slug), '[]'::json) FROM (
                        SELECT * FROM shown ORDER BY last_at DESC, slug LIMIT %s OFFSET %s) pg) AS threads
        """
        params = [NO_THREAD, project_id, *fparams, limit, offset]
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            row = await cur.fetchone()
        threads = row["threads"] or []
        for t in threads:
            t["people"] = sorted(p for p in (t.get("people") or []) if p)
            t.pop("done_at", None)
        return {
            "threads": threads,
            "total": row["total"],
            "messages": int(row["messages"] or 0),
            "open": row["open"],
            "waiting": row["waiting"] or [],
        }

    async def board_messages(
        self, project_id: str, thread: str, limit: int = 500, offset: int = 0
    ) -> list[dict]:
        """One thread's messages, oldest first."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""SELECT x.id FROM ({_BOARD_MSGS}) x WHERE x.slug = %s
                    ORDER BY x.created_at ASC, x.id ASC LIMIT %s OFFSET %s""",
                (NO_THREAD, project_id, thread, limit, offset),
            )
            ids = [r["id"] for r in await cur.fetchall()]
            if not ids:
                return []
            cur = await conn.execute(
                "SELECT * FROM memories WHERE id = ANY(%s) ORDER BY created_at ASC, id ASC",
                (ids,),
            )
            rows = await cur.fetchall()
        return rows
