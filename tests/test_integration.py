"""Integration tests against a live PostgreSQL database.

These tests run INSIDE the Docker container where epimneme-db is reachable.
They create a separate 'epimneme_test' database, exercise real SQL (including
pgvector + pg_trgm), and tear down afterwards.

To run:
    docker exec epimneme python -m pytest tests/test_integration.py -x -v

Skipped automatically when PG is unreachable (e.g. running locally).
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
import pytest_asyncio

from epimneme.core.models import (
    Entity,
    EntityKind,
    Memory,
    MemoryKind,
    Project,
    Relationship,
    Session,
)
from epimneme.migrations.runner import MigrationRunner
from epimneme.stores.postgresql import PostgresStore

# ── Connection helpers ───────────────────────────────────────────────────────

_PG_HOST = os.environ.get("EPIMNEME_PG_HOST", "epimneme-db")
_PG_PORT = os.environ.get("EPIMNEME_PG_PORT", "5432")
_PG_USER = os.environ.get("EPIMNEME_PG_USER", "epimneme")
_PG_PASS = os.environ.get("EPIMNEME_PG_PASSWORD", "epimneme")
_TEST_DB = "epimneme_test"

_ADMIN_DSN = f"postgresql://{_PG_USER}:{_PG_PASS}@{_PG_HOST}:{_PG_PORT}/postgres"
_TEST_DSN = f"postgresql://{_PG_USER}:{_PG_PASS}@{_PG_HOST}:{_PG_PORT}/{_TEST_DB}"


def _pg_available() -> bool:
    """Return True if PostgreSQL is reachable."""
    try:
        conn = psycopg.connect(_ADMIN_DSN, autocommit=True)
        conn.close()
        return True
    except Exception:
        return False


# Skip the entire module if PG is unreachable
pytestmark = [
    pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable"),
    pytest.mark.asyncio,
    pytest.mark.integration,
]


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture(scope="module")
async def store():
    """Create a fresh test database with schema, yield a live PostgresStore,
    then drop the DB on teardown."""
    # Create test database
    conn = psycopg.connect(_ADMIN_DSN, autocommit=True)
    try:
        conn.execute(f"DROP DATABASE IF EXISTS {_TEST_DB}")
        conn.execute(f"CREATE DATABASE {_TEST_DB}")
    finally:
        conn.close()

    # Open store (runs _init_schema → creates all tables + indexes), then the
    # migrations, exactly as server startup does. Without the migrations the
    # schema under test is not the schema that ships — projects would still
    # carry the pre-tenancy global UNIQUE(name).
    s = PostgresStore(dsn=_TEST_DSN, embedding_dim=384, min_pool=1, max_pool=4)
    await s.open()
    await MigrationRunner(s.pool).run_pending()
    yield s
    await s.close()

    # Drop test database
    conn = psycopg.connect(_ADMIN_DSN, autocommit=True)
    try:
        conn.execute(f"DROP DATABASE IF EXISTS {_TEST_DB}")
    finally:
        conn.close()


@pytest_asyncio.fixture(autouse=True)
async def _clean_tables(store: PostgresStore):
    """Truncate all data tables between tests to isolate state."""
    yield
    async with store.pool.connection() as conn:
        await conn.execute("""
            TRUNCATE memory_entities, memory_access, relationships,
                     memories, sessions, entities, projects, api_keys,
                     key_groups, key_aliases
            CASCADE
        """)
        await conn.commit()


def _uid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Projects ─────────────────────────────────────────────────────────────────


class TestProjectsCRUD:
    async def test_create_and_get(self, store: PostgresStore):
        proj = Project(name="acme", path="/code/acme", description="Main app")
        created = await store.create_project(proj)
        assert created.name == "acme"
        assert created.id  # auto-generated

        fetched = await store.get_project("acme")
        assert fetched is not None
        assert fetched.id == created.id
        assert fetched.path == "/code/acme"

    async def test_list_projects(self, store: PostgresStore):
        await store.create_project(Project(name="alpha"))
        await store.create_project(Project(name="beta"))
        projects = await store.list_projects()
        names = {p.name for p in projects}
        assert "alpha" in names
        assert "beta" in names

    async def test_count_projects(self, store: PostgresStore):
        assert await store.count_projects() == 0
        await store.create_project(Project(name="one"))
        await store.create_project(Project(name="two"))
        assert await store.count_projects() == 2

    async def test_get_nonexistent(self, store: PostgresStore):
        assert await store.get_project("nope") is None

    async def test_log_mode_round_trip(self, store: PostgresStore):
        board = await store.create_project(Project(name="board", log_mode=True))
        plain = await store.create_project(Project(name="plain"))

        assert (await store.get_project("board")).log_mode is True
        assert (await store.get_project("plain")).log_mode is False
        assert await store.is_log_mode_project(board.id) is True
        assert await store.is_log_mode_project(plain.id) is False
        assert await store.is_log_mode_project(None) is False
        assert await store.get_log_mode_project_ids() == {board.id}

        assert await store.set_project_log_mode("plain", True) is True
        assert await store.set_project_log_mode("board", False) is True
        assert await store.set_project_log_mode("nope", True) is False
        assert await store.get_log_mode_project_ids() == {plain.id}

    async def test_recent_memories_filter_by_tags(self, store: PostgresStore):
        proj = await store.create_project(Project(name="board"))
        for tags in (["msg", "to:a"], ["msg", "to:b"], ["fact"]):
            await store.store_memory(Memory(kind=MemoryKind.OBSERVATION, content=str(tags),
                                            project_id=proj.id, tags=tags))

        to_a = await store.get_recent_memories(project_id=proj.id, tags=["msg", "to:a"])
        msgs = await store.get_recent_memories(project_id=proj.id, tags=["msg"])
        every = await store.get_recent_memories(project_id=proj.id)

        assert [m.tags for m in to_a] == [["msg", "to:a"]]
        assert len(msgs) == 2
        assert len(every) == 3


# ── Sessions ─────────────────────────────────────────────────────────────────


class TestSessionsCRUD:
    async def test_create_and_end(self, store: PostgresStore):
        proj = await store.create_project(Project(name="sess-proj"))
        sid = _uid()
        session = Session(id=sid, project_id=proj.id, task="fix bug")
        await store.create_session(session)

        fetched = await store.get_session_by_id(sid)
        assert fetched is not None
        assert fetched.task == "fix bug"
        assert fetched.ended_at is None

        await store.end_session(sid, summary="Fixed it", handoff="Deploy next")
        ended = await store.get_session_by_id(sid)
        assert ended.summary == "Fixed it"
        assert ended.handoff == "Deploy next"
        assert ended.ended_at is not None

    async def test_last_session(self, store: PostgresStore):
        proj = await store.create_project(Project(name="ls-proj"))
        s1 = Session(id=_uid(), project_id=proj.id, task="first")
        s2 = Session(id=_uid(), project_id=proj.id, task="second")
        await store.create_session(s1)
        await store.create_session(s2)

        last = await store.get_last_session(proj.id)
        assert last is not None
        assert last.task == "second"


# ── Memories ─────────────────────────────────────────────────────────────────


class TestMemoryCRUD:
    async def test_store_and_get(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="Python uses GIL", subject="python")
        stored = await store.store_memory(mem)
        assert stored.id
        assert stored.kind == MemoryKind.FACT

        fetched = await store.get_memory(stored.id)
        assert fetched is not None
        assert fetched.content == "Python uses GIL"
        assert fetched.subject == "python"

    async def test_store_with_embedding(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="Vectors work")
        embedding = [0.1] * 384
        stored = await store.store_memory(mem, embedding=embedding)
        assert stored.id

        # Verify vector was stored
        vec_count = await store.get_vector_count()
        assert vec_count >= 1

    async def test_mark_obsolete(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="Temp fact")
        stored = await store.store_memory(mem)

        await store.mark_obsolete(stored.id)
        fetched = await store.get_memory(stored.id)
        assert fetched.obsolete is True

    async def test_hard_delete(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="Delete me")
        stored = await store.store_memory(mem)
        assert await store.hard_delete_memory(stored.id) is True
        assert await store.get_memory(stored.id) is None

    async def test_memory_count(self, store: PostgresStore):
        assert await store.get_memory_count() == 0
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="One"))
        await store.store_memory(Memory(kind=MemoryKind.DECISION, content="Two"))
        assert await store.get_memory_count() == 2

    async def test_memory_count_by_project(self, store: PostgresStore):
        p1 = await store.create_project(Project(name="proj-count"))
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="In p1", project_id=p1.id))
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="No proj"))
        assert await store.get_memory_count(p1.id) == 1
        assert await store.get_memory_count() == 2

    async def test_get_memories_by_kind(self, store: PostgresStore):
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="A fact"))
        await store.store_memory(Memory(kind=MemoryKind.DECISION, content="A decision"))
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="Another fact"))

        facts = await store.get_memories_by_kind(MemoryKind.FACT)
        assert len(facts) == 2
        decisions = await store.get_memories_by_kind(MemoryKind.DECISION)
        assert len(decisions) == 1


# ── Memory Updates + Versioning ──────────────────────────────────────────────


class TestMemoryVersioning:
    async def test_update_creates_version(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="v1 content")
        stored = await store.store_memory(mem)

        updated = await store.update_memory(
            stored.id, content="v2 content", subject="updated"
        )
        assert updated.content == "v2 content"
        assert updated.version == 2

        versions = await store.get_memory_versions(stored.id)
        assert len(versions) == 2  # v1 snapshot + v2 current
        contents = {v.content for v in versions}
        assert "v1 content" in contents
        assert "v2 content" in contents

    async def test_update_with_embedding(self, store: PostgresStore):
        emb1 = [0.1] * 384
        mem = Memory(kind=MemoryKind.FACT, content="has vector")
        stored = await store.store_memory(mem, embedding=emb1)

        emb2 = [0.2] * 384
        updated = await store.update_memory(stored.id, content="new vec", embedding=emb2)
        assert updated.content == "new vec"


# ── Search ───────────────────────────────────────────────────────────────────


class TestSearch:
    async def test_fulltext_search(self, store: PostgresStore):
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="PostgreSQL runs on port 5432"))
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="Redis runs on port 6379"))

        results = await store.search_fulltext("PostgreSQL")
        assert len(results) >= 1
        assert "PostgreSQL" in results[0].memory.content

    async def test_fulltext_binds_filters_in_sql_order(self, store: PostgresStore):
        """Regression: ts_rank's query was bound last though it is the first
        placeholder, so every value after it slid one slot — filters errored
        (tags) or silently missed and fell back to trigram. Assert the hit
        comes from the full-text index, not the fallback."""
        proj = await store.create_project(Project(name="fts-proj"))
        other = await store.create_project(Project(name="fts-other"))
        await store.store_memory(
            Memory(
                kind=MemoryKind.FACT,
                content="CEMLI 1105 change record approved",
                project_id=proj.id,
                tags=["cemli", "change"],
            )
        )
        await store.store_memory(
            Memory(kind=MemoryKind.DECISION, content="CEMLI quirks noted", project_id=proj.id)
        )
        await store.store_memory(
            Memory(kind=MemoryKind.FACT, content="CEMLI elsewhere", project_id=other.id)
        )

        cases = [
            ({}, 3),
            ({"project_id": proj.id}, 2),
            ({"project_id": proj.id, "tags": ["cemli"]}, 1),
            ({"tags": ["cemli"]}, 1),
            ({"kind": MemoryKind.DECISION}, 1),
            ({"project_id": proj.id, "kind": MemoryKind.FACT}, 1),
        ]
        for filters, expected in cases:
            results = await store.search_fulltext("CEMLI", **filters)
            assert len(results) == expected, filters
            assert all(r.source == "fulltext" for r in results), filters

    async def test_fulltext_no_results(self, store: PostgresStore):
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="Hello world"))
        results = await store.search_fulltext("zzzznonexistent")
        assert len(results) == 0

    async def test_semantic_search(self, store: PostgresStore):
        """Semantic search requires real embeddings — verify it doesn't crash."""
        emb = [0.5] * 384
        await store.store_memory(
            Memory(kind=MemoryKind.FACT, content="The sky is blue"),
            embedding=emb,
        )
        query_emb = [0.5] * 384
        results = await store.search_semantic(query_emb, limit=5)
        assert len(results) >= 1
        assert results[0].memory.content == "The sky is blue"
        assert results[0].score > 0.0

    async def test_semantic_search_respects_project_filter(self, store: PostgresStore):
        p1 = await store.create_project(Project(name="search-proj"))
        emb = [0.3] * 384
        await store.store_memory(
            Memory(kind=MemoryKind.FACT, content="In project", project_id=p1.id),
            embedding=emb,
        )
        await store.store_memory(
            Memory(kind=MemoryKind.FACT, content="No project"),
            embedding=[0.3] * 384,
        )

        results = await store.search_semantic(emb, project_id=p1.id, limit=10)
        assert all(r.memory.project_id == p1.id for r in results)

    async def test_trigram_search(self, store: PostgresStore):
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="authentication middleware handles JWT tokens"))
        results = await store._search_trigram("authentcation middlewre", limit=5)
        # Trigram search is fuzzy — should find the right memory
        assert len(results) >= 1


