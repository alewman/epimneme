"""PostgreSQL unified store — async, with pgvector, decay, dedup, versioning.

Replaces the synchronous store with a fully async implementation using
psycopg3's AsyncConnectionPool.  Adds memory decay fields, SimHash
deduplication, and memory versioning.

Requires PostgreSQL extensions:
    CREATE EXTENSION IF NOT EXISTS vector;
    CREATE EXTENSION IF NOT EXISTS pg_trgm;
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from epimneme.core.models import (
    Entity,
    EntityKind,
    EntityResult,
    Memory,
    MemoryKind,
    MemoryResult,
    Project,
    Relationship,
    Session,
)
from epimneme.stores.ops import OpsStoreMixin  # admin UI ops tables and reads
from epimneme.tenancy import (
    ALL_OWNERS,
    DEFAULT_OWNER_ID,
    DEFAULT_OWNER_NAME,
    GLOBAL_PROJECT_NAME,
    LEGACY_GLOBAL_PROJECT_ID,
    current_owner,
    global_project_id,
    is_global_project_id,
)

logger = logging.getLogger(__name__)


class PostgresStore(OpsStoreMixin):
    """Async PostgreSQL store with pgvector, decay, dedup, and versioning."""

    def __init__(
        self,
        dsn: str,
        embedding_dim: int = 384,
        min_pool: int = 2,
        max_pool: int = 10,
        pool_timeout: float = 30.0,
        hnsw_ef_search: int = 100,
    ) -> None:
        self.dsn = dsn
        self.embedding_dim = embedding_dim
        self.hnsw_ef_search = hnsw_ef_search
        self.pool = AsyncConnectionPool(
            dsn,
            min_size=min_pool,
            max_size=max_pool,
            timeout=pool_timeout,
            kwargs={"row_factory": dict_row, "autocommit": False},
            open=False,
        )

    async def open(self) -> None:
        """Open the connection pool and initialize schema."""
        await self.pool.open(wait=True)
        await self._init_schema()
        logger.info("PostgreSQL store opened (async)")

    async def close(self) -> None:
        await self.pool.close()

    # ── Schema ───────────────────────────────────────────────────────────

    async def _init_schema(self) -> None:
        """Create all tables, extensions, indexes if they don't exist."""
        async with self.pool.connection() as conn:
            # Serialize concurrent schema init across multiple worker processes.
            # Postgres's IF NOT EXISTS DDL is not fully race-proof under concurrent
            # execution (observed: "tuple concurrently updated"). Transaction-scoped
            # advisory lock auto-releases on commit/rollback -- no manual unlock needed.
            await conn.execute("SELECT pg_advisory_xact_lock(847329001)")

            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

            # ── Owners (tenants) ──
            # The tenant boundary: project names are unique per owner, not
            # globally. Migration 006 swaps the index and adopts existing rows;
            # this only has to make the shape exist for a fresh database.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS owners (
                    id          TEXT PRIMARY KEY,
                    name        TEXT NOT NULL UNIQUE,
                    created_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            await conn.execute(
                "INSERT INTO owners (id, name) VALUES (%s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (DEFAULT_OWNER_ID, DEFAULT_OWNER_NAME),
            )

            # ── Projects ──
            # `name UNIQUE` here is the pre-tenancy shape, kept so a fresh
            # database is never briefly unconstrained. Migration 006 replaces
            # it with UNIQUE (owner_id, name).
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id          TEXT PRIMARY KEY,
                    owner_id    TEXT,
                    name        TEXT NOT NULL UNIQUE,
                    path        TEXT,
                    description TEXT,
                    created_at  TIMESTAMPTZ DEFAULT NOW(),
                    updated_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # ── Sessions ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id          TEXT PRIMARY KEY,
                    project_id  TEXT REFERENCES projects(id) ON DELETE SET NULL,
                    task        TEXT,
                    started_at  TIMESTAMPTZ DEFAULT NOW(),
                    ended_at    TIMESTAMPTZ,
                    summary     TEXT,
                    handoff     TEXT
                )
            """)

            # ── Memories (pgvector + decay + versioning + dedup) ──
            await conn.execute(f"""
                CREATE TABLE IF NOT EXISTS memories (
                    id                  TEXT PRIMARY KEY,
                    project_id          TEXT REFERENCES projects(id) ON DELETE SET NULL,
                    session_id          TEXT REFERENCES sessions(id) ON DELETE SET NULL,
                    kind                TEXT NOT NULL,
                    content             TEXT NOT NULL,
                    subject             TEXT,
                    confidence          REAL DEFAULT 1.0,
                    supersedes          TEXT,
                    obsolete            BOOLEAN DEFAULT FALSE,
                    pinned              BOOLEAN DEFAULT FALSE,
                    tags                JSONB DEFAULT '[]'::jsonb,
                    embedding           vector({self.embedding_dim}),
                    content_tsv         TSVECTOR,
                    -- Versioning
                    version             INTEGER DEFAULT 1,
                    version_of          TEXT,
                    -- Deduplication
                    simhash             BIGINT,
                    -- Decay / retrievability
                    storage_strength    REAL DEFAULT 0.0,
                    retrieval_strength  REAL DEFAULT 1.0,
                    access_count        INTEGER DEFAULT 0,
                    last_accessed       TIMESTAMPTZ,
                    -- Timestamps
                    created_at          TIMESTAMPTZ DEFAULT NOW(),
                    updated_at          TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # ── Add columns for existing DBs (idempotent) ──
            _IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
            _TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_ .()]*$", re.IGNORECASE)
            for col_name, col_type in [
                ("content_tsv", "TSVECTOR"),
                ("version", "INTEGER DEFAULT 1"),
                ("version_of", "TEXT"),
                ("simhash", "BIGINT"),
                ("storage_strength", "REAL DEFAULT 0.0"),
                ("retrieval_strength", "REAL DEFAULT 1.0"),
                ("access_count", "INTEGER DEFAULT 0"),
                ("last_accessed", "TIMESTAMPTZ"),
                ("pinned", "BOOLEAN DEFAULT FALSE"),
                ("written_by", "TEXT"),
            ]:
                if not _IDENT_RE.match(col_name) or not _TYPE_RE.match(col_type):
                    raise ValueError(f"Invalid column definition: {col_name} {col_type}")
                cur = await conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = %s AND column_name = %s",
                    ("memories", col_name),
                )
                if not (await cur.fetchone()):
                    # col_name/col_type are validated against strict regexes above
                    await conn.execute(
                        f"ALTER TABLE memories ADD COLUMN {col_name} {col_type}"
                    )

            # ── Add columns for existing projects table (idempotent) ──
            for col_name, col_type in [
                ("persistent_memories", "BOOLEAN DEFAULT FALSE"),
                ("owner_id", "TEXT"),
                ("log_mode", "BOOLEAN DEFAULT FALSE"),
            ]:
                if not _IDENT_RE.match(col_name) or not _TYPE_RE.match(col_type):
                    raise ValueError(f"Invalid column definition: {col_name} {col_type}")
                cur = await conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = %s AND column_name = %s",
                    ("projects", col_name),
                )
                if not (await cur.fetchone()):
                    await conn.execute(
                        f"ALTER TABLE projects ADD COLUMN {col_name} {col_type}"
                    )

            # ── tsvector trigger ──
            await conn.execute("""
                CREATE OR REPLACE FUNCTION memories_tsv_trigger() RETURNS trigger AS $$
                BEGIN
                    NEW.content_tsv :=
                        setweight(to_tsvector('english', COALESCE(NEW.subject, '')), 'A') ||
                        to_tsvector('english', NEW.content);
                    RETURN NEW;
                END
                $$ LANGUAGE plpgsql
            """)
            await conn.execute("""
                DO $$ BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_trigger WHERE tgname = 'trig_memories_tsv'
                    ) THEN
                        CREATE TRIGGER trig_memories_tsv
                        BEFORE INSERT OR UPDATE OF content, subject ON memories
                        FOR EACH ROW EXECUTE FUNCTION memories_tsv_trigger();
                    END IF;
                END $$
            """)

            # Backfill tsvector for existing rows
            await conn.execute("""
                UPDATE memories
                SET content_tsv =
                    setweight(to_tsvector('english', COALESCE(subject, '')), 'A') ||
                    to_tsvector('english', content)
                WHERE content_tsv IS NULL
            """)

            # ── Memory access log ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_access (
                    id          SERIAL PRIMARY KEY,
                    memory_id   TEXT REFERENCES memories(id) ON DELETE CASCADE,
                    accessed_at TIMESTAMPTZ DEFAULT NOW(),
                    context     TEXT
                )
            """)

            # ── Entities (graph nodes) ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS entities (
                    id          TEXT PRIMARY KEY,
                    name        TEXT NOT NULL,
                    kind        TEXT NOT NULL,
                    project_id  TEXT,
                    properties  JSONB DEFAULT '{}'::jsonb,
                    created_at  TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE(name, project_id)
                )
            """)

            # ── Relationships (graph edges) ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS relationships (
                    id          SERIAL PRIMARY KEY,
                    from_entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    to_entity   TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    relation    TEXT NOT NULL,
                    properties  JSONB DEFAULT '{}'::jsonb,
                    UNIQUE(from_entity, to_entity, relation)
                )
            """)

            # ── Memory-Entity links ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_entities (
                    memory_id   TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    entity_id   TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                    relation    TEXT NOT NULL DEFAULT 'about',
                    created_at  TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (memory_id, entity_id)
                )
            """)

            # ── API Keys ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS api_keys (
                    id          TEXT PRIMARY KEY,
                    key_hash    TEXT NOT NULL UNIQUE,
                    key_prefix  TEXT NOT NULL,
                    name        TEXT NOT NULL UNIQUE,
                    role        TEXT NOT NULL DEFAULT 'agent',
                    projects    TEXT[] NOT NULL DEFAULT '{}',
                    owner_id    TEXT,
                    created_at  TIMESTAMPTZ DEFAULT NOW(),
                    expires_at  TIMESTAMPTZ,
                    revoked_at  TIMESTAMPTZ,
                    last_used   TIMESTAMPTZ
                )
            """)

            # ── Key groups: one grant shared by several keys ──
            # A key in a group reaches the group's projects plus its own;
            # a project claimed by any member is added to the group.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS key_groups (
                    id          TEXT PRIMARY KEY,
                    name        TEXT NOT NULL UNIQUE,
                    owner_id    TEXT,
                    projects    TEXT[] NOT NULL DEFAULT '{}',
                    created_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # ── Add columns for existing api_keys table (idempotent) ──
            for col_name, col_type in [
                ("owner_id", "TEXT"),
                ("group_id", "TEXT"),
            ]:
                if not _IDENT_RE.match(col_name) or not _TYPE_RE.match(col_type):
                    raise ValueError(f"Invalid column definition: {col_name} {col_type}")
                cur = await conn.execute(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = %s AND column_name = %s",
                    ("api_keys", col_name),
                )
                if not (await cur.fetchone()):
                    await conn.execute(
                        f"ALTER TABLE api_keys ADD COLUMN {col_name} {col_type}"
                    )

            # ── UI v2: agents and admin (key aliases, "runs on") ──
            # runs_on: a free-text note an admin keeps about where a key is
            # used (a machine name). Never a secret; shown to admins only.
            # key_aliases: board agent names (the `to:`/`from:` names) mapped
            # to a key of the same owner, so the UI can say when the agent
            # behind a name last used its key. One alias per owner.
            await conn.execute("ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS runs_on TEXT")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS key_aliases (
                    owner_id    TEXT NOT NULL,
                    alias       TEXT NOT NULL,
                    key_id      TEXT NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
                    created_at  TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (owner_id, alias)
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_key_aliases_key ON key_aliases(key_id)")
            # ── end UI v2: agents and admin ──
            # ── Admin UI ops tables (activity, reflection runs): stores/ops.py ──
            await self._init_ops_schema(conn)

            # ── Schema migrations tracking ──
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version     INTEGER PRIMARY KEY,
                    name        TEXT NOT NULL,
                    applied_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # ── Indexes ──
            idx = [
                "CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id)",
                "CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project_id)",
                "CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(kind)",
                "CREATE INDEX IF NOT EXISTS idx_memories_obsolete ON memories(obsolete) WHERE NOT obsolete",
                "CREATE INDEX IF NOT EXISTS idx_memories_content_trgm ON memories USING gin (content gin_trgm_ops)",
                "CREATE INDEX IF NOT EXISTS idx_memories_content_tsv ON memories USING gin (content_tsv)",
                "CREATE INDEX IF NOT EXISTS idx_memories_simhash ON memories(simhash) WHERE simhash IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS idx_memories_version_of ON memories(version_of) WHERE version_of IS NOT NULL",
                "DROP INDEX IF EXISTS idx_memories_embedding",
                (
                    "CREATE INDEX IF NOT EXISTS idx_memories_embedding_hnsw "
                    "ON memories USING hnsw (embedding vector_cosine_ops) "
                    "WITH (m = 32, ef_construction = 200)"
                ),
                "CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name)",
                "CREATE INDEX IF NOT EXISTS idx_entities_project ON entities(project_id)",
                "CREATE INDEX IF NOT EXISTS idx_relationships_from ON relationships(from_entity)",
                "CREATE INDEX IF NOT EXISTS idx_relationships_to ON relationships(to_entity)",
                "CREATE INDEX IF NOT EXISTS idx_memory_entities_mem ON memory_entities(memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_entities_ent ON memory_entities(entity_id)",
                "CREATE INDEX IF NOT EXISTS idx_memory_access_memory ON memory_access(memory_id)",
                "CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash)",
                "CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id)",
            ]
            for ddl in idx:
                await conn.execute(ddl)

            await conn.commit()
            logger.info("PostgreSQL schema initialized")

    # ── Tenant scoping ───────────────────────────────────────────────────

    def _global_pid(self, owner_id: Optional[str] = None) -> str:
        """The caller's ``__global__`` project id — where unscoped rows live."""
        return global_project_id(owner_id or current_owner())

    def _project_scope(
        self,
        project_id: Optional[str],
        column: str = "project_id",
        owner_id: Optional[str] = None,
    ) -> tuple[str, list]:
        """SQL restricting rows to one project, or to the caller's whole tenant.

        Before owners existed, ``project_id=None`` appended *no filter at all*,
        so a key scoped to one project read every project in the installation
        just by omitting the parameter. That is why this returns a predicate
        unconditionally: there is no unfiltered branch left to fall into.

        "No project" now means "every project I own" — the same rows on a
        single-tenant install, and the tenant boundary on any other.
        """
        # UI v2 track A: a list of ids scopes to exactly those projects (an
        # empty list matches nothing). Callers build it from the owner's own
        # projects, so it never widens past the tenant.
        if isinstance(project_id, (list, tuple)):
            return f"{column} = ANY(%s)", [list(project_id)]
        if project_id:
            return f"{column} = %s", [project_id]
        return (
            f"{column} IN (SELECT id FROM projects WHERE owner_id = %s)",
            [owner_id or current_owner()],
        )

    # ── Projects ─────────────────────────────────────────────────────────

    async def create_project(self, project: Project) -> Project:
        """Insert a project, or return the owner's existing one of that name.

        Names collide only within an owner, so two tenants can both hold
        ``peoplesoft``. If the name is already taken in this owner, the caller
        gets back the row that exists rather than a duplicate with a new id —
        the previous behaviour, now scoped.
        """
        if not project.owner_id:
            project.owner_id = current_owner()
        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO projects (id, owner_id, name, path, description,
                                         persistent_memories, log_mode,
                                         created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (owner_id, name) DO NOTHING""",
                (project.id, project.owner_id, project.name, project.path,
                 project.description, project.persistent_memories,
                 project.log_mode, project.created_at, project.updated_at),
            )
            await conn.commit()
            cur = await conn.execute(
                "SELECT * FROM projects WHERE owner_id = %s AND name = %s",
                (project.owner_id, project.name),
            )
            row = await cur.fetchone()
        return self._row_to_project(row) if row else project

    async def get_project(
        self, name: str, owner_id: Optional[str] = None
    ) -> Optional[Project]:
        """Resolve a project name *within an owner*.

        This is the chokepoint the whole tenant boundary rests on: every
        caller that says ``project="peoplesoft"`` reaches the store here, so
        scoping this one lookup scopes the name space itself.
        """
        owner_id = owner_id or current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM projects WHERE owner_id = %s AND name = %s",
                (owner_id, name),
            )
            row = await cur.fetchone()
        return self._row_to_project(row) if row else None

    async def get_project_by_id(self, project_id: str) -> Optional[Project]:
        """Look up by id. Ids are globally unique, so this is owner-agnostic;
        callers that hand an id to a user must check ``project.owner_id``."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM projects WHERE id = %s", (project_id,)
            )
            row = await cur.fetchone()
        return self._row_to_project(row) if row else None

    async def list_projects(
        self, owner_id: Optional[str] = None, include_global: bool = False
    ) -> list[Project]:
        """List the served owner's projects.

        Pass ``ALL_OWNERS`` to cross the tenant boundary — reflection GC and
        the admin CLI do; nothing serving a request should.

        The ``__global__`` project is where unscoped memories are filed; it is
        storage, not something anyone named, so it stays out of listings unless
        ``include_global``.
        """
        owner_id = owner_id or current_owner()
        hide = "" if include_global else f" AND name <> '{GLOBAL_PROJECT_NAME}'"
        async with self.pool.connection() as conn:
            if owner_id == ALL_OWNERS:
                cur = await conn.execute(
                    f"SELECT * FROM projects WHERE TRUE{hide} "
                    "ORDER BY updated_at DESC"
                )
            else:
                cur = await conn.execute(
                    f"SELECT * FROM projects WHERE owner_id = %s{hide} "
                    "ORDER BY updated_at DESC",
                    (owner_id,),
                )
            rows = await cur.fetchall()
        return [self._row_to_project(r) for r in rows]

    async def count_projects(
        self, owner_id: Optional[str] = None, include_global: bool = False
    ) -> int:
        """Count the served owner's projects, or ``ALL_OWNERS`` for every one.

        Excludes ``__global__`` for the same reason :meth:`list_projects` does.
        """
        owner_id = owner_id or current_owner()
        hide = "" if include_global else f" AND name <> '{GLOBAL_PROJECT_NAME}'"
        async with self.pool.connection() as conn:
            if owner_id == ALL_OWNERS:
                cur = await conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM projects WHERE TRUE{hide}"
                )
            else:
                cur = await conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM projects WHERE owner_id = %s{hide}",
                    (owner_id,),
                )
            row = await cur.fetchone()
        return row["cnt"] if row else 0

    async def set_project_persistent(
        self, project_name: str, enabled: bool, owner_id: Optional[str] = None
    ) -> bool:
        """Enable or disable persistent memories for one owner's project."""
        owner_id = owner_id or current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE projects SET persistent_memories = %s, updated_at = NOW()
                   WHERE owner_id = %s AND name = %s""",
                (enabled, owner_id, project_name),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def set_project_log_mode(
        self, project_name: str, enabled: bool, owner_id: Optional[str] = None
    ) -> bool:
        """Turn log mode on or off for one owner's project."""
        owner_id = owner_id or current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE projects SET log_mode = %s, updated_at = NOW()
                   WHERE owner_id = %s AND name = %s""",
                (enabled, owner_id, project_name),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def is_log_mode_project(self, project_id: Optional[str]) -> bool:
        """True if the project with this id is in log mode."""
        if not project_id:
            return False
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT log_mode FROM projects WHERE id = %s", (project_id,)
            )
            row = await cur.fetchone()
        return bool(row and row.get("log_mode"))

    async def get_log_mode_project_ids(self) -> set[str]:
        """Return the ids of every project in log mode, in every owner."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM projects WHERE log_mode = TRUE"
            )
            rows = await cur.fetchall()
        return {r["id"] for r in rows}

    async def ensure_global_project(self, owner_id: Optional[str] = None) -> str:
        """Return the id of an owner's ``__global__`` project, creating it.

        Memories with no project live here rather than at ``project_id IS
        NULL``, so that "unscoped" is still inside exactly one tenant.

        The id is derived, so this costs one idempotent INSERT and no lookup.
        It is deliberately not cached: a cached "already exists" turns a
        missing row into a foreign-key error at write time, which is a worse
        trade than one round trip on a path that already does several.
        """
        owner_id = owner_id or current_owner()
        gid = global_project_id(owner_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO projects (id, owner_id, name, description)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (owner_id, name) DO NOTHING""",
                (gid, owner_id, GLOBAL_PROJECT_NAME,
                 "Memories not scoped to any project"),
            )
            await conn.commit()
        return gid

    async def get_persistent_project_ids(self) -> set[str]:
        """Return the set of project IDs that have persistent_memories enabled."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM projects WHERE persistent_memories = TRUE"
            )
            rows = await cur.fetchall()
        return {r["id"] for r in rows}

    # ── Sessions ─────────────────────────────────────────────────────────

    async def create_session(self, session: Session) -> Session:
        # Same rule as store_memory: no project means the owner's global one,
        # never NULL, so the session stays readable.
        if not session.project_id:
            session.project_id = await self.ensure_global_project()
        async with self.pool.connection() as conn:
            # Assign a per-project monotonic ordinal so the retrieval layer
            # can apply session-recency boosts without relying on timestamps.
            cur = await conn.execute(
                """SELECT COALESCE(MAX(session_ordinal), 0) + 1
                   FROM sessions
                   WHERE project_id IS NOT DISTINCT FROM %s""",
                (session.project_id,),
            )
            row = await cur.fetchone()
            ordinal = list(row.values())[0] if row else 1
            session.session_ordinal = ordinal

            await conn.execute(
                """INSERT INTO sessions (id, project_id, task, started_at, ended_at, summary, handoff, session_ordinal)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (session.id, session.project_id, session.task,
                 session.started_at, session.ended_at, session.summary, session.handoff,
                 session.session_ordinal),
            )
            await conn.commit()
        return session

    async def get_session_by_id(self, session_id: str) -> Optional[Session]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM sessions WHERE id = %s", (session_id,)
            )
            row = await cur.fetchone()
        return self._row_to_session(row) if row else None

    async def get_session_ordinals(self, session_ids: list[str]) -> dict[str, int]:
        """Return a mapping of session_id → session_ordinal for the given IDs.

        Sessions with no ordinal (pre-migration rows that were never backfilled)
        are omitted from the result rather than defaulting to 0.
        """
        if not session_ids:
            return {}
        placeholders = ", ".join(["%s"] * len(session_ids))
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""SELECT id, session_ordinal FROM sessions
                    WHERE id IN ({placeholders})
                      AND session_ordinal IS NOT NULL""",
                session_ids,
            )
            rows = await cur.fetchall()
        return {r["id"]: r["session_ordinal"] for r in rows}

    async def end_session(self, session_id: str, summary: str, handoff: Optional[str] = None) -> None:
        now = datetime.now(timezone.utc)
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE sessions SET ended_at = %s, summary = %s, handoff = %s WHERE id = %s",
                (now, summary, handoff, session_id),
            )
            await conn.commit()

    async def get_last_session(self, project_id: Optional[str] = None) -> Optional[Session]:
        scope, params = self._project_scope(project_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM sessions WHERE {scope} ORDER BY started_at DESC LIMIT 1",
                params,
            )
            row = await cur.fetchone()
        return self._row_to_session(row) if row else None

    async def get_previous_session(self, project_id: Optional[str], exclude_id: str) -> Optional[Session]:
        scope, params = self._project_scope(project_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""SELECT * FROM sessions
                    WHERE {scope} AND id != %s
                    ORDER BY started_at DESC LIMIT 1""",
                [*params, exclude_id],
            )
            row = await cur.fetchone()
        return self._row_to_session(row) if row else None

    async def list_open_sessions(self, older_than_hours: Optional[float] = None) -> list[Session]:
        """List sessions that were started but never ended."""
        conditions = ["ended_at IS NULL"]
        params: list = []
        if older_than_hours is not None:
            conditions.append("started_at < NOW() - (%s || ' hours')::interval")
            params.append(str(older_than_hours))
        where = " AND ".join(conditions)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM sessions WHERE {where} ORDER BY started_at DESC",
                params,
            )
            rows = await cur.fetchall()
        return [self._row_to_session(r) for r in rows]

    # ── UI v2 track A: sessions list ──────────────────────────────────────

    async def list_sessions(
        self,
        limit: int = 50,
        offset: int = 0,
        before: Optional[datetime] = None,
        project_id: Optional[str] = None,
    ) -> list[dict]:
        """Sessions newest-started first, with their project's name, for the
        admin Sessions page. Scoped to the served owner's projects (or one
        project). ``before`` keeps only
        sessions started before that time."""
        # No "OR s.project_id IS NULL": such a row would show to every owner
        # (Fable review 2026-12-20). create_session files a session without a
        # project under the owner's __global__, and migration 006 moved the
        # old ones, so no row is left out.
        scope, params = self._project_scope(project_id, column="s.project_id")
        conditions = [scope]
        if before is not None:
            conditions.append("s.started_at < %s")
            params.append(before)
        params.extend([limit, offset])
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""SELECT s.*, p.name AS project_name
                    FROM sessions s
                    LEFT JOIN projects p ON p.id = s.project_id
                    WHERE {' AND '.join(conditions)}
                    ORDER BY s.started_at DESC, s.id
                    LIMIT %s OFFSET %s""",
                params,
            )
            rows = await cur.fetchall()
        out = []
        for r in rows:
            d = self._row_to_session(r).model_dump()
            d["project_name"] = r.get("project_name")
            out.append(d)
        return out

    async def force_close_session(self, session_id: str, summary: Optional[str] = None) -> bool:
        """Force-close an open session. Returns True if found and closed."""
        now = datetime.now(timezone.utc)
        summary = summary or "Session force-closed by admin"
        async with self.pool.connection() as conn:
            result = await conn.execute(
                "UPDATE sessions SET ended_at = %s, summary = %s WHERE id = %s AND ended_at IS NULL",
                (now, summary, session_id),
            )
            await conn.commit()
            return result.rowcount > 0

    # ── Memories ─────────────────────────────────────────────────────────

    async def store_memory(self, memory: Memory, embedding: Optional[list[float]] = None) -> Memory:
        """Store a memory with optional embedding vector.

        A memory with no project is filed under the caller's ``__global__``
        project rather than written with ``project_id = NULL``. Since reads are
        scoped to an owner's projects, a NULL row would be readable by nobody —
        stored successfully and then invisible.
        """
        if not memory.project_id:
            memory.project_id = await self.ensure_global_project()
        async with self.pool.connection() as conn:
            if memory.supersedes:
                await conn.execute(
                    "UPDATE memories SET obsolete = TRUE, updated_at = NOW() WHERE id = %s",
                    (memory.supersedes,),
                )
            await conn.execute(
                """INSERT INTO memories
                   (id, project_id, session_id, kind, content, subject,
                    confidence, supersedes, obsolete, tags, embedding,
                    version, version_of, simhash,
                    storage_strength, retrieval_strength, access_count, last_accessed,
                    pinned, written_by,
                    created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s,
                           %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (memory.id, memory.project_id, memory.session_id,
                 memory.kind.value, memory.content, memory.subject,
                 memory.confidence, memory.supersedes, memory.obsolete,
                 json.dumps(memory.tags), embedding,
                 memory.version, memory.version_of, memory.simhash,
                 memory.storage_strength, memory.retrieval_strength,
                 memory.access_count, memory.last_accessed,
                 memory.pinned, memory.written_by,
                 memory.created_at, memory.updated_at),
            )
            await conn.commit()
        return memory

    async def get_memory(self, memory_id: str) -> Optional[Memory]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM memories WHERE id = %s", (memory_id,)
            )
            row = await cur.fetchone()
        return self._row_to_memory(row) if row else None

    async def get_session_neighbors(
        self, session_id: str, created_at: datetime, n: int = 1
    ) -> list[Memory]:
        """Return up to n memories immediately before and after created_at
        within the same session, ordered by created_at.

        Used by parent-document (small-to-big) expansion: assembly.py fetches
        the sibling chunks adjacent to a hit so the reader sees the full
        exchange even when the hit itself is a truncated fragment.
        """
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                (SELECT * FROM memories WHERE session_id = %s AND created_at < %s
                 ORDER BY created_at DESC LIMIT %s)
                UNION ALL
                (SELECT * FROM memories WHERE session_id = %s AND created_at > %s
                 ORDER BY created_at ASC LIMIT %s)
                """,
                (session_id, created_at, n, session_id, created_at, n),
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(row) for row in rows]

    async def pin_memory(self, memory_id: str) -> bool:
        """Pin a memory so it is never garbage-collected."""
        async with self.pool.connection() as conn:
            result = await conn.execute(
                "UPDATE memories SET pinned = TRUE, updated_at = NOW() WHERE id = %s",
                (memory_id,),
            )
            await conn.commit()
            return result.rowcount > 0

    async def unpin_memory(self, memory_id: str) -> bool:
        """Remove the pin from a memory."""
        async with self.pool.connection() as conn:
            result = await conn.execute(
                "UPDATE memories SET pinned = FALSE, updated_at = NOW() WHERE id = %s",
                (memory_id,),
            )
            await conn.commit()
            return result.rowcount > 0

    async def get_pinned_memories(self, project_id: Optional[str] = None) -> list[Memory]:
        """Return all pinned, non-obsolete memories, optionally scoped to a project."""
        scope, params = self._project_scope(project_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM memories WHERE pinned = TRUE AND obsolete = FALSE "
                f"AND {scope} ORDER BY created_at",
                params,
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def boost_tsvector_terms(self, memory_id: str, terms: str) -> None:
        """Append terms at tsvector weight 'A' (highest priority).

        Used to boost preference-associated nouns so full-text search
        surfaces preference memories for vague queries.
        """
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                UPDATE memories
                SET content_tsv = content_tsv ||
                    setweight(to_tsvector('english', %s), 'A')
                WHERE id = %s
                """,
                (terms, memory_id),
            )

    async def update_memory(
        self,
        memory_id: str,
        content: str,
        subject: Optional[str] = None,
        tags: Optional[list[str]] = None,
        confidence: Optional[float] = None,
        embedding: Optional[list[float]] = None,
        simhash: Optional[int] = None,
        written_by: Optional[str] = None,
    ) -> Optional[Memory]:
        """Create a new version of a memory (old version is preserved).

        Returns the new versioned memory, or None if original not found.
        """
        original = await self.get_memory(memory_id)
        if not original:
            return None

        root_id = original.version_of or original.id
        new_version = original.version + 1

        new_memory = Memory(
            project_id=original.project_id,
            session_id=original.session_id,
            kind=original.kind,
            content=content,
            subject=subject if subject is not None else original.subject,
            confidence=confidence if confidence is not None else original.confidence,
            tags=tags if tags is not None else original.tags,
            version=new_version,
            version_of=root_id,
            simhash=simhash,
            written_by=written_by,
            storage_strength=original.storage_strength,
            retrieval_strength=original.retrieval_strength,
            access_count=original.access_count,
            last_accessed=original.last_accessed,
            # A pin belongs to the memory, not to one wording of it: before
            # this the new version came out unpinned (UI v2 track A).
            pinned=original.pinned,
        )

        # Atomic: mark old as superseded, insert new, copy entity links
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE memories SET obsolete = TRUE, updated_at = NOW() WHERE id = %s",
                (memory_id,),
            )
            await conn.execute(
                """INSERT INTO memories
                   (id, project_id, session_id, kind, content, subject,
                    confidence, supersedes, obsolete, tags, embedding,
                    version, version_of, simhash,
                    storage_strength, retrieval_strength, access_count, last_accessed,
                    written_by, created_at, updated_at, pinned)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s,
                           %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (new_memory.id, new_memory.project_id, new_memory.session_id,
                 new_memory.kind.value, new_memory.content, new_memory.subject,
                 new_memory.confidence, new_memory.supersedes, new_memory.obsolete,
                 json.dumps(new_memory.tags), embedding,
                 new_memory.version, new_memory.version_of, new_memory.simhash,
                 new_memory.storage_strength, new_memory.retrieval_strength,
                 new_memory.access_count, new_memory.last_accessed,
                 new_memory.written_by, new_memory.created_at, new_memory.updated_at,
                 new_memory.pinned),
            )
            await conn.execute(
                """INSERT INTO memory_entities (memory_id, entity_id, relation)
                   SELECT %s, entity_id, relation FROM memory_entities
                   WHERE memory_id = %s
                   ON CONFLICT DO NOTHING""",
                (new_memory.id, memory_id),
            )
            await conn.commit()

        return new_memory

    async def get_memory_versions(self, memory_id: str) -> list[Memory]:
        """Get the full version chain for a memory."""
        original = await self.get_memory(memory_id)
        if not original:
            return []

        root_id = original.version_of or original.id

        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT * FROM memories
                   WHERE id = %s OR version_of = %s
                   ORDER BY version ASC""",
                (root_id, root_id),
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def mark_obsolete(self, memory_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE memories SET obsolete = TRUE, updated_at = NOW() WHERE id = %s",
                (memory_id,),
            )
            await conn.commit()

    async def hard_delete_memory(self, memory_id: str) -> bool:
        """Permanently delete a memory and its entity links from the database."""
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM memory_entities WHERE memory_id = %s", (memory_id,)
            )
            # The activity feed keeps content previews (writes, recalls, forgets)
            # for days: a memory deleted for good takes its events with it
            # (Fable review 2026-12-20).
            await conn.execute(
                "DELETE FROM activity_events WHERE memory_id = %s", (memory_id,)
            )
            result = await conn.execute(
                "DELETE FROM memories WHERE id = %s", (memory_id,)
            )
            await conn.commit()
            return result.rowcount > 0

    async def purge_obsolete_memories(self, project_id: Optional[str] = None) -> int:
        """Permanently delete the caller's obsolete memories.

        Scoped to the owner: an admin purging their own tenant must not delete
        another tenant's rows, and this is irreversible.
        """
        scope, params = self._project_scope(project_id)
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM memory_entities WHERE memory_id IN "
                f"(SELECT id FROM memories WHERE obsolete = TRUE AND {scope})",
                params,
            )
            # Purged for good: their activity events (with content previews) go too.
            await conn.execute(
                "DELETE FROM activity_events WHERE memory_id IN "
                f"(SELECT id FROM memories WHERE obsolete = TRUE AND {scope})",
                params,
            )
            result = await conn.execute(
                f"DELETE FROM memories WHERE obsolete = TRUE AND {scope}",
                params,
            )
            await conn.commit()
            return result.rowcount

    async def search_semantic(
        self,
        embedding: list[float],
        project_id: Optional[str] = None,
        kind: Optional[str] = None,
        tags: Optional[list[str]] = None,
        limit: int = 20,
    ) -> list[MemoryResult]:
        """Vector similarity search using pgvector."""
        embedding_str = str(embedding)
        conditions = ["NOT obsolete", "embedding IS NOT NULL"]
        params: list = []

        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        if kind:
            conditions.append("kind = %s")
            params.append(kind)
        if tags:
            conditions.append("tags @> %s::jsonb")
            params.append(json.dumps(tags))

        where = " AND ".join(conditions)

        async with self.pool.connection() as conn:
            await conn.execute(f"SET LOCAL hnsw.ef_search = {self.hnsw_ef_search}")
            cur = await conn.execute(
                f"""SELECT *, 1 - (embedding <=> %s::vector) AS score
                    FROM memories
                    WHERE {where}
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s""",
                (embedding_str, *params, embedding_str, limit),
            )
            rows = await cur.fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            score = max(0.0, float(row.get("score", 0.0)))
            results.append(MemoryResult(memory=mem, score=score, source="semantic"))
        return results

    async def find_semantic_duplicates(
        self,
        embedding: list[float],
        project_id: Optional[str] = None,
        threshold: float = 0.92,
        limit: int = 3,
    ) -> list[MemoryResult]:
        """Find non-obsolete memories with cosine similarity >= threshold.

        Used for semantic deduplication — catches same-meaning, different-wording
        duplicates that SimHash misses.
        """
        embedding_str = str(embedding)
        conditions = ["NOT obsolete", "embedding IS NOT NULL"]
        params: list = []

        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)

        where = " AND ".join(conditions)

        async with self.pool.connection() as conn:
            await conn.execute(f"SET LOCAL hnsw.ef_search = {self.hnsw_ef_search}")
            cur = await conn.execute(
                f"""SELECT *, 1 - (embedding <=> %s::vector) AS score
                    FROM memories
                    WHERE {where}
                      AND 1 - (embedding <=> %s::vector) >= %s
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s""",
                (embedding_str, *params, embedding_str, threshold, embedding_str, limit),
            )
            rows = await cur.fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            score = float(row.get("score", 0.0))
            results.append(MemoryResult(memory=mem, score=score, source="semantic_dedup"))
        return results

    async def find_potential_conflicts(
        self,
        embedding: list[float],
        kind: str,
        project_id: Optional[str] = None,
        threshold: float = 0.80,
        limit: int = 3,
    ) -> list[MemoryResult]:
        """Find existing memories of the same kind that may conflict.

        Used for conflict surfacing — when storing a fact or decision,
        finds semantically similar memories of the same kind so the agent
        can decide whether to supersede.
        """
        embedding_str = str(embedding)
        conditions = [
            "NOT obsolete",
            "embedding IS NOT NULL",
            "kind = %s",
        ]
        params: list = [kind]

        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)

        where = " AND ".join(conditions)

        async with self.pool.connection() as conn:
            await conn.execute(f"SET LOCAL hnsw.ef_search = {self.hnsw_ef_search}")
            cur = await conn.execute(
                f"""SELECT *, 1 - (embedding <=> %s::vector) AS score
                    FROM memories
                    WHERE {where}
                      AND 1 - (embedding <=> %s::vector) >= %s
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s""",
                (embedding_str, *params, embedding_str, threshold, embedding_str, limit),
            )
            rows = await cur.fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            score = float(row.get("score", 0.0))
            results.append(MemoryResult(memory=mem, score=score, source="conflict"))
        return results

    async def search_fulltext(
        self,
        query: str,
        project_id: Optional[str] = None,
        kind: Optional[MemoryKind] = None,
        tags: Optional[list[str]] = None,
        limit: int = 20,
    ) -> list[MemoryResult]:
        """Full-text search using tsvector/tsquery with trigram fallback."""
        if not query.strip():
            return []

        conditions = ["NOT obsolete", "content_tsv @@ websearch_to_tsquery('english', %s)"]
        params: list = [query]

        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        if kind:
            conditions.append("kind = %s")
            params.append(kind.value)
        if tags:
            conditions.append("tags @> %s::jsonb")
            params.append(json.dumps(tags))

        where = " AND ".join(conditions)
        # Bind in SQL order: ts_rank (SELECT), WHERE conditions, LIMIT.
        params = [query, *params, limit]

        sql = f"""
            SELECT *, ts_rank(content_tsv, websearch_to_tsquery('english', %s)) AS score
            FROM memories
            WHERE {where}
            ORDER BY score DESC, confidence DESC, created_at DESC
            LIMIT %s
        """

        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            score = float(row.get("score", 0.0))
            results.append(MemoryResult(memory=mem, score=score, source="fulltext"))

        if not results:
            results = await self._search_trigram(query, project_id, kind, tags, limit)

        return results

    async def _search_trigram(
        self,
        query: str,
        project_id: Optional[str] = None,
        kind: Optional[MemoryKind] = None,
        tags: Optional[list[str]] = None,
        limit: int = 20,
    ) -> list[MemoryResult]:
        """Fallback: trigram similarity search for fuzzy matching."""
        conditions = ["NOT obsolete", "similarity(content, %s) > 0.1"]
        params: list = [query]

        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        if kind:
            conditions.append("kind = %s")
            params.append(kind.value)
        if tags:
            conditions.append("tags @> %s::jsonb")
            params.append(json.dumps(tags))

        where = " AND ".join(conditions)

        sql = f"""
            SELECT *, similarity(content, %s) AS score
            FROM memories
            WHERE {where}
            ORDER BY score DESC, confidence DESC, created_at DESC
            LIMIT %s
        """
        all_params = (query, *params, limit)

        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, all_params)
            rows = await cur.fetchall()

        results = []
        for row in rows:
            mem = self._row_to_memory(row)
            score = float(row.get("score", 0.0))
            results.append(MemoryResult(memory=mem, score=score, source="trigram"))
        return results

    async def get_memories_by_kind(
        self,
        kind: MemoryKind,
        project_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[Memory]:
        conditions = ["NOT obsolete", "kind = %s"]
        params: list = [kind.value]
        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        where = " AND ".join(conditions)
        params.append(limit)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC LIMIT %s",
                params,
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def get_memory_count(self, project_id: Optional[str] = None) -> int:
        scope, params = self._project_scope(project_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT COUNT(*) AS cnt FROM memories WHERE NOT obsolete AND {scope}",
                params,
            )
            row = await cur.fetchone()
        return row["cnt"] if row else 0

    async def get_vector_count(self, project_id: Optional[str] = None) -> int:
        scope, params = self._project_scope(project_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories "
                f"WHERE embedding IS NOT NULL AND NOT obsolete AND {scope}",
                params,
            )
            row = await cur.fetchone()
        return row["cnt"] if row else 0

    async def log_access(self, memory_id: str, context: str = "") -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO memory_access (memory_id, context) VALUES (%s, %s)",
                (memory_id, context),
            )
            await conn.commit()

    async def update_decay_on_access(
        self,
        memory_id: str,
        new_storage: float,
        new_retrieval: float,
        new_count: int,
    ) -> None:
        """Update decay fields after a memory is accessed."""
        now = datetime.now(timezone.utc)
        async with self.pool.connection() as conn:
            await conn.execute(
                """UPDATE memories
                   SET storage_strength = %s,
                       retrieval_strength = %s,
                       access_count = %s,
                       last_accessed = %s,
                       updated_at = NOW()
                   WHERE id = %s""",
                (new_storage, new_retrieval, new_count, now, memory_id),
            )
            await conn.commit()

    # ── Deduplication ────────────────────────────────────────────────────

    async def find_similar_by_simhash(
        self,
        simhash: int,
        project_id: Optional[str] = None,
        threshold: int = 3,
    ) -> list[Memory]:
        """Find memories with SimHash within Hamming distance threshold.

        Uses bit_count (PG14+) for efficient Hamming distance calculation.
        Falls back to Python-side check if bit_count is unavailable.
        """
        async with self.pool.connection() as conn:
            try:
                # PostgreSQL 14+ has bit_count
                conditions = [
                    "NOT obsolete",
                    "simhash IS NOT NULL",
                    "bit_count((simhash # %s)::bit(64)) <= %s",
                ]
                params: list = [simhash, threshold]
                _scope_sql, _scope_params = self._project_scope(project_id)
                conditions.append(_scope_sql)
                params.extend(_scope_params)
                where = " AND ".join(conditions)
                cur = await conn.execute(
                    f"SELECT * FROM memories WHERE {where} LIMIT 10",
                    params,
                )
                rows = await cur.fetchall()
            except psycopg.errors.UndefinedFunction:
                await conn.rollback()
                # Fallback: fetch recent memories and filter in Python
                conditions = ["NOT obsolete", "simhash IS NOT NULL"]
                params = []
                _scope_sql, _scope_params = self._project_scope(project_id)
                conditions.append(_scope_sql)
                params.extend(_scope_params)
                where = " AND ".join(conditions)
                cur = await conn.execute(
                    f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC LIMIT 1000",
                    params,
                )
                rows = await cur.fetchall()
                rows = [
                    r for r in rows
                    if bin(r["simhash"] ^ simhash).count("1") <= threshold
                ]

        return [self._row_to_memory(r) for r in rows]

    # ── Memory-Entity Links ──────────────────────────────────────────────

    async def link_memory_to_entities(
        self,
        memory_id: str,
        entity_names: list[str],
        project_id: Optional[str] = None,
        relation: str = "about",
    ) -> int:
        if not entity_names:
            return 0

        # Batch-resolve existing entities. A project sees its own entities
        # plus the owner's global ones; with no project, the owner's global
        # ones alone — never another tenant's.
        gid = await self.ensure_global_project()
        proj_key = project_id or gid
        async with self.pool.connection() as conn:
            if project_id:
                cur = await conn.execute(
                    """SELECT * FROM entities
                       WHERE name = ANY(%s)
                         AND (project_id = %s OR project_id = %s)""",
                    (entity_names, project_id, gid),
                )
            else:
                cur = await conn.execute(
                    "SELECT * FROM entities WHERE name = ANY(%s) AND project_id = %s",
                    (entity_names, gid),
                )
            existing_rows = await cur.fetchall()

        # A project's own entity wins over a global one of the same name.
        existing_by_name: dict = {}
        for r in sorted(existing_rows, key=lambda r: r["project_id"] == proj_key):
            existing_by_name[r["name"]] = self._row_to_entity(r)

        # Create missing entities
        for name in entity_names:
            if name not in existing_by_name:
                ent = await self.track_entity(
                    Entity(name=name, kind=EntityKind.CONCEPT, project_id=project_id)
                )
                existing_by_name[name] = ent

        # Batch-insert links in one connection
        async with self.pool.connection() as conn:
            for name in entity_names:
                ent = existing_by_name[name]
                await conn.execute(
                    """INSERT INTO memory_entities (memory_id, entity_id, relation)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (memory_id, entity_id) DO NOTHING""",
                    (memory_id, ent.id, relation),
                )
            await conn.commit()
        return len(entity_names)

    async def get_entities_for_memory(self, memory_id: str) -> list[Entity]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT e.* FROM entities e
                   JOIN memory_entities me ON me.entity_id = e.id
                   WHERE me.memory_id = %s""",
                (memory_id,),
            )
            rows = await cur.fetchall()
        return [self._row_to_entity(r) for r in rows]

    async def get_entities_for_memories_batch(
        self, memory_ids: list[str]
    ) -> dict[str, list[Entity]]:
        """Batch-fetch entities linked to multiple memories."""
        if not memory_ids:
            return {}
        result: dict[str, list[Entity]] = {mid: [] for mid in memory_ids}
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT me.memory_id, e.* FROM entities e
                   JOIN memory_entities me ON me.entity_id = e.id
                   WHERE me.memory_id = ANY(%s)""",
                (memory_ids,),
            )
            rows = await cur.fetchall()
        for row in rows:
            mid = row["memory_id"]
            if mid in result:
                result[mid].append(self._row_to_entity(row))
        return result

    async def get_memories_for_entity(
        self,
        entity_name: str,
        project_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[str]:
        entity = await self.get_entity(entity_name, project_id)
        if not entity:
            return []
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT me.memory_id FROM memory_entities me
                   JOIN memories m ON m.id = me.memory_id
                   WHERE me.entity_id = %s AND NOT m.obsolete
                   ORDER BY m.created_at DESC
                   LIMIT %s""",
                (entity.id, limit),
            )
            rows = await cur.fetchall()
        return [r["memory_id"] for r in rows]

    # ── Entities (Graph) ─────────────────────────────────────────────────

    async def track_entity(self, entity: Entity) -> Entity:
        # Resolved before the connection is taken: ensure_global_project opens
        # one of its own, and acquiring a second while holding the first
        # exhausts the pool.
        proj_key = entity.project_id or await self.ensure_global_project()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM entities WHERE name = %s AND project_id = %s",
                (entity.name, proj_key),
            )
            existing = await cur.fetchone()

            if existing:
                raw_props = existing["properties"]
                old_props = raw_props if isinstance(raw_props, dict) else json.loads(raw_props or "{}")
                merged_props = {**old_props, **entity.properties}
                await conn.execute(
                    "UPDATE entities SET properties = %s::jsonb, kind = %s WHERE id = %s",
                    (json.dumps(merged_props), entity.kind.value, existing["id"]),
                )
                await conn.commit()
                entity.id = existing["id"]
                entity.properties = merged_props
                return entity

            await conn.execute(
                """INSERT INTO entities (id, name, kind, project_id, properties, created_at)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s)""",
                (entity.id, entity.name, entity.kind.value,
                 proj_key,
                 json.dumps(entity.properties), entity.created_at),
            )
            await conn.commit()
        return entity

    async def get_entity(self, name: str, project_id: Optional[str] = None) -> Optional[Entity]:
        gid = self._global_pid()
        async with self.pool.connection() as conn:
            if project_id:
                # The project's own entity wins over a global one of the same
                # name (both can exist; without ORDER BY the pick was arbitrary).
                cur = await conn.execute(
                    """SELECT * FROM entities
                       WHERE name = %s AND (project_id = %s OR project_id = %s)
                       ORDER BY (project_id = %s) DESC
                       LIMIT 1""",
                    (name, project_id, gid, project_id),
                )
            else:
                cur = await conn.execute(
                    "SELECT * FROM entities WHERE name = %s AND project_id = %s",
                    (name, gid),
                )
            row = await cur.fetchone()
        return self._row_to_entity(row) if row else None

    async def list_entities(
        self,
        project_id: Optional[str] = None,
        kind: Optional[EntityKind] = None,
        limit: int = 200,
        offset: int = 0,
        name_contains: Optional[str] = None,
    ) -> list[Entity]:
        conditions: list[str] = []
        params: list = []
        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        if kind:
            conditions.append("kind = %s")
            params.append(kind.value)
        if name_contains:
            # UI v2 track A: case-insensitive substring; strpos, not ILIKE,
            # so % and _ in the text are matched literally.
            conditions.append("strpos(lower(name), lower(%s)) > 0")
            params.append(name_contains)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.extend([limit, offset])
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM entities {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
                params,
            )
            rows = await cur.fetchall()
        return [self._row_to_entity(r) for r in rows]

    async def count_entities(
        self,
        project_id: Optional[str] = None,
        kind: Optional[EntityKind] = None,
        name_contains: Optional[str] = None,
    ) -> int:
        """Return total count of entities matching filters."""
        conditions: list[str] = []
        params: list = []
        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        if kind:
            conditions.append("kind = %s")
            params.append(kind.value)
        if name_contains:
            conditions.append("strpos(lower(name), lower(%s)) > 0")
            params.append(name_contains)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT COUNT(*) AS cnt FROM entities {where}", params
            )
            row = await cur.fetchone()
        return row["cnt"] if row else 0

    async def delete_entity(self, entity_id: str) -> bool:
        """Delete an entity and its relationships from the graph.

        Also removes memory_entities links. Returns True if entity existed.
        """
        async with self.pool.connection() as conn:
            # Remove memory-entity links
            await conn.execute(
                "DELETE FROM memory_entities WHERE entity_id = %s", (entity_id,)
            )
            # Remove relationships (both directions)
            await conn.execute(
                "DELETE FROM relationships WHERE from_entity = %s OR to_entity = %s",
                (entity_id, entity_id),
            )
            # Remove entity
            result = await conn.execute(
                "DELETE FROM entities WHERE id = %s", (entity_id,)
            )
            await conn.commit()
            return result.rowcount > 0

    # ── Relationships (Graph) ────────────────────────────────────────────

    async def relate(self, rel: Relationship, project_id: Optional[str] = None) -> None:
        """Join two entities. With a project, each name resolves to the
        project's own entity, else the owner's global one, and a missing one
        is made in the project; without, only global entities are used and
        made (the old behaviour, which made global copies of project
        entities when callers could not name the project)."""
        from_ent = await self.get_entity(rel.from_entity, project_id)
        to_ent = await self.get_entity(rel.to_entity, project_id)

        if not from_ent:
            from_ent = await self.track_entity(
                Entity(name=rel.from_entity, kind=EntityKind.CONCEPT, project_id=project_id)
            )
        if not to_ent:
            to_ent = await self.track_entity(
                Entity(name=rel.to_entity, kind=EntityKind.CONCEPT, project_id=project_id)
            )

        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO relationships (from_entity, to_entity, relation, properties)
                   VALUES (%s, %s, %s, %s::jsonb)
                   ON CONFLICT (from_entity, to_entity, relation) DO NOTHING""",
                (from_ent.id, to_ent.id, rel.relation, json.dumps(rel.properties)),
            )
            await conn.commit()

    async def explore(
        self,
        entity_name: str,
        depth: int = 2,
        direction: str = "both",
        project_id: Optional[str] = None,
    ) -> list[EntityResult]:
        depth = min(max(depth, 1), 5)
        entity = await self.get_entity(entity_name, project_id)
        if not entity:
            return []

        if direction == "outgoing":
            edge_join = "r.from_entity = g.entity_id"
            next_entity = "r.to_entity"
        elif direction == "incoming":
            edge_join = "r.to_entity = g.entity_id"
            next_entity = "r.from_entity"
        else:
            edge_join = "(r.from_entity = g.entity_id OR r.to_entity = g.entity_id)"
            next_entity = "CASE WHEN r.from_entity = g.entity_id THEN r.to_entity ELSE r.from_entity END"

        sql = f"""
            WITH RECURSIVE graph AS (
                SELECT %s::text AS entity_id, 0 AS depth
                UNION
                SELECT {next_entity}, g.depth + 1
                FROM graph g
                JOIN relationships r ON {edge_join}
                WHERE g.depth < %s
            )
            SELECT DISTINCT e.*
            FROM graph g
            JOIN entities e ON e.id = g.entity_id
            WHERE e.id != %s
        """

        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, (entity.id, depth, entity.id))
            rows = await cur.fetchall()

        if not rows:
            return []

        entity_ids = [row["id"] for row in rows]
        rels_by_entity = await self.get_relationships_batch(entity_ids)

        results: list[EntityResult] = []
        for row in rows:
            ent = self._row_to_entity(row)
            results.append(EntityResult(entity=ent, relationships=rels_by_entity.get(ent.id, [])))

        return results

    async def _get_relationships_for(self, entity_id: str) -> list[Relationship]:
        result = await self.get_relationships_batch([entity_id])
        return result.get(entity_id, [])

    async def get_relationships_batch(
        self, entity_ids: list[str]
    ) -> dict[str, list[Relationship]]:
        """Batch-fetch outgoing relationships for multiple entities."""
        if not entity_ids:
            return {}
        result: dict[str, list[Relationship]] = {eid: [] for eid in entity_ids}
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT r.from_entity, r.relation, e.name AS to_name, r.properties
                   FROM relationships r
                   JOIN entities e ON e.id = r.to_entity
                   WHERE r.from_entity = ANY(%s)""",
                (entity_ids,),
            )
            rows = await cur.fetchall()
        for row in rows:
            props = row["properties"] if isinstance(row["properties"], dict) else {}
            rel = Relationship(
                from_entity=row["from_entity"],
                to_entity=row["to_name"],
                relation=row["relation"],
                properties=props,
            )
            if row["from_entity"] in result:
                result[row["from_entity"]].append(rel)
        return result

    # ── API Key Management ───────────────────────────────────────────────

    @staticmethod
    def hash_key(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode()).hexdigest()

    async def create_api_key(
        self,
        name: str,
        role: str = "agent",
        projects: Optional[list[str]] = None,
        expires_in_days: Optional[int] = None,
        owner_id: Optional[str] = None,
    ) -> str:
        """Create a new API key. Returns the raw key (only shown once).

        The key belongs to ``owner_id``, and every project name it later
        resolves is looked up inside that owner. Key *names* stay globally
        unique so admin operations that take a name are unambiguous.
        """
        import uuid
        owner_id = owner_id or current_owner()
        raw_key = f"engram_{secrets.token_urlsafe(32)}"
        key_hash = self.hash_key(raw_key)
        key_prefix = raw_key[:12]
        key_id = str(uuid.uuid4())

        project_list = ["*"] if role == "admin" else (projects or [])

        expires_at = None
        if expires_in_days:
            expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days)

        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO api_keys (id, key_hash, key_prefix, name, role,
                                        projects, expires_at, owner_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (key_id, key_hash, key_prefix, name, role, project_list,
                 expires_at, owner_id),
            )
            await conn.commit()

        logger.info(
            f"Created API key: name={name}, role={role}, "
            f"prefix={key_prefix}, owner={owner_id}"
        )
        return raw_key

    async def validate_api_key(self, raw_key: str) -> Optional[dict]:
        key_hash = self.hash_key(raw_key)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE api_keys SET last_used = NOW()
                   WHERE key_hash = %s
                     AND revoked_at IS NULL
                     AND (expires_at IS NULL OR expires_at > NOW())
                   RETURNING id, name, role, projects, owner_id, group_id""",
                (key_hash,),
            )
            row = await cur.fetchone()
            await conn.commit()
            group = None
            if row and row.get("group_id"):
                cur = await conn.execute(
                    "SELECT id, name, projects FROM key_groups WHERE id = %s",
                    (row["group_id"],),
                )
                group = await cur.fetchone()

        if not row:
            return None

        projects = list(row["projects"] or [])
        if group:
            # Union: the group's grant, then anything granted to the key alone.
            projects = list(group["projects"] or []) + [
                p for p in projects if p not in set(group["projects"] or [])]
        return {
            "id": row["id"],
            "name": row["name"],
            "role": row["role"],
            "projects": projects,
            "owner_id": row.get("owner_id") or DEFAULT_OWNER_ID,
            "group_id": group["id"] if group else None,
            "group_name": group["name"] if group else None,
        }

    async def list_api_keys(self, owner_id: Optional[str] = None) -> list[dict]:
        """List the served owner's API keys, or ``ALL_OWNERS`` for every one."""
        owner_id = owner_id or current_owner()
        async with self.pool.connection() as conn:
            sql = """SELECT id, key_prefix, name, role, projects, owner_id, group_id,
                            created_at, expires_at, revoked_at, last_used, runs_on
                     FROM api_keys"""
            if owner_id == ALL_OWNERS:
                cur = await conn.execute(sql + " ORDER BY created_at DESC")
            else:
                cur = await conn.execute(
                    sql + " WHERE owner_id = %s ORDER BY created_at DESC",
                    (owner_id,),
                )
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _key_owner_clause(owner_id: Optional[str]) -> tuple[str, list]:
        """Keys are changed only inside the served owner (Fable review
        2026-12-20: by name alone, one owner's admin could cycle another
        owner's key). ``ALL_OWNERS`` is for the operator's own CLI."""
        if owner_id == ALL_OWNERS:
            return "", []
        return " AND owner_id = %s", [owner_id or current_owner()]

    async def revoke_api_key(self, name: str, owner_id: Optional[str] = None) -> bool:
        own, own_p = self._key_owner_clause(owner_id)
        async with self.pool.connection() as conn:
            result = await conn.execute(
                "UPDATE api_keys SET revoked_at = NOW() WHERE name = %s AND revoked_at IS NULL" + own,
                (name, *own_p),
            )
            await conn.commit()
            return result.rowcount > 0

    async def cycle_api_key(self, name: str, owner_id: Optional[str] = None) -> Optional[str]:
        """Rotate an API key: revoke the old, create a new one with same name/role/projects.

        Returns the new raw key, or None if the key wasn't found.
        """
        # Read current key metadata
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, role, projects, owner_id, group_id, runs_on FROM api_keys "
                "WHERE name = %s AND revoked_at IS NULL" + self._key_owner_clause(owner_id)[0],
                (name, *self._key_owner_clause(owner_id)[1]),
            )
            row = await cur.fetchone()
            if row:
                # UI v2: the new row keeps the old one's aliases (they
                # cascade away with the old row's id) and its runs-on note.
                cur = await conn.execute(
                    "SELECT owner_id, alias FROM key_aliases WHERE key_id = %s", (row["id"],))
                aliases = [dict(a) for a in await cur.fetchall()]
        if not row:
            return None

        role, projects = row["role"], row["projects"]
        owner_id = row.get("owner_id") or DEFAULT_OWNER_ID
        # Hard-delete the old key so the UNIQUE(name) constraint allows re-creation.
        # (revoke_api_key only sets revoked_at, leaving the row with the same name.)
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM api_keys WHERE name = %s AND owner_id = %s",
                               (name, owner_id))
            await conn.commit()
        raw = await self.create_api_key(
            name=name, role=role, projects=projects, owner_id=owner_id
        )
        if row.get("group_id"):
            # The new row keeps the old one's group, so a cycled key keeps
            # its shared grant and hand-off bucket.
            async with self.pool.connection() as conn:
                await conn.execute(
                    "UPDATE api_keys SET group_id = %s WHERE name = %s AND owner_id = %s",
                    (row["group_id"], name, owner_id),
                )
                await conn.commit()
        if aliases or row.get("runs_on"):
            async with self.pool.connection() as conn:
                cur = await conn.execute(
                    "UPDATE api_keys SET runs_on = %s WHERE name = %s AND revoked_at IS NULL "
                    "AND owner_id = %s RETURNING id", (row.get("runs_on"), name, owner_id))
                new = await cur.fetchone()
                for a in aliases:
                    await conn.execute(
                        "INSERT INTO key_aliases (owner_id, alias, key_id) VALUES (%s, %s, %s) "
                        "ON CONFLICT (owner_id, alias) DO NOTHING",
                        (a["owner_id"], a["alias"], new["id"]))
                await conn.commit()
        return raw

    # ── Key groups ───────────────────────────────────────────────────────

    async def create_key_group(self, name: str, projects: list[str],
                               owner_id: Optional[str] = None) -> dict:
        import uuid
        gid = str(uuid.uuid4())
        owner_id = owner_id or current_owner()
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO key_groups (id, name, owner_id, projects) VALUES (%s, %s, %s, %s)",
                (gid, name, owner_id, list(dict.fromkeys(projects))),
            )
            await conn.commit()
        return {"id": gid, "name": name, "projects": list(dict.fromkeys(projects))}

    async def list_key_groups(self) -> list[dict]:
        """The served owner's groups (UI v2: scoped to the owner, as the
        review of 2026-12-18 asked)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT g.id, g.name, cardinality(g.projects) AS project_count,
                          COALESCE(array_agg(k.name ORDER BY k.name)
                                   FILTER (WHERE k.name IS NOT NULL), '{}') AS members
                   FROM key_groups g
                   LEFT JOIN api_keys k ON k.group_id = g.id AND k.revoked_at IS NULL
                   WHERE g.owner_id = %s
                   GROUP BY g.id ORDER BY g.name""",
                (current_owner(),),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def list_key_group_projects(self) -> list[dict]:
        """Each of the served owner's groups with its own project list
        (``[{name, projects}]``). For the admin UI's Projects page."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT name, projects FROM key_groups WHERE owner_id = %s ORDER BY name",
                (current_owner(),),
            )
            return [{"name": r["name"], "projects": list(r["projects"] or [])}
                    for r in await cur.fetchall()]

    async def set_api_key_group(self, key_name: str, group_name: Optional[str]) -> bool:
        """Put a key in a group (or take it out with None). Both the key and
        the group must belong to the served owner (UI v2 owner check)."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            if group_name is None:
                cur = await conn.execute(
                    "UPDATE api_keys SET group_id = NULL WHERE name = %s AND owner_id = %s",
                    (key_name, owner))
            else:
                # Share-lock the group row first: a delete holds it FOR UPDATE,
                # so this waits for the delete and then finds no group, instead
                # of pointing the key at a group that is gone (Fable review).
                await conn.execute(
                    "SELECT id FROM key_groups WHERE name = %s AND owner_id = %s FOR SHARE",
                    (group_name, owner))
                cur = await conn.execute(
                    """UPDATE api_keys SET group_id = (
                           SELECT id FROM key_groups WHERE name = %s AND owner_id = %s)
                       WHERE name = %s AND owner_id = %s
                         AND EXISTS (SELECT 1 FROM key_groups WHERE name = %s AND owner_id = %s)""",
                    (group_name, owner, key_name, owner, group_name, owner))
            await conn.commit()
            return cur.rowcount > 0

    async def add_project_to_group(self, group_id: str, project_name: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE key_groups SET projects = array_append(projects, %s) "
                "WHERE id = %s AND NOT (%s = ANY(projects))",
                (project_name, group_id, project_name),
            )
            await conn.commit()

    async def group_members(self, group_id: str) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT name, last_used FROM api_keys
                   WHERE group_id = %s AND revoked_at IS NULL ORDER BY name""",
                (group_id,),
            )
            return [dict(r) for r in await cur.fetchall()]

    # ── UI v2: agents and admin ──────────────────────────────────────────
    # Group editing, key aliases, "runs on" and the owner summary for the
    # admin UI. Every method here acts only inside the served owner
    # (current_owner()); a name of another owner reads as not found.

    async def get_key_group(self, name: str) -> Optional[dict]:
        """One of the served owner's groups: id, name, projects, live
        members and revoked members (names)."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, name, projects, created_at FROM key_groups "
                "WHERE name = %s AND owner_id = %s", (name, owner))
            g = await cur.fetchone()
            if not g:
                return None
            cur = await conn.execute(
                "SELECT name, revoked_at FROM api_keys WHERE group_id = %s ORDER BY name",
                (g["id"],))
            keys = await cur.fetchall()
        return {"id": g["id"], "name": g["name"], "projects": list(g["projects"] or []),
                "created_at": g["created_at"],
                "members": [k["name"] for k in keys if not k["revoked_at"]],
                "revoked_members": [k["name"] for k in keys if k["revoked_at"]]}

    async def edit_key_group_projects(
        self, name: str, *, replace: Optional[list[str]] = None,
        add: Optional[list[str]] = None, remove: Optional[list[str]] = None,
    ) -> Optional[list[str]]:
        """Replace a group's project list, or add to and remove from it, in
        one locked step. Returns the new list, or None if the served owner
        has no group of that name. Order is kept; duplicates are dropped."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, projects FROM key_groups WHERE name = %s AND owner_id = %s FOR UPDATE",
                (name, owner))
            g = await cur.fetchone()
            if not g:
                await conn.rollback()
                return None
            projects = list(replace) if replace is not None else list(g["projects"] or [])
            projects += list(add or [])
            gone = set(remove or [])
            projects = [p for p in dict.fromkeys(projects) if p not in gone]
            await conn.execute("UPDATE key_groups SET projects = %s WHERE id = %s",
                               (projects, g["id"]))
            await conn.commit()
        logger.info(f"Key group '{name}' projects now {projects}")
        return projects

    async def rename_key_group(self, name: str, new_name: str) -> Optional[bool]:
        """Rename one of the served owner's groups. None: no such group;
        False: the new name is taken (group names are unique installation-
        wide, so the taken name may be another owner's: not said which)."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM key_groups WHERE name = %s AND owner_id = %s", (name, owner))
            g = await cur.fetchone()
            if not g:
                return None
            try:
                await conn.execute("UPDATE key_groups SET name = %s WHERE id = %s",
                                   (new_name, g["id"]))
                await conn.commit()
            except psycopg.errors.UniqueViolation:
                await conn.rollback()
                return False
        logger.info(f"Key group '{name}' renamed to '{new_name}'")
        return True

    async def delete_key_group(self, name: str, force: bool = False) -> Optional[dict]:
        """Delete one of the served owner's groups if no live key is in it,
        or with ``force`` take every key out of it first, in the same
        transaction (Fable review 2026-12-20: one request per key left half a
        delete behind when a later step failed).

        Returns None if there is no such group, ``{"deleted": False,
        "members": [...]}`` when live keys are still in it (nothing changed),
        else ``{"deleted": True, "revoked_members": [...]}``: revoked keys
        that still pointed at it are taken out first."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM key_groups WHERE name = %s AND owner_id = %s FOR UPDATE",
                (name, owner))
            g = await cur.fetchone()
            if not g:
                await conn.rollback()
                return None
            cur = await conn.execute(
                "SELECT name, revoked_at FROM api_keys WHERE group_id = %s ORDER BY name FOR UPDATE",
                (g["id"],))
            keys = await cur.fetchall()
            live = [k["name"] for k in keys if not k["revoked_at"]]
            if live and not force:
                await conn.rollback()
                return {"deleted": False, "members": live}
            await conn.execute("UPDATE api_keys SET group_id = NULL WHERE group_id = %s", (g["id"],))
            await conn.execute("DELETE FROM key_groups WHERE id = %s", (g["id"],))
            await conn.commit()
        logger.info(f"Key group '{name}' deleted" + (f", taking out {live}" if live else ""))
        return {"deleted": True, "revoked_members": [k["name"] for k in keys if k["revoked_at"]],
                "members_taken_out": live}

    async def set_api_key_runs_on(self, name: str, runs_on: Optional[str]) -> bool:
        """Set (or clear with None) the admin's "runs on" note of a live key
        of the served owner."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE api_keys SET runs_on = %s "
                "WHERE name = %s AND owner_id = %s AND revoked_at IS NULL",
                (runs_on, name, current_owner()))
            await conn.commit()
            return cur.rowcount > 0

    async def list_key_aliases(self) -> list[dict]:
        """The served owner's aliases: ``[{alias, key, last_used, revoked_at}]``."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT a.alias, k.name AS key, k.last_used, k.revoked_at, a.created_at
                   FROM key_aliases a JOIN api_keys k ON k.id = a.key_id
                   WHERE a.owner_id = %s AND k.owner_id = %s ORDER BY a.alias""",
                (current_owner(), current_owner()))
            return [dict(r) for r in await cur.fetchall()]

    async def set_key_alias(self, alias: str, key_name: str) -> Optional[dict]:
        """Point ``alias`` at a live key of the served owner (made or moved).
        None if the owner has no live key of that name."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM api_keys WHERE name = %s AND owner_id = %s AND revoked_at IS NULL",
                (key_name, owner))
            k = await cur.fetchone()
            if not k:
                return None
            await conn.execute(
                """INSERT INTO key_aliases (owner_id, alias, key_id) VALUES (%s, %s, %s)
                   ON CONFLICT (owner_id, alias) DO UPDATE SET key_id = EXCLUDED.key_id""",
                (owner, alias, k["id"]))
            await conn.commit()
        return {"alias": alias, "key": key_name}

    async def delete_key_alias(self, alias: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM key_aliases WHERE owner_id = %s AND alias = %s",
                (current_owner(), alias))
            await conn.commit()
            return cur.rowcount > 0

    async def owner_summary(self) -> dict:
        """The served owner only: id, name, when made, and counts. Never
        another owner's row, nor how many owners there are."""
        owner = current_owner()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"""SELECT %(o)s AS id,
                      (SELECT name FROM owners WHERE id = %(o)s) AS name,
                      (SELECT created_at FROM owners WHERE id = %(o)s) AS created_at,
                      (SELECT COUNT(*) FROM projects p WHERE p.owner_id = %(o)s
                         AND p.name <> '{GLOBAL_PROJECT_NAME}') AS projects,
                      (SELECT COUNT(*) FROM api_keys k WHERE k.owner_id = %(o)s) AS keys,
                      (SELECT COUNT(*) FROM api_keys k WHERE k.owner_id = %(o)s
                         AND k.revoked_at IS NULL) AS live_keys,
                      (SELECT COUNT(*) FROM key_groups g WHERE g.owner_id = %(o)s) AS groups,
                      (SELECT COUNT(*) FROM memories m JOIN projects p ON p.id = m.project_id
                         WHERE p.owner_id = %(o)s AND NOT m.obsolete) AS memories""",
                {"o": owner})
            row = await cur.fetchone()
        # name is None when the owner id on the keys has no owners row: shown
        # as unknown, never invented.
        return dict(row)

    # ── end UI v2: agents and admin ──────────────────────────────────────

    async def add_project_to_api_key(self, key_id: str, project_name: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE api_keys SET projects = array_append(projects, %s) "
                "WHERE id = %s AND NOT (%s = ANY(projects))",
                (project_name, key_id, project_name),
            )
            await conn.commit()

    async def update_api_key(
        self,
        name: str,
        role: Optional[str] = None,
        projects: Optional[list[str]] = None,
        owner_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Update an API key's role and/or project scope (inside the owner)."""
        own, own_p = self._key_owner_clause(owner_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, name, role, projects FROM api_keys WHERE name = %s AND revoked_at IS NULL" + own,
                (name, *own_p),
            )
            row = await cur.fetchone()
            if not row:
                return None
            new_role = role if role is not None else row["role"]
            new_projects = projects if projects is not None else row["projects"]
            # Admin keys always get wildcard
            if new_role == "admin":
                new_projects = ["*"]
            elif row["role"] == "admin":
                # Demotion. The wildcard was granted by the admin role, so it
                # goes with it — otherwise the key keeps admin's reach under an
                # agent's label, and nothing in the API would show it.
                new_projects = [p for p in new_projects if p != "*"]
            await conn.execute(
                "UPDATE api_keys SET role = %s, projects = %s WHERE id = %s",
                (new_role, new_projects, row["id"]),
            )
            await conn.commit()
        logger.info(f"Updated API key: name={name}, role={new_role}, projects={new_projects}")
        return {"name": name, "role": new_role, "projects": new_projects}

    # ── Backup ───────────────────────────────────────────────────────────

    async def get_recent_memories(
        self,
        project_id: Optional[str] = None,
        kind: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        tags: Optional[list[str]] = None,
        pinned: Optional[bool] = None,
    ) -> list[Memory]:
        """Get recent memories newest-first, with optional filters.

        Args:
            project_id: filter by project
            kind: filter by memory kind
            since: ISO timestamp — only return memories created after this
            tags: only memories carrying every one of these tags
            limit: max rows
            offset: pagination offset
        """
        conditions = ["NOT obsolete"]
        params: list = []
        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        if kind:
            conditions.append("kind = %s")
            params.append(kind)
        if since:
            conditions.append("created_at > %s")
            params.append(since)
        if tags:
            conditions.append("tags @> %s::jsonb")
            params.append(json.dumps(tags))
        if pinned is not None:  # UI v2 track A
            conditions.append("pinned = %s")
            params.append(pinned)
        where = " AND ".join(conditions)
        params.extend([limit, offset])
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
                params,
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def get_all_memories(
        self,
        project_id: Optional[str] = None,
        include_obsolete: bool = False,
        limit: int = 10000,
    ) -> list[Memory]:
        """Get all memories, for backup/export."""
        conditions = []
        params: list = []
        if not include_obsolete:
            conditions.append("NOT obsolete")
        _scope_sql, _scope_params = self._project_scope(project_id)
        conditions.append(_scope_sql)
        params.extend(_scope_params)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT * FROM memories {where} ORDER BY created_at ASC LIMIT %s",
                params,
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def get_graph_data(
        self,
        project_name: Optional[str] = None,
        limit_nodes: int = 300,
    ) -> dict:
        """Return entity graph data (nodes + edges) for visualization.

        Two modes:
          - Entity graph: entities as nodes, relationships as edges
          - Similarity clusters: if requested, compute cosine-sim between memory embeddings
        """
        async with self.pool.connection() as conn:
            # ── Nodes: entities ──
            if project_name:
                proj = await self.get_project(project_name)
                if not proj:
                    return {"nodes": [], "edges": [], "stats": {}}
                cur = await conn.execute(
                    """SELECT id, name, kind, project_id, properties, created_at
                       FROM entities WHERE project_id = %s
                       ORDER BY created_at DESC LIMIT %s""",
                    (proj.id, limit_nodes),
                )
            else:
                cur = await conn.execute(
                    """SELECT id, name, kind, project_id, properties, created_at
                       FROM entities
                       ORDER BY created_at DESC LIMIT %s""",
                    (limit_nodes,),
                )
            entity_rows = await cur.fetchall()
            id_set = {r["id"] for r in entity_rows}

            # Build node list
            nodes = []
            for r in entity_rows:
                nodes.append({
                    "id": r["id"],
                    "name": r["name"],
                    "kind": r["kind"],
                    "project_id": r["project_id"],
                    "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                })

            # ── Edges: relationships between visible entities ──
            id_list: list = []
            if id_set:
                id_list = list(id_set)
                cur = await conn.execute(
                    """SELECT r.from_entity, r.to_entity, r.relation,
                              e1.name AS from_name, e2.name AS to_name
                       FROM relationships r
                       JOIN entities e1 ON r.from_entity = e1.id
                       JOIN entities e2 ON r.to_entity = e2.id
                       WHERE r.from_entity = ANY(%s) AND r.to_entity = ANY(%s)""",
                    (id_list, id_list),
                )
                edge_rows = await cur.fetchall()
            else:
                edge_rows = []

            edges = [
                {
                    "source": r["from_entity"],
                    "target": r["to_entity"],
                    "relation": r["relation"],
                    "source_name": r["from_name"],
                    "target_name": r["to_name"],
                }
                for r in edge_rows
            ]

            # ── Weights: count relationships per entity ──
            degree_map: dict[str, int] = {}
            for e in edges:
                degree_map[e["source"]] = degree_map.get(e["source"], 0) + 1
                degree_map[e["target"]] = degree_map.get(e["target"], 0) + 1
            for n in nodes:
                n["weight"] = degree_map.get(n["id"], 0)

            # ── Heat data: aggregate access stats from linked memories ──
            if id_list:
                cur = await conn.execute(
                    """SELECT mel.entity_id,
                              MAX(m.last_accessed) AS last_accessed,
                              SUM(COALESCE(m.access_count, 0)) AS access_count
                       FROM memory_entities mel
                       JOIN memories m ON mel.memory_id = m.id
                       WHERE mel.entity_id = ANY(%s)
                       GROUP BY mel.entity_id""",
                    (id_list,),
                )
                heat_rows = await cur.fetchall()
                heat_map = {
                    r["entity_id"]: {
                        "last_accessed": r["last_accessed"].isoformat()
                        if r["last_accessed"]
                        else None,
                        "access_count": int(r["access_count"] or 0),
                    }
                    for r in heat_rows
                }
            else:
                heat_map = {}
            for n in nodes:
                h = heat_map.get(n["id"], {})
                n["last_accessed"] = h.get("last_accessed")
                n["access_count"] = h.get("access_count", 0)

            # ── Stats ──
            kind_counts: dict[str, int] = {}
            for n in nodes:
                kind_counts[n["kind"]] = kind_counts.get(n["kind"], 0) + 1
            relation_counts: dict[str, int] = {}
            for e in edges:
                relation_counts[e["relation"]] = relation_counts.get(e["relation"], 0) + 1

            return {
                "nodes": nodes,
                "edges": edges,
                "stats": {
                    "total_nodes": len(nodes),
                    "total_edges": len(edges),
                    "kinds": kind_counts,
                    "relations": relation_counts,
                },
            }

    async def get_similarity_graph(
        self,
        project_name: Optional[str] = None,
        limit: int = 100,
        threshold: float = 0.75,
    ) -> dict:
        """Build a similarity graph from memory embeddings using cosine distance."""
        async with self.pool.connection() as conn:
            conditions = ["NOT obsolete", "embedding IS NOT NULL"]
            params: list = []
            if project_name:
                proj = await self.get_project(project_name)
                if not proj:
                    return {"nodes": [], "edges": [], "stats": {}}
                conditions.append("project_id = %s")
                params.append(proj.id)
            where = " AND ".join(conditions)
            params.append(limit)

            cur = await conn.execute(
                f"""SELECT id, kind, subject, content,
                       last_accessed, access_count, created_at
                    FROM memories
                    WHERE {where}
                    ORDER BY created_at DESC LIMIT %s""",
                params,
            )
            rows = await cur.fetchall()

            if len(rows) < 2:
                return {"nodes": [], "edges": [], "stats": {}}

            # Build nodes
            nodes = []
            for r in rows:
                nodes.append({
                    "id": r["id"],
                    "name": r["subject"] or r["id"][:12],
                    "kind": r["kind"],
                    "last_accessed": r["last_accessed"].isoformat() if r.get("last_accessed") else None,
                    "access_count": r["access_count"] or 0,
                    "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                    "content_preview": (r["content"] or "")[:80],
                })

            # Compute pairwise cosine similarity using pgvector
            # Use a self-join on the memory IDs — cosine distance stays in PostgreSQL
            id_list = [r["id"] for r in rows]
            cur = await conn.execute(
                """SELECT a.id AS id_a, b.id AS id_b,
                          (1 - (a.embedding <=> b.embedding))::double precision AS similarity
                   FROM memories a, memories b
                   WHERE a.id = ANY(%s) AND b.id = ANY(%s)
                     AND a.id < b.id
                     AND (1 - (a.embedding <=> b.embedding))::double precision > %s
                   ORDER BY similarity DESC
                   LIMIT 1000""",
                (id_list, id_list, threshold),
            )
            sim_rows = await cur.fetchall()

            edges = [
                {
                    "source": r["id_a"],
                    "target": r["id_b"],
                    "relation": "similar",
                    "similarity": round(float(r["similarity"]), 3),
                }
                for r in sim_rows
            ]

            return {
                "nodes": nodes,
                "edges": edges,
                "stats": {
                    "total_nodes": len(nodes),
                    "total_edges": len(edges),
                    "threshold": threshold,
                },
            }

    async def get_detailed_stats(self) -> dict:
        """Detailed statistics for the dashboard (single-query counts)."""
        # Scoped to the owner being served — the dashboard reports what this
        # tenant has, not what the installation has. __global__ is excluded
        # from the project count for the same reason list_projects hides it.
        owner = current_owner()
        scope, scope_params = self._project_scope(None, owner_id=owner)
        async with self.pool.connection() as conn:
            # Consolidate 7 separate COUNTs into one query
            cur = await conn.execute(f"""
                SELECT
                    (SELECT COUNT(*) FROM memories WHERE NOT obsolete AND {scope}) AS total_memories,
                    (SELECT COUNT(*) FROM memories WHERE NOT obsolete AND embedding IS NOT NULL AND {scope}) AS total_vectors,
                    (SELECT COUNT(*) FROM entities WHERE {scope}) AS total_entities,
                    (SELECT COUNT(*) FROM projects
                      WHERE owner_id = %s AND name <> '{GLOBAL_PROJECT_NAME}') AS total_projects,
                    (SELECT COUNT(*) FROM sessions WHERE {scope}) AS total_sessions,
                    (SELECT COUNT(*) FROM api_keys
                      WHERE revoked_at IS NULL AND owner_id = %s) AS active_api_keys,
                    (SELECT COUNT(*) FROM memories WHERE obsolete AND {scope}) AS obsolete_memories
            """, [*scope_params, *scope_params, *scope_params, owner,
                  *scope_params, owner, *scope_params])
            counts = await cur.fetchone()
            stats = {
                "total_memories": counts["total_memories"],
                "total_vectors": counts["total_vectors"],
                "total_entities": counts["total_entities"],
                "total_projects": counts["total_projects"],
                "total_sessions": counts["total_sessions"],
                "active_api_keys": counts["active_api_keys"],
                "obsolete_memories": counts["obsolete_memories"],
            }

            # Memories by kind
            cur = await conn.execute(
                """SELECT kind, COUNT(*) AS cnt FROM memories
                   WHERE NOT obsolete GROUP BY kind ORDER BY cnt DESC"""
            )
            stats["memories_by_kind"] = {r["kind"]: r["cnt"] for r in await cur.fetchall()}

            # Memories by project
            cur = await conn.execute(
                """SELECT p.name, COUNT(m.id) AS cnt
                   FROM memories m
                   JOIN projects p ON p.id = m.project_id
                   WHERE NOT m.obsolete
                   GROUP BY p.name ORDER BY cnt DESC"""
            )
            stats["by_project"] = {r["name"]: r["cnt"] for r in await cur.fetchall()}

            # Recent activity (last 7 days)
            cur = await conn.execute(
                """SELECT DATE(created_at) AS day, COUNT(*) AS cnt
                   FROM memories
                   WHERE created_at > NOW() - INTERVAL '7 days' AND NOT obsolete
                   GROUP BY DATE(created_at) ORDER BY day"""
            )
            stats["recent_activity"] = [
                {"day": str(r["day"]), "count": r["cnt"]}
                for r in await cur.fetchall()
            ]

            # Recent sessions (last 50)
            cur = await conn.execute(
                """SELECT s.*, p.name AS project_name
                   FROM sessions s
                   LEFT JOIN projects p ON p.id = s.project_id
                   ORDER BY s.started_at DESC LIMIT 50"""
            )
            stats["recent_sessions"] = [
                {
                    "id": r["id"],
                    "task": r["task"],
                    "project_id": r["project_id"],
                    "project_name": r.get("project_name"),
                    "started_at": r["started_at"].isoformat() if r["started_at"] else None,
                    "ended_at": r["ended_at"].isoformat() if r.get("ended_at") else None,
                    "summary": r.get("summary"),
                    "handoff": r.get("handoff"),
                }
                for r in await cur.fetchall()
            ]

        return stats

    # ── Re-embed support ─────────────────────────────────────────────────

    async def alter_embedding_dimension(self, new_dim: int) -> None:
        """Drop HNSW index, null out embeddings, alter column to new dimension.

        Call this before re-embedding when the model dimension changes.
        """
        async with self.pool.connection() as conn:
            await conn.execute("DROP INDEX IF EXISTS idx_memories_embedding_hnsw")
            await conn.execute("UPDATE memories SET embedding = NULL")
            await conn.execute(
                f"ALTER TABLE memories ALTER COLUMN embedding TYPE vector({new_dim})"
            )
            await conn.commit()
        logger.info(f"Embedding column altered to vector({new_dim})")

    async def update_embedding(self, memory_id: str, embedding: list[float]) -> None:
        """Update the embedding vector for a single memory."""
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE memories SET embedding = %s WHERE id = %s",
                (str(embedding), memory_id),
            )
            await conn.commit()

    async def rebuild_hnsw_index(self) -> None:
        """Rebuild the HNSW index on the embedding column."""
        async with self.pool.connection() as conn:
            await conn.execute("DROP INDEX IF EXISTS idx_memories_embedding_hnsw")
            await conn.execute(
                "CREATE INDEX idx_memories_embedding_hnsw "
                "ON memories USING hnsw (embedding vector_cosine_ops) "
                "WITH (m = 32, ef_construction = 200)"
            )
            await conn.commit()
        logger.info("HNSW index rebuilt")

    async def get_memories_needing_embedding(self, limit: int = 10000) -> list[Memory]:
        """Get non-obsolete memories that have no embedding (for re-embed)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM memories WHERE NOT obsolete AND embedding IS NULL "
                "ORDER BY created_at ASC LIMIT %s",
                (limit,),
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    # ── Reflection helpers ───────────────────────────────────────────────

    async def get_memories_for_gc(
        self,
        min_age_days: float = 7.0,
        limit: int = 5000,
    ) -> list[Memory]:
        """Get active memories old enough to be candidates for GC."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT * FROM memories
                   WHERE NOT obsolete
                     AND created_at < NOW() - (%s || ' days')::interval
                   ORDER BY access_count ASC, created_at ASC
                   LIMIT %s""",
                (str(min_age_days), limit),
            )
            rows = await cur.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def find_similar_clusters(
        self,
        project_id: Optional[str],
        similarity_threshold: float = 0.88,
        min_cluster_size: int = 3,
        limit: int = 10,
    ) -> list[list[Memory]]:
        """Find clusters of semantically similar memories within a project.

        Uses pgvector cosine similarity to find groups of memories that are
        very similar to each other.  Returns up to `limit` clusters, each
        containing at least `min_cluster_size` memories.

        Algorithm:
            1. Fetch up to 2000 candidate memories ordered by created_at ASC.
            2. For each candidate ("pivot"), use the HNSW index to find its
               nearest neighbours above `similarity_threshold`.
            3. If a pivot yields >= `min_cluster_size - 1` unused neighbours,
               form a cluster and mark all member IDs as used.
            4. Early termination: if 50 consecutive pivots fail to form a
               cluster, stop — the remaining candidates (ordered by age) are
               unlikely to cluster either, since newer memories tend to be
               more redundant.  This keeps the cost linear in practice even
               with 2000 candidates.

        Optimisation: uses a single DB connection for all KNN probes instead
        of opening a new connection per pivot.
        """
        _scope, proj_param = self._project_scope(project_id)
        proj_filter = f"AND {_scope}"
        proj_filter_q = f"AND {self._project_scope(project_id, column='m.project_id')[0]}"

        async with self.pool.connection() as conn:
            # Get candidate memories with embeddings
            cur = await conn.execute(
                f"""SELECT id, content, kind, subject, confidence, tags,
                       storage_strength, retrieval_strength, access_count,
                       last_accessed, created_at, updated_at, project_id,
                       session_id, supersedes, obsolete, version, version_of,
                       simhash
                   FROM memories
                   WHERE NOT obsolete AND embedding IS NOT NULL
                     AND NOT COALESCE(pinned, FALSE)  -- a pin is kept as written (review 2026-12-20)
                     {proj_filter}
                   ORDER BY created_at ASC
                   LIMIT 2000""",
                proj_param,
            )
            candidates = await cur.fetchall()

            if len(candidates) < min_cluster_size:
                return []

            used_ids: set[str] = set()
            clusters: list[list[Memory]] = []
            misses = 0  # consecutive pivots that didn't form a cluster

            for pivot_row in candidates:
                if len(clusters) >= limit:
                    break
                # Early termination: if 50 consecutive pivots fail, remaining
                # candidates are unlikely to cluster either.
                if misses > 50:
                    break
                pivot_id = pivot_row["id"]
                if pivot_id in used_ids:
                    continue

                # Find neighbours using the same connection (no pool round-trip)
                cur = await conn.execute(
                    f"""SELECT m.*, 1 - (m.embedding <=> p.embedding) AS sim
                       FROM memories m, memories p
                       WHERE p.id = %s
                         AND m.id != p.id
                         AND NOT m.obsolete
                         AND NOT COALESCE(m.pinned, FALSE)
                         AND m.embedding IS NOT NULL
                         {proj_filter_q}
                         AND 1 - (m.embedding <=> p.embedding) >= %s
                       ORDER BY sim DESC
                       LIMIT 20""",
                    [pivot_id] + proj_param + [similarity_threshold],
                )
                neighbour_rows = await cur.fetchall()

                # Filter out already-used IDs
                neighbours = [
                    r for r in neighbour_rows if r["id"] not in used_ids
                ]

                if len(neighbours) < min_cluster_size - 1:
                    misses += 1
                    continue

                misses = 0
                cluster_rows = [pivot_row] + neighbours[: min_cluster_size + 5]
                cluster = [self._row_to_memory(r) for r in cluster_rows]
                for m in cluster:
                    used_ids.add(m.id)
                clusters.append(cluster)

        return clusters

    async def find_conflicting_pairs(
        self,
        kind: str,
        similarity_threshold: float = 0.85,
        min_age_gap_days: float = 7.0,
        limit: int = 20,
    ) -> list[tuple[Memory, Memory]]:
        """Find pairs of semantically similar memories where one is significantly newer.

        Strategy: instead of an O(n²) self-join across all memories of the same
        kind, we iterate over recent "newer" candidates and use pgvector's
        HNSW index via ORDER BY <=> to find their nearest older neighbour.
        This is O(n·log n) at worst and leverages the vector index.

        Pairs are always within a single project (NULL project_id pairs only
        with NULL), so conflict resolution can never obsolete a memory because
        of something in an unrelated project.

        Returns list of (newer_memory, older_memory, similarity) tuples.
        """
        # Step 1: Get recent candidate memories (the "newer" half of each pair)
        # Use a single connection for both the candidate fetch and KNN probes.
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT id, project_id, embedding, created_at
                   FROM memories
                   WHERE kind = %s
                     AND NOT obsolete
                     AND embedding IS NOT NULL
                   ORDER BY created_at DESC
                   LIMIT %s""",
                (kind, limit * 5),  # oversample to find enough pairs
            )
            newer_candidates = await cur.fetchall()

        if not newer_candidates:
            return []

        # Step 2: For each newer candidate, find its closest older neighbour
        # using pgvector index (fast KNN, not a full cross-join)
        pair_ids: list[tuple[str, str, float]] = []  # (newer_id, older_id, sim)

        async with self.pool.connection() as conn:
            for nc in newer_candidates:
                if len(pair_ids) >= limit:
                    break
                cur = await conn.execute(
                    # project_id must match. Without it a memory in one project can
                    # be obsoleted because a similar memory in an unrelated project
                    # happens to be newer — silent cross-project data loss.
                    # IS NOT DISTINCT FROM so global (NULL-project) memories pair
                    # only with each other, never with a scoped project's.
                    """SELECT m.id,
                            1 - (m.embedding <=> %s::vector) AS sim
                       FROM memories m
                       WHERE m.kind = %s
                         AND m.id != %s
                         AND m.project_id IS NOT DISTINCT FROM %s
                         AND NOT m.obsolete
                         AND m.embedding IS NOT NULL
                         AND m.created_at < %s
                         AND %s::timestamptz - m.created_at > (%s || ' days')::interval
                       ORDER BY m.embedding <=> %s::vector
                       LIMIT 1""",
                    (
                        str(nc["embedding"]),
                        kind,
                        nc["id"],
                        nc["project_id"],
                        nc["created_at"],
                        nc["created_at"],
                        str(min_age_gap_days),
                        str(nc["embedding"]),
                    ),
                )
                row = await cur.fetchone()
                if row and row["sim"] >= similarity_threshold:
                    pair_ids.append((nc["id"], row["id"], row["sim"]))

        if not pair_ids:
            return []

        # Step 3: Fetch full memory objects for each pair
        all_ids = list({pid for pair in pair_ids for pid in (pair[0], pair[1])})
        async with self.pool.connection() as conn:
            placeholders = ",".join(["%s"] * len(all_ids))
            cur = await conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                all_ids,
            )
            rows = await cur.fetchall()

        mem_map = {r["id"]: self._row_to_memory(r) for r in rows}

        result: list[tuple[Memory, Memory, float]] = []
        for newer_id, older_id, sim in sorted(pair_ids, key=lambda x: -x[2]):
            newer = mem_map.get(newer_id)
            older = mem_map.get(older_id)
            if newer and older:
                result.append((newer, older, sim))

        return result[:limit]

    async def set_memory_project(self, memory_id: str, project_id: str) -> None:
        """Set the project_id on a memory (used by consolidation)."""
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE memories SET project_id = %s, updated_at = NOW() WHERE id = %s",
                (project_id, memory_id),
            )
            await conn.commit()

    # ── Row Mapping ──────────────────────────────────────────────────────

    @staticmethod
    def _row_to_project(row: dict) -> Project:
        return Project(
            id=row["id"],
            owner_id=row.get("owner_id") or DEFAULT_OWNER_ID,
            name=row["name"],
            path=row.get("path"),
            description=row.get("description"),
            persistent_memories=row.get("persistent_memories", False),
            log_mode=bool(row.get("log_mode") or False),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_session(row: dict) -> Session:
        return Session(
            id=row["id"],
            project_id=row.get("project_id"),
            task=row.get("task"),
            started_at=row["started_at"],
            ended_at=row.get("ended_at"),
            summary=row.get("summary"),
            handoff=row.get("handoff"),
            session_ordinal=row.get("session_ordinal"),
        )

    @staticmethod
    def _row_to_memory(row: dict) -> Memory:
        tags = row.get("tags", [])
        if isinstance(tags, str):
            try:
                tags = json.loads(tags)
            except (json.JSONDecodeError, TypeError):
                tags = []

        return Memory(
            id=row["id"],
            project_id=row.get("project_id"),
            session_id=row.get("session_id"),
            kind=MemoryKind(row["kind"]),
            content=row["content"],
            subject=row.get("subject"),
            confidence=row.get("confidence", 1.0),
            supersedes=row.get("supersedes"),
            obsolete=row.get("obsolete", False),
            written_by=row.get("written_by"),
            tags=tags,
            version=row.get("version", 1),
            version_of=row.get("version_of"),
            simhash=row.get("simhash"),
            storage_strength=row.get("storage_strength", 0.0),
            retrieval_strength=row.get("retrieval_strength", 1.0),
            access_count=row.get("access_count", 0),
            last_accessed=row.get("last_accessed"),
            pinned=row.get("pinned", False),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_entity(row: dict) -> Entity:
        props = row.get("properties", {})
        if isinstance(props, str):
            try:
                props = json.loads(props)
            except (json.JSONDecodeError, TypeError):
                props = {}

        # The global project is how "unscoped" is stored; callers still see
        # None, which is what the Entity model has always meant by it.
        project_id = row.get("project_id")
        if project_id == LEGACY_GLOBAL_PROJECT_ID or is_global_project_id(project_id):
            project_id = None

        return Entity(
            id=row["id"],
            name=row["name"],
            kind=EntityKind(row["kind"]),
            project_id=project_id,
            properties=props,
            created_at=row.get("created_at"),
        )