# ── Entities + Relationships ─────────────────────────────────────────────────


class TestEntitiesAndGraph:
    async def test_track_and_get_entity(self, store: PostgresStore):
        ent = Entity(name="auth.py", kind=EntityKind.FILE, project_id=None)
        created = await store.track_entity(ent)
        assert created.id
        assert created.name == "auth.py"

        fetched = await store.get_entity("auth.py")
        assert fetched is not None
        assert fetched.id == created.id

    async def test_track_entity_upsert(self, store: PostgresStore):
        ent1 = Entity(name="mod.py", kind=EntityKind.FILE, properties={"v": 1})
        created = await store.track_entity(ent1)
        ent2 = Entity(name="mod.py", kind=EntityKind.FILE, properties={"v": 2})
        updated = await store.track_entity(ent2)
        assert updated.id == created.id  # Same entity, updated

    async def test_list_and_count_entities(self, store: PostgresStore):
        await store.track_entity(Entity(name="a.py", kind=EntityKind.FILE))
        await store.track_entity(Entity(name="auth", kind=EntityKind.MODULE))
        assert await store.count_entities() == 2

        entities = await store.list_entities()
        assert len(entities) == 2

        files = await store.list_entities(kind=EntityKind.FILE)
        assert len(files) == 1

    async def test_relate_entities(self, store: PostgresStore):
        a = await store.track_entity(Entity(name="server.py", kind=EntityKind.FILE))
        b = await store.track_entity(Entity(name="auth.py", kind=EntityKind.FILE))

        rel = Relationship(from_entity="server.py", to_entity="auth.py", relation="imports")
        await store.relate(rel)

        rels = await store._get_relationships_for(a.id)
        assert len(rels) == 1
        assert rels[0].relation == "imports"
        assert rels[0].to_entity == "auth.py"

    async def test_relate_in_a_project_uses_its_entities(self, store: PostgresStore):
        proj = await store.create_project(Project(name="saturn"))
        a = await store.track_entity(Entity(name="vdp2.py", kind=EntityKind.FILE, project_id=proj.id))
        await store.relate(Relationship(from_entity="vdp2.py", to_entity="scu.py", relation="calls"),
                           project_id=proj.id)
        # No global copy of the project's entity, and the new one is the project's.
        assert await store.get_entity("vdp2.py") is None
        assert await store.get_entity("scu.py") is None
        scu = await store.get_entity("scu.py", proj.id)
        assert scu is not None and scu.project_id == proj.id
        rels = await store._get_relationships_for(a.id)
        assert [(r.relation, r.to_entity) for r in rels] == [("calls", "scu.py")]

    async def test_project_entity_wins_over_a_global_one(self, store: PostgresStore):
        proj = await store.create_project(Project(name="saturn"))
        glob = await store.track_entity(Entity(name="dup.py", kind=EntityKind.FILE))
        mine = await store.track_entity(Entity(name="dup.py", kind=EntityKind.FILE, project_id=proj.id))
        assert glob.id != mine.id
        for _ in range(3):
            assert (await store.get_entity("dup.py", proj.id)).id == mine.id
        assert (await store.get_entity("dup.py")).id == glob.id

    async def test_relate_without_project_is_global_as_before(self, store: PostgresStore):
        await store.relate(Relationship(from_entity="g1", to_entity="g2", relation="r"))
        assert await store.get_entity("g1") is not None

    async def test_get_relationships_batch(self, store: PostgresStore):
        a = await store.track_entity(Entity(name="x.py", kind=EntityKind.FILE))
        b = await store.track_entity(Entity(name="y.py", kind=EntityKind.FILE))
        c = await store.track_entity(Entity(name="z.py", kind=EntityKind.FILE))

        await store.relate(Relationship(from_entity="x.py", to_entity="y.py", relation="imports"))
        await store.relate(Relationship(from_entity="x.py", to_entity="z.py", relation="imports"))
        await store.relate(Relationship(from_entity="y.py", to_entity="z.py", relation="uses"))

        batch = await store.get_relationships_batch([a.id, b.id, c.id])
        assert len(batch[a.id]) == 2  # x imports y and z
        assert len(batch[b.id]) == 1  # y uses z
        assert len(batch[c.id]) == 0  # z has no outgoing

    async def test_explore(self, store: PostgresStore):
        a = await store.track_entity(Entity(name="root", kind=EntityKind.MODULE))
        b = await store.track_entity(Entity(name="child1", kind=EntityKind.FILE))
        c = await store.track_entity(Entity(name="child2", kind=EntityKind.FILE))

        await store.relate(Relationship(from_entity="root", to_entity="child1", relation="contains"))
        await store.relate(Relationship(from_entity="root", to_entity="child2", relation="contains"))

        results = await store.explore("root", depth=1, direction="outgoing")
        names = {r.entity.name for r in results}
        assert "child1" in names
        assert "child2" in names
        assert "root" not in names  # Excludes the pivot

    async def test_link_memory_to_entities(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="About auth and config")
        stored = await store.store_memory(mem)

        linked = await store.link_memory_to_entities(
            stored.id, ["auth-module", "config-file"]
        )
        assert linked == 2

        # Entities should have been auto-created
        assert await store.get_entity("auth-module") is not None
        assert await store.get_entity("config-file") is not None

        # Memory should be linked
        entities = await store.get_entities_for_memory(stored.id)
        names = {e.name for e in entities}
        assert "auth-module" in names
        assert "config-file" in names


# ── Memory Access + Decay ────────────────────────────────────────────────────


class TestAccessAndDecay:
    async def test_log_access(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="Track access")
        stored = await store.store_memory(mem)

        await store.log_access(stored.id, context="test")
        # Access log is write-only from store perspective, just verify no crash

    async def test_update_decay_on_access(self, store: PostgresStore):
        mem = Memory(kind=MemoryKind.FACT, content="Decay test")
        stored = await store.store_memory(mem)

        await store.update_decay_on_access(
            stored.id, new_storage=1.0, new_retrieval=0.9, new_count=1
        )
        fetched = await store.get_memory(stored.id)
        assert fetched.access_count == 1
        assert fetched.last_accessed is not None

        await store.update_decay_on_access(
            stored.id, new_storage=1.5, new_retrieval=0.8, new_count=2
        )
        fetched2 = await store.get_memory(stored.id)
        assert fetched2.access_count == 2


# ── SimHash Dedup ────────────────────────────────────────────────────────────


class TestSimHashDedup:
    async def test_find_similar_by_simhash(self, store: PostgresStore):
        m1 = Memory(kind=MemoryKind.FACT, content="Test1", simhash=0b1010101010101010)
        m2 = Memory(kind=MemoryKind.FACT, content="Test2", simhash=0b1010101010101011)  # 1 bit diff
        m3 = Memory(kind=MemoryKind.FACT, content="Test3", simhash=0b0000000000000000)  # very different
        await store.store_memory(m1)
        await store.store_memory(m2)
        await store.store_memory(m3)

        similar = await store.find_similar_by_simhash(0b1010101010101010, threshold=3)
        hashes = {m.simhash for m in similar}
        assert 0b1010101010101011 in hashes
        # m3 should NOT appear (too different)


# ── API Keys ─────────────────────────────────────────────────────────────────


class TestKeyGroups:
    async def test_group_grant_is_shared_and_claims_go_to_the_group(self, store: PostgresStore):
        await store.create_key_group("work", ["delta-it", "sr032"])
        raw_a = await store.create_api_key(name="ps02", role="agent", projects=["ps02-only"])
        raw_b = await store.create_api_key(name="work-ws", role="agent", projects=[])
        assert await store.set_api_key_group("ps02", "work")
        assert await store.set_api_key_group("work-ws", "work")

        a = await store.validate_api_key(raw_a)
        b = await store.validate_api_key(raw_b)
        assert a["group_name"] == b["group_name"] == "work"
        assert set(a["projects"]) == {"delta-it", "sr032", "ps02-only"}   # union
        assert set(b["projects"]) == {"delta-it", "sr032"}

        await store.add_project_to_group(a["group_id"], "sr099")
        await store.add_project_to_group(a["group_id"], "sr099")           # idempotent
        b = await store.validate_api_key(raw_b)
        assert b["projects"].count("sr099") == 1

        groups = {g["name"]: g for g in await store.list_key_groups()}
        assert groups["work"]["members"] == ["ps02", "work-ws"]
        assert groups["work"]["project_count"] == 3
        members = await store.group_members(a["group_id"])
        assert [m["name"] for m in members] == ["ps02", "work-ws"]

    async def test_revoked_member_is_refused_and_others_keep_working(self, store: PostgresStore):
        await store.create_key_group("emu-agents", ["emu"])
        raw_a = await store.create_api_key(name="gaming-pc", role="agent", projects=[])
        raw_b = await store.create_api_key(name="deepseek", role="agent", projects=[])
        await store.set_api_key_group("gaming-pc", "emu-agents")
        await store.set_api_key_group("deepseek", "emu-agents")
        await store.revoke_api_key("deepseek")
        assert await store.validate_api_key(raw_b) is None
        assert "emu" in (await store.validate_api_key(raw_a))["projects"]

    async def test_key_outside_any_group_is_unchanged(self, store: PostgresStore):
        raw = await store.create_api_key(name="solo", role="agent", projects=["p"])
        info = await store.validate_api_key(raw)
        assert info["projects"] == ["p"]
        assert info["group_id"] is None

    async def test_cycled_key_keeps_its_group(self, store: PostgresStore):
        await store.create_key_group("emu-agents", ["emu"])
        await store.create_api_key(name="gaming-pc", role="agent", projects=[])
        await store.set_api_key_group("gaming-pc", "emu-agents")
        new_raw = await store.cycle_api_key("gaming-pc")
        info = await store.validate_api_key(new_raw)
        assert info["group_name"] == "emu-agents"
        assert "emu" in info["projects"]

    async def test_leave_group_and_unknown_group(self, store: PostgresStore):
        await store.create_key_group("g", ["x"])
        raw = await store.create_api_key(name="k", role="agent", projects=[])
        assert await store.set_api_key_group("k", "nope") is False
        assert await store.set_api_key_group("k", "g") is True
        assert await store.set_api_key_group("k", None) is True
        assert (await store.validate_api_key(raw))["projects"] == []

    async def test_written_by_round_trip(self, store: PostgresStore):
        mem = await store.store_memory(Memory(kind=MemoryKind.FACT, content="by ps02",
                                              written_by="ps02"))
        old = await store.store_memory(Memory(kind=MemoryKind.FACT, content="unknown writer"))
        assert (await store.get_memory(mem.id)).written_by == "ps02"
        assert (await store.get_memory(old.id)).written_by is None


class TestAgentsAdminStore:
    """UI v2 agents and admin: group editing, aliases, runs-on, owner summary.
    Everything acts inside the served owner."""

    @staticmethod
    def _as_owner(owner):
        from epimneme.tenancy import set_current_owner
        return set_current_owner(owner)

    async def test_edit_group_projects(self, store: PostgresStore):
        await store.create_key_group("ed", ["a", "b"])
        assert await store.edit_key_group_projects("ed", add=["c", "a"], remove=["b"]) == ["a", "c"]
        assert await store.edit_key_group_projects("ed", replace=["x", "x", "y"]) == ["x", "y"]
        raw = await store.create_api_key(name="ed-k", role="agent", projects=[])
        await store.set_api_key_group("ed-k", "ed")
        assert set((await store.validate_api_key(raw))["projects"]) == {"x", "y"}
        assert await store.edit_key_group_projects("nope", add=["a"]) is None

    async def test_rename_group_keeps_members(self, store: PostgresStore):
        await store.create_key_group("old-name", ["p"])
        await store.create_key_group("taken", [])
        raw = await store.create_api_key(name="rn-k", role="agent", projects=[])
        await store.set_api_key_group("rn-k", "old-name")
        assert await store.rename_key_group("old-name", "taken") is False
        assert await store.rename_key_group("old-name", "new-name") is True
        assert await store.rename_key_group("old-name", "x") is None
        info = await store.validate_api_key(raw)
        assert info["group_name"] == "new-name" and info["projects"] == ["p"]

    async def test_delete_group_refused_while_live_keys_are_in_it(self, store: PostgresStore):
        await store.create_key_group("del", ["p"])
        await store.create_api_key(name="del-a", role="agent", projects=[])
        await store.create_api_key(name="del-b", role="agent", projects=[])
        await store.set_api_key_group("del-a", "del")
        await store.set_api_key_group("del-b", "del")
        await store.revoke_api_key("del-b")
        assert await store.delete_key_group("del") == {"deleted": False, "members": ["del-a"]}
        assert await store.get_key_group("del") is not None          # nothing changed
        await store.set_api_key_group("del-a", None)
        assert await store.delete_key_group("del") == {"deleted": True, "revoked_members": ["del-b"],
                                                       "members_taken_out": []}
        assert await store.get_key_group("del") is None
        keys = {k["name"]: k for k in await store.list_api_keys()}
        assert keys["del-b"]["group_id"] is None                     # no dangling id left
        assert await store.delete_key_group("del") is None

    async def test_groups_of_another_owner_are_out_of_reach(self, store: PostgresStore):
        from epimneme.tenancy import current_owner, reset_current_owner
        mine = current_owner()
        await store.create_key_group("theirs", ["secret"], owner_id="other-owner")
        await store.create_api_key(name="mine-k", role="agent", projects=[])
        assert await store.get_key_group("theirs") is None
        assert await store.edit_key_group_projects("theirs", add=["x"]) is None
        assert await store.rename_key_group("theirs", "mine-now") is None
        assert await store.delete_key_group("theirs") is None
        assert "theirs" not in {g["name"] for g in await store.list_key_groups()}
        assert await store.set_api_key_group("mine-k", "theirs") is False
        tok = self._as_owner("other-owner")
        try:
            g = await store.get_key_group("theirs")
            assert g["projects"] == ["secret"]                       # untouched
            assert await store.set_api_key_group("mine-k", None) is False   # not their key
        finally:
            reset_current_owner(tok)
        assert current_owner() == mine

    async def test_runs_on(self, store: PostgresStore):
        await store.create_api_key(name="ro-k", role="agent", projects=[])
        assert await store.set_api_key_runs_on("ro-k", "gaming-pc") is True
        keys = {k["name"]: k for k in await store.list_api_keys()}
        assert keys["ro-k"]["runs_on"] == "gaming-pc"
        await store.cycle_api_key("ro-k")                            # carried over
        keys = {k["name"]: k for k in await store.list_api_keys()}
        assert keys["ro-k"]["runs_on"] == "gaming-pc"
        assert await store.set_api_key_runs_on("ro-k", None) is True
        assert await store.set_api_key_runs_on("nope", "x") is False
        await store.revoke_api_key("ro-k")
        assert await store.set_api_key_runs_on("ro-k", "x") is False

    async def test_aliases_map_board_names_to_keys(self, store: PostgresStore):
        from epimneme.tenancy import reset_current_owner
        raw = await store.create_api_key(name="coordinator-emu", role="agent", projects=["emu"])
        await store.validate_api_key(raw)                            # sets last_used
        await store.create_api_key(name="deepseek-pc", role="agent", projects=["emu"])
        assert await store.set_key_alias("coordinator", "coordinator-emu") == {
            "alias": "coordinator", "key": "coordinator-emu"}
        assert await store.set_key_alias("x", "no-such-key") is None
        got = await store.list_key_aliases()
        assert [(a["alias"], a["key"]) for a in got] == [("coordinator", "coordinator-emu")]
        assert got[0]["last_used"] is not None
        # One alias per owner: mapping again moves it.
        await store.set_key_alias("coordinator", "deepseek-pc")
        assert [a["key"] for a in await store.list_key_aliases()] == ["deepseek-pc"]
        await store.set_key_alias("coordinator", "coordinator-emu")
        # A cycled key keeps its aliases.
        await store.cycle_api_key("coordinator-emu")
        assert [a["key"] for a in await store.list_key_aliases()] == ["coordinator-emu"]
        # Another owner neither sees this alias nor can point one at this owner's key.
        tok = self._as_owner("other-owner")
        try:
            assert await store.list_key_aliases() == []
            assert await store.set_key_alias("coordinator", "coordinator-emu") is None
            assert await store.delete_key_alias("coordinator") is False
        finally:
            reset_current_owner(tok)
        assert await store.delete_key_alias("coordinator") is True
        assert await store.list_key_aliases() == []

    async def test_alias_of_revoked_key_is_shown_revoked(self, store: PostgresStore):
        await store.create_api_key(name="gone-k", role="agent", projects=[])
        await store.set_key_alias("gone", "gone-k")
        await store.revoke_api_key("gone-k")
        (a,) = await store.list_key_aliases()
        assert a["revoked_at"] is not None
        assert await store.set_key_alias("gone2", "gone-k") is None   # only live keys can be mapped

    async def test_owner_summary_is_the_served_owner_only(self, store: PostgresStore):
        from epimneme.tenancy import current_owner, reset_current_owner
        await store.create_api_key(name="os-a", role="agent", projects=[])
        await store.create_api_key(name="os-b", role="agent", projects=[])
        await store.revoke_api_key("os-b")
        await store.create_key_group("os-g", [])
        async with store.pool.connection() as conn:
            await conn.execute("INSERT INTO owners (id, name) VALUES ('os-other-owner', 'tenant-b') "
                               "ON CONFLICT (id) DO NOTHING")
            await conn.commit()
        try:
            await store.create_api_key(name="os-other", role="agent", owner_id="os-other-owner")
            await store.create_key_group("os-ghost-g", [], owner_id="os-ghost-owner")
            o = await store.owner_summary()
            assert o["id"] == current_owner()
            assert o["name"] == "default"
            assert (o["keys"], o["live_keys"], o["groups"]) == (2, 1, 1)
            assert "tenant-b" not in str(o)
            tok = self._as_owner("os-other-owner")
            try:
                o = await store.owner_summary()
                assert (o["name"], o["keys"], o["groups"]) == ("tenant-b", 1, 0)
            finally:
                reset_current_owner(tok)
            tok = self._as_owner("os-ghost-owner")
            try:
                o = await store.owner_summary()
                assert o["name"] is None                   # no owners row: unknown, not invented
                assert (o["keys"], o["groups"]) == (0, 1)
            finally:
                reset_current_owner(tok)
        finally:
            async with store.pool.connection() as conn:
                await conn.execute("DELETE FROM api_keys WHERE owner_id = 'os-other-owner'")
                await conn.execute("DELETE FROM owners WHERE id = 'os-other-owner'")
                await conn.commit()


class TestAPIKeys:
    async def test_create_and_validate(self, store: PostgresStore):
        raw_key = await store.create_api_key(name="test-key", role="agent", projects=["proj-a"])
        assert raw_key.startswith("engram_")

        info = await store.validate_api_key(raw_key)
        assert info is not None
        assert info["name"] == "test-key"
        assert info["role"] == "agent"
        assert "proj-a" in info["projects"]

    async def test_validate_invalid_key(self, store: PostgresStore):
        info = await store.validate_api_key("ek_bogus_key_that_does_not_exist")
        assert info is None

    async def test_list_keys(self, store: PostgresStore):
        await store.create_api_key(name="k1", role="admin")
        await store.create_api_key(name="k2", role="agent")
        keys = await store.list_api_keys()
        names = {k["name"] for k in keys}
        assert "k1" in names
        assert "k2" in names

    async def test_revoke_key(self, store: PostgresStore):
        raw = await store.create_api_key(name="revocable", role="agent")
        assert await store.revoke_api_key("revocable") is True

        # Should no longer validate
        assert await store.validate_api_key(raw) is None

    async def test_cycle_key(self, store: PostgresStore):
        old_raw = await store.create_api_key(name="cyclable", role="agent")
        new_raw = await store.cycle_api_key("cyclable")
        assert new_raw is not None
        assert new_raw != old_raw

        # Old key shouldn't work, new key should
        assert await store.validate_api_key(old_raw) is None
        assert await store.validate_api_key(new_raw) is not None


# ── Detailed Stats ───────────────────────────────────────────────────────────


class TestDetailedStats:
    async def test_returns_all_fields(self, store: PostgresStore):
        """Verify the consolidated stats query returns all expected fields."""
        stats = await store.get_detailed_stats()
        expected_keys = {
            "total_memories", "total_vectors", "total_entities",
            "total_projects", "total_sessions", "active_api_keys",
            "obsolete_memories",
        }
        assert expected_keys.issubset(set(stats.keys()))

    async def test_counts_are_accurate(self, store: PostgresStore):
        proj = await store.create_project(Project(name="stats-proj"))
        await store.create_session(Session(id=_uid(), project_id=proj.id, task="t"))
        await store.store_memory(Memory(kind=MemoryKind.FACT, content="m1"))
        m2 = await store.store_memory(Memory(kind=MemoryKind.FACT, content="m2"))
        await store.mark_obsolete(m2.id)
        await store.track_entity(Entity(name="e1", kind=EntityKind.CONCEPT))
        await store.create_api_key(name="sk", role="agent")

        stats = await store.get_detailed_stats()
        assert stats["total_memories"] == 1  # Only non-obsolete
        assert stats["obsolete_memories"] == 1
        assert stats["total_projects"] == 1
        assert stats["total_sessions"] == 1
        assert stats["total_entities"] == 1
        assert stats["active_api_keys"] == 1


# ── Purge + GC ───────────────────────────────────────────────────────────────


class TestPurge:
    async def test_purge_obsolete(self, store: PostgresStore):
        m1 = await store.store_memory(Memory(kind=MemoryKind.FACT, content="Keep"))
        m2 = await store.store_memory(Memory(kind=MemoryKind.FACT, content="Gone"))
        await store.mark_obsolete(m2.id)

        purged = await store.purge_obsolete_memories()
        assert purged == 1
        assert await store.get_memory(m1.id) is not None
        assert await store.get_memory(m2.id) is None


# ── UI v2 track A: the store side of the admin UI's memory/session gaps ─────


class TestUITrackAStore:
    async def test_pin_is_carried_to_a_new_version(self, store: PostgresStore):
        m = await store.store_memory(Memory(kind=MemoryKind.FACT, content="pinned v1"))
        assert await store.pin_memory(m.id)
        v2 = await store.update_memory(m.id, content="pinned v2")
        assert v2.pinned is True
        assert (await store.get_memory(v2.id)).pinned is True
        v3 = await store.update_memory(v2.id, content="pinned v3")
        assert (await store.get_memory(v3.id)).pinned is True
        # An unpinned memory stays unpinned.
        u = await store.store_memory(Memory(kind=MemoryKind.FACT, content="plain v1"))
        u2 = await store.update_memory(u.id, content="plain v2")
        assert (await store.get_memory(u2.id)).pinned is False

    async def test_recent_pinned_filter(self, store: PostgresStore):
        a = await store.store_memory(Memory(kind=MemoryKind.FACT, content="a"))
        b = await store.store_memory(Memory(kind=MemoryKind.FACT, content="b"))
        await store.pin_memory(b.id)
        assert {m.id for m in await store.get_recent_memories()} == {a.id, b.id}
        assert [m.id for m in await store.get_recent_memories(pinned=True)] == [b.id]
        assert [m.id for m in await store.get_recent_memories(pinned=False)] == [a.id]

    async def test_entity_name_search_is_substring_and_case_blind(self, store: PostgresStore):
        p = await store.create_project(Project(name="ent-q"))
        for name in ("PyTest", "pytest-asyncio", "ruff", "100%_done"):
            await store.track_entity(Entity(name=name, kind=EntityKind.TOOL, project_id=p.id))
        names = {e.name for e in await store.list_entities(project_id=p.id, name_contains="pytest")}
        assert names == {"PyTest", "pytest-asyncio"}
        assert await store.count_entities(project_id=p.id, name_contains="PYTEST") == 2
        # % and _ are text, not patterns.
        assert {e.name for e in await store.list_entities(project_id=p.id, name_contains="%_")} == {"100%_done"}
        assert await store.count_entities(project_id=p.id, name_contains="_") == 1
        assert await store.count_entities(project_id=p.id) == 4

    async def test_search_over_a_list_of_projects(self, store: PostgresStore):
        p1 = await store.create_project(Project(name="ls-a"))
        p2 = await store.create_project(Project(name="ls-b"))
        p3 = await store.create_project(Project(name="ls-c"))
        for p in (p1, p2, p3):
            await store.store_memory(Memory(kind=MemoryKind.FACT, project_id=p.id,
                                            content=f"zebra crossing in {p.name}"))
        got = {r.memory.project_id for r in await store.search_fulltext("zebra", project_id=[p1.id, p3.id])}
        assert got == {p1.id, p3.id}
        assert await store.search_fulltext("zebra", project_id=[]) == []

    async def test_list_sessions_pages_back_and_stays_in_the_owner(self, store: PostgresStore):
        from datetime import timedelta

        from epimneme.tenancy import current_owner, set_current_owner

        mine = current_owner()
        p = await store.create_project(Project(name="sess-list"))
        base = _now() - timedelta(days=10)
        ids = []
        for i in range(5):
            sid = _uid()
            ids.append(sid)
            await store.create_session(Session(id=sid, project_id=p.id, task=f"t{i}",
                                               started_at=base + timedelta(hours=i)))
        async with store.pool.connection() as c:
            await c.execute("INSERT INTO owners (id, name) VALUES ('someone-else', 'someone-else') "
                            "ON CONFLICT (id) DO NOTHING")
            await c.commit()
        set_current_owner("someone-else")
        try:
            theirs = await store.create_project(Project(name="sess-list"))
            await store.create_session(Session(id=_uid(), project_id=theirs.id, task="theirs"))
        finally:
            set_current_owner(mine)

        newest_first = list(reversed(ids))
        page1 = await store.list_sessions(limit=2)
        assert [s["id"] for s in page1] == newest_first[:2]
        assert page1[0]["project_name"] == "sess-list"
        page2 = await store.list_sessions(limit=2, offset=2)
        assert [s["id"] for s in page2] == newest_first[2:4]
        before = await store.list_sessions(limit=10, before=base + timedelta(hours=2))
        assert [s["id"] for s in before] == [ids[1], ids[0]]
        assert all(s["task"] != "theirs" for s in await store.list_sessions(limit=50))
        assert len(await store.list_sessions(limit=50, project_id=p.id)) == 5


# ── Admin UI track C: activity table, reflection runs, diagnostics, boards ───


async def _truncate_ops(store: PostgresStore) -> None:
    async with store.pool.connection() as conn:
        await conn.execute("TRUNCATE activity_events, reflection_runs")
        await conn.commit()


def _event(i: int, **kw) -> dict:
    from datetime import timedelta
    return {"ts": _now() - timedelta(seconds=100 - i), "type": kw.get("type", "write"),
            "summary": f"event {i}", "project": kw.get("project"), "agent": kw.get("agent"),
            "detail": None, "memory_id": None, "owner_id": kw.get("owner_id", "default"),
            "pid": 1}


class TestActivityTable:
    async def test_insert_list_filters_and_paging(self, store: PostgresStore):
        await _truncate_ops(store)
        await store.insert_activity_events(
            [_event(i, project="a" if i % 2 else "b", agent="k1" if i < 5 else "k2")
             for i in range(10)])
        await store.insert_activity_events([_event(99, owner_id="other")])

        rows = await store.list_activity_events("default", limit=500)
        assert len(rows) == 10                        # the other owner's event is not read
        assert rows[0]["summary"] == "event 9"        # newest first
        assert isinstance(rows[0]["ts"], str)

        newest = rows[0]["id"]
        older = await store.list_activity_events("default", before=newest, limit=3)
        assert [r["summary"] for r in older] == ["event 8", "event 7", "event 6"]
        newer = await store.list_activity_events("default", since=rows[2]["id"])
        assert [r["summary"] for r in newer] == ["event 9", "event 8"]

        assert {r["agent"] for r in await store.list_activity_events("default", agent="k1")} == {"k1"}
        only_a = await store.list_activity_events("default", projects_in=["a"])
        assert only_a and {r["project"] for r in only_a} == {"a"}
        assert await store.list_activity_events("default", types=["recall"]) == []

    async def test_prune_keeps_last_rows_and_days(self, store: PostgresStore):
        from datetime import timedelta
        await _truncate_ops(store)
        old = _event(0)
        old["ts"] = _now() - timedelta(days=30)
        await store.insert_activity_events([old] + [_event(i) for i in range(1, 8)])
        await store.prune_activity_events(keep_rows=100, keep_days=14)
        assert len(await store.list_activity_events("default")) == 7     # the 30-day-old one went
        await store.prune_activity_events(keep_rows=3, keep_days=14)
        rows = await store.list_activity_events("default")
        assert [r["summary"] for r in rows] == ["event 7", "event 6", "event 5"]

    async def test_stats(self, store: PostgresStore):
        await _truncate_ops(store)
        await store.insert_activity_events([_event(i, type="write" if i < 3 else "recall") for i in range(5)])
        s = await store.activity_stats("default")
        assert s["kept"] == 5 and s["last_hour"] == 5
        assert s["by_type_24h"] == {"write": 3, "recall": 2}
        assert s["oldest"]

    async def test_bus_writes_through_and_survives_a_failing_store(self, store: PostgresStore):
        from epimneme.activity import ActivityBus, set_current_agent
        await _truncate_ops(store)
        bus = ActivityBus()
        bus._store = store                       # attach without the timer task
        token = set_current_agent("agent-x")
        try:
            await bus.emit("write", "stored one", project="p")
        finally:
            from epimneme.activity import _current_agent
            _current_agent.reset(token)
        assert await bus.flush() == 1
        from epimneme.tenancy import DEFAULT_OWNER_ID
        rows = await store.list_activity_events(DEFAULT_OWNER_ID)
        assert rows[0]["agent"] == "agent-x" and rows[0]["project"] == "p"

        class Broken:
            async def insert_activity_events(self, batch):
                raise RuntimeError("database down")
        bus._store = Broken()
        await bus.emit("write", "lost")          # must not raise
        assert await bus.flush() == 0
        assert bus.writer_stats()["dropped"] == 1


class TestReflectionRuns:
    async def test_history_round_trip(self, store: PostgresStore):
        await _truncate_ops(store)
        import psycopg
        from epimneme.stores.ops import _REFLECTION_LOCK_KEY
        rid = await store.start_reflection_run("manual", 42)
        # "running" means a worker holds the reflection lock (review 2026-12-20).
        async with await psycopg.AsyncConnection.connect(store.dsn, autocommit=True) as lk:
            await lk.execute("SELECT pg_advisory_lock(%s)", (_REFLECTION_LOCK_KEY,))
            runs = await store.list_reflection_runs()
            assert runs[0]["running"] is True and runs[0]["trigger"] == "manual"
            await lk.execute("SELECT pg_advisory_unlock(%s)", (_REFLECTION_LOCK_KEY,))
        await store.finish_reflection_run(rid, {"gc_obsoleted": 2, "consolidated": 1,
                                                "conflicts_resolved": 0, "error": None,
                                                "started_at": "2026-12-20T00:00:00+00:00",
                                                "finished_at": "2026-12-20T00:00:05+00:00",
                                                "duration_seconds": 5.0, "log": ""})
        runs = await store.list_reflection_runs()
        assert runs[0]["running"] is False
        assert runs[0]["gc_obsoleted"] == 2 and runs[0]["pid"] == 42

    async def test_history_is_capped(self, store: PostgresStore):
        await _truncate_ops(store)
        for _ in range(5):
            rid = await store.start_reflection_run("scheduled", 1)
            await store.finish_reflection_run(rid, {}, keep=3)
        assert len(await store.list_reflection_runs(limit=50)) == 3

    async def test_a_run_that_never_finished_is_a_failure(self, store: PostgresStore):
        await _truncate_ops(store)
        rid = await store.start_reflection_run("scheduled", 1)
        async with store.pool.connection() as conn:
            await conn.execute("UPDATE reflection_runs SET started_at = NOW() - INTERVAL '1 day' WHERE id = %s", (rid,))
            await conn.commit()
        run = (await store.list_reflection_runs())[0]
        assert run["running"] is False and "did not finish" in run["error"]

    async def test_scheduler_persists_and_reads_back(self, store: PostgresStore):
        from unittest.mock import MagicMock, patch
        from epimneme.core.config import EngramConfig
        from epimneme.reflection import ReflectionResult
        from epimneme.scheduler import ReflectionScheduler
        await _truncate_ops(store)
        mgr = MagicMock()
        mgr.config = EngramConfig(pg_host="x", pg_user="x", pg_password="x", pg_database="x",
                                  embeddings_enabled=False)
        mgr.store = store
        with patch("epimneme.scheduler.ReflectionEngine") as engine:
            async def run():
                return ReflectionResult(gc_obsoleted=4, started_at=_now(), finished_at=_now())
            engine.return_value.run = run
            await ReflectionScheduler(mgr, persist=True).run_now()
        # A new scheduler (a restart, or another worker) reads the same history.
        status = await ReflectionScheduler(mgr, persist=True).get_status_shared()
        assert status["history_source"] == "database"
        assert status["last_run"]["gc_obsoleted"] == 4
        assert status["last_run"]["trigger"] == "manual"
        assert len(status["history"]) == 1


class TestDatabaseDiagnostics:
    async def test_reports_version_size_and_vector_width(self, store: PostgresStore):
        d = await store.database_diagnostics()
        assert d["version"].split(".")[0].isdigit()
        assert d["size_bytes"] > 0
        assert d["name"] == _TEST_DB
        assert d["embedding_column_dim"] == 384
        assert d["pgvector"]


async def _msg(store: PostgresStore, project_id: str, tags: list, content: str = "hello",
               subject: str | None = None, at: int = 0, written_by: str | None = None):
    from datetime import timedelta
    m = Memory(kind=MemoryKind.OBSERVATION, content=content, subject=subject,
               project_id=project_id, tags=tags, written_by=written_by,
               created_at=datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(minutes=at))
    return await store.store_memory(m)


class TestBoardThreadIndex:
    async def _board(self, store):
        p = await store.create_project(Project(name="board", log_mode=True))
        await _msg(store, p.id, ["msg", "thread:alpha", "from:a", "to:b", "kind:question"],
                   content="\n  first line of alpha\nmore", at=0)
        await _msg(store, p.id, ["msg", "thread:alpha", "from:b", "to:a", "kind:ack"],
                   subject="Alpha subject", at=1)
        await _msg(store, p.id, ["msg", "thread:alpha", "from:a", "to:b", "to:c"], at=2)
        await _msg(store, p.id, ["msg", "thread:beta", "from:c", "to:a", "done", "file:x/y.tar"], at=3)
        await _msg(store, p.id, ["msg", "thread:beta", "from:a", "to:c"], at=4)
        await _msg(store, p.id, ["msg", "from:z", "to:all"], content="no thread", at=5)
        await _msg(store, p.id, ["note", "thread:alpha"], at=6)            # not a message
        return p

    async def test_threads_are_read_like_boards_model(self, store: PostgresStore):
        p = await self._board(store)
        idx = await store.board_threads(p.id)
        assert idx["total"] == 3 and idx["messages"] == 6 and idx["open"] == 2
        by = {t["slug"]: t for t in idx["threads"]}
        assert [t["slug"] for t in idx["threads"]] == ["-", "beta", "alpha"]   # latest first

        a = by["alpha"]
        assert a["count"] == 3 and a["done"] is False and a["after_done"] == 0
        assert a["waits"] == ["b", "c"] and a["last_from"] == "a"
        assert a["people"] == ["a", "b", "c"]
        assert a["subject"] == "Alpha subject"     # the latest non-empty subject
        assert a["kind"] is None and a["has_file"] is False
        assert a["first_at"] < a["last_at"]

        b = by["beta"]
        assert b["done"] is True and b["after_done"] == 1 and b["waits"] == []
        assert b["has_file"] is True

        n = by["-"]
        assert n["subject"] == "no thread" and n["waits"] == ["all"]

    async def test_first_line_when_no_subject(self, store: PostgresStore):
        p = await store.create_project(Project(name="board", log_mode=True))
        await _msg(store, p.id, ["msg", "thread:t", "from:a", "to:b"], content="\n\n  Hi there  \nrest")
        idx = await store.board_threads(p.id)
        assert idx["threads"][0]["subject"] == "Hi there"

    async def test_filters_paging_and_waiting(self, store: PostgresStore):
        p = await self._board(store)
        assert [t["slug"] for t in (await store.board_threads(p.id, state="open"))["threads"]] == ["-", "alpha"]
        assert [t["slug"] for t in (await store.board_threads(p.id, state="done"))["threads"]] == ["beta"]
        assert [t["slug"] for t in (await store.board_threads(p.id, wait="c"))["threads"]] == ["alpha"]
        assert [t["slug"] for t in (await store.board_threads(p.id, thread="beta"))["threads"]] == ["beta"]
        page = await store.board_threads(p.id, limit=1, offset=1)
        assert page["total"] == 3 and [t["slug"] for t in page["threads"]] == ["beta"]
        waiting = {w["name"]: w["count"] for w in page["waiting"]}
        assert waiting == {"all": 1, "b": 1, "c": 1}

    async def test_empty_board(self, store: PostgresStore):
        p = await store.create_project(Project(name="board", log_mode=True))
        idx = await store.board_threads(p.id)
        assert idx == {"threads": [], "total": 0, "messages": 0, "open": 0, "waiting": []}

    async def test_messages_of_one_thread(self, store: PostgresStore):
        p = await self._board(store)
        rows = await store.board_messages(p.id, "alpha")
        assert [r["tags"][-1] for r in rows][:1] == ["kind:question"]
        assert len(rows) == 3
        assert [r["created_at"] for r in rows] == sorted(r["created_at"] for r in rows)
        assert [r["content"] for r in await store.board_messages(p.id, "-")] == ["no thread"]
        assert len(await store.board_messages(p.id, "alpha", limit=2, offset=2)) == 1
        assert await store.board_messages(p.id, "nope") == []


# ── Reflection keeps to one project at a time (found 2026-12-20) ─────────────


class TestReflectionStaysInOneProject:
    async def test_consolidation_never_crosses_projects_or_touches_boards(self, store: PostgresStore):
        """The old "memories with no project" pass called find_similar_clusters
        with project_id=None, which since owners means every project of the
        owner: it pooled a board's messages and other projects' memories into
        one cluster. Each cluster must now come from a single project, and a
        log-mode project is never clustered."""
        from unittest.mock import AsyncMock, MagicMock

        from epimneme.reflection import ReflectionConfig, ReflectionEngine

        vec = [0.0] * 384
        vec[7] = 1.0   # a direction no other test uses
        board = await store.create_project(Project(name="refl-board", log_mode=True))
        pa = await store.create_project(Project(name="refl-a"))
        pb = await store.create_project(Project(name="refl-b"))
        seeded = {}
        for p, n in ((board, 4), (pa, 2), (pb, 2)):
            for i in range(n):
                m = await store.store_memory(
                    Memory(kind=MemoryKind.OBSERVATION, project_id=p.id,
                           content=f"refl {p.name} note {i}", tags=["msg", "thread:t"]),
                    embedding=vec)
                seeded[m.id] = p.id

        mgr = MagicMock()
        mgr.store = store
        engine = ReflectionEngine(mgr, ReflectionConfig())
        seen: list[list[Memory]] = []

        async def record(cluster, project_id):
            seen.append(cluster)
            return False
        engine._merge_cluster = AsyncMock(side_effect=record)
        await engine._phase_consolidate()

        ours = [[m for m in c if m.id in seeded] for c in seen]
        ours = [c for c in ours if c]
        for c in ours:
            assert len({seeded[m.id] for m in c}) == 1, "a cluster crossed projects"
            assert all(seeded[m.id] != board.id for m in c), "a board was clustered"
        # Two per normal project is below the default cluster size of 3, and
        # the board is skipped, so none of these may be clustered at all.
        assert ours == []

    async def test_only_one_worker_runs_a_cycle(self, store: PostgresStore):
        """Each worker has its own scheduler; the advisory lock lets one cycle
        run at a time across them. A second scheduler skips while one runs."""
        import asyncio
        from unittest.mock import MagicMock, patch
        from epimneme.core.config import EngramConfig
        from epimneme.reflection import ReflectionResult
        from epimneme.scheduler import ReflectionScheduler
        await _truncate_ops(store)
        mgr = MagicMock()
        mgr.config = EngramConfig(pg_host="x", pg_user="x", pg_password="x", pg_database="x",
                                  embeddings_enabled=False)
        mgr.store = store
        inside, release = asyncio.Event(), asyncio.Event()
        with patch("epimneme.scheduler.ReflectionEngine") as engine:
            async def run():
                inside.set()
                await release.wait()
                return ReflectionResult(gc_obsoleted=1, started_at=_now(), finished_at=_now())
            engine.return_value.run = run
            first = asyncio.create_task(ReflectionScheduler(mgr, persist=True).run_now("scheduled"))
            await asyncio.wait_for(inside.wait(), 5)
            second = await ReflectionScheduler(mgr, persist=True).run_now("scheduled")
            assert "another worker" in (second.error or "")
            release.set()
            assert (await first).error is None
            # The lock is free again afterwards.
            inside.clear(); release.set()
            assert (await ReflectionScheduler(mgr, persist=True).run_now()).error is None
        assert len(await store.list_reflection_runs()) == 2   # the skipped one is not recorded



# ── Fable review 2026-12-20: fixes ───────────────────────────────────────────


class TestReviewFixes20261220:
    async def test_keys_of_another_owner_cannot_be_cycled_revoked_or_rescoped(self, store: PostgresStore):
        from epimneme.tenancy import ALL_OWNERS, reset_current_owner, set_current_owner
        async with store.pool.connection() as conn:
            for o in ("rv-owner-a", "rv-owner-b"):
                await conn.execute("INSERT INTO owners (id, name) VALUES (%s, %s) "
                                   "ON CONFLICT (id) DO NOTHING", (o, o))
            await conn.commit()
        raw = await store.create_api_key(name="rv-a-admin", role="admin", owner_id="rv-owner-a")
        tok = set_current_owner("rv-owner-b")
        try:
            assert await store.cycle_api_key("rv-a-admin") is None
            assert await store.revoke_api_key("rv-a-admin") is False
            assert await store.update_api_key("rv-a-admin", role="agent", projects=["x"]) is None
        finally:
            reset_current_owner(tok)
        info = await store.validate_api_key(raw)
        assert info and info["role"] == "admin"            # untouched, still valid
        tok = set_current_owner("rv-owner-a")
        try:
            new = await store.cycle_api_key("rv-a-admin")   # its own owner can
            assert new and await store.validate_api_key(raw) is None
        finally:
            reset_current_owner(tok)
        # The operator's CLI acts across owners.
        assert await store.revoke_api_key("rv-a-admin", owner_id=ALL_OWNERS) is True

    async def test_forced_group_delete_takes_members_out_in_one_step(self, store: PostgresStore):
        await store.create_key_group("rv-force", ["p1"])
        raw = await store.create_api_key(name="rv-force-k", role="agent", projects=["own"])
        await store.set_api_key_group("rv-force-k", "rv-force")
        r = await store.delete_key_group("rv-force", force=True)
        assert r["deleted"] and r["members_taken_out"] == ["rv-force-k"]
        assert await store.get_key_group("rv-force") is None
        info = await store.validate_api_key(raw)
        assert info["projects"] == ["own"] and not info.get("group_name")

    async def test_hard_delete_and_purge_take_activity_previews_with_them(self, store: PostgresStore):
        await _truncate_ops(store)
        a = await store.store_memory(Memory(kind=MemoryKind.FACT, content="secret a"))
        b = await store.store_memory(Memory(kind=MemoryKind.FACT, content="secret b"))
        c = await store.store_memory(Memory(kind=MemoryKind.FACT, content="kept c"))
        await store.insert_activity_events([
            {**_event(1), "detail": "secret a", "memory_id": a.id},
            {**_event(2), "detail": "secret b", "memory_id": b.id},
            {**_event(3), "detail": "kept c", "memory_id": c.id},
        ])
        assert await store.hard_delete_memory(a.id)
        await store.mark_obsolete(b.id)
        await store.purge_obsolete_memories()
        async with store.pool.connection() as conn:
            left = [r["detail"] for r in await (await conn.execute(
                "SELECT detail FROM activity_events ORDER BY id")).fetchall()]
        assert left == ["kept c"]

    async def test_pinned_memories_are_never_clustered(self, store: PostgresStore):
        p = await store.create_project(Project(name="rv-pin-cluster"))
        vec = [0.0] * 384
        vec[11] = 1.0
        ms = [await store.store_memory(Memory(kind=MemoryKind.FACT, project_id=p.id,
                                              content=f"pin cluster {i}"), embedding=vec)
              for i in range(3)]
        assert len(await store.find_similar_clusters(p.id, min_cluster_size=3)) == 1
        await store.pin_memory(ms[0].id)
        assert await store.find_similar_clusters(p.id, min_cluster_size=3) == []

    async def test_an_unfinished_run_with_no_lock_holder_is_not_running(self, store: PostgresStore):
        import psycopg
        from epimneme.stores.ops import _REFLECTION_LOCK_KEY
        await _truncate_ops(store)
        await store.start_reflection_run("scheduled", 1)     # its worker was killed
        runs = await store.list_reflection_runs()
        assert runs[0]["running"] is False and "did not finish" in runs[0]["error"]
        async with await psycopg.AsyncConnection.connect(store.dsn, autocommit=True) as conn:
            await conn.execute("SELECT pg_advisory_lock(%s)", (_REFLECTION_LOCK_KEY,))
            assert (await store.list_reflection_runs())[0]["running"] is True
            await conn.execute("SELECT pg_advisory_unlock(%s)", (_REFLECTION_LOCK_KEY,))
        assert (await store.list_reflection_runs())[0]["running"] is False
