"""Tests for engram.server — HTTP integration tests via httpx AsyncClient.

Uses the async_client fixture from conftest.py which wires up:
  - A mock MemoryManager (no real DB)
  - Admin auth by default (overrides get_auth / require_admin)
  - httpx AsyncClient talking to the FastAPI app via ASGI transport
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from epimneme.core.models import (
    ContextBundle,
    Entity,
    EntityKind,
    EntityResult,
    Memory,
    MemoryKind,
    MemoryResult,
    Project,
    Relationship,
)
from epimneme.tenancy import DEFAULT_OWNER_ID


# ── Helpers ──────────────────────────────────────────────────────────────────


def _mem(content="test", kind=MemoryKind.FACT, **kw) -> Memory:
    return Memory(kind=kind, content=content, **kw)


def _proj(name="test-proj") -> Project:
    return Project(name=name, description="test", path="/tmp")


def _ent(name="auth.py", kind=EntityKind.FILE) -> Entity:
    return Entity(name=name, kind=kind)


def _own(mock_manager, project_name="test-proj", owner_id=DEFAULT_OWNER_ID):
    """Arrange a by-id lookup: the memory exists, in a project with this owner.

    The by-id routes resolve memory → project → owner before acting, so a
    mocked store has to answer all three.
    """
    proj = Project(name=project_name, owner_id=owner_id)
    mock_manager.store.get_memory.return_value = _mem("existing", project_id=proj.id)
    mock_manager.store.get_project_by_id.return_value = proj
    return proj


# ── Health ───────────────────────────────────────────────────────────────────


class TestHealth:
    @pytest.mark.asyncio
    async def test_health_ok(self, async_client, mock_store):
        mock_store.get_memory_count.return_value = 10
        mock_store.get_vector_count.return_value = 8
        mock_store.list_entities.return_value = []
        mock_store.list_projects.return_value = []

        resp = await async_client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "healthy"
        assert "version" in data
        assert data["memories"] == 10


# ── Dashboard ────────────────────────────────────────────────────────────────


class TestDashboard:
    @pytest.mark.asyncio
    async def test_dashboard_returns_html(self, async_client):
        resp = await async_client.get("/ui/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]


# ── Sessions API ─────────────────────────────────────────────────────────────


class TestSessionsAPI:
    @pytest.mark.asyncio
    async def test_session_start(self, async_client, mock_manager):
        bundle = ContextBundle(
            session_id="sid-123",
            project=_proj("p"),
        )
        mock_manager.session_start = AsyncMock(return_value=bundle)

        resp = await async_client.post("/api/sessions/start", json={
            "project": "p",
            "task": "fix bugs",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "started"
        assert data["session_id"] == "sid-123"

    @pytest.mark.asyncio
    async def test_session_end(self, async_client, mock_manager):
        mock_manager.session_end = AsyncMock(return_value="Session abc ended")

        resp = await async_client.post("/api/sessions/end", json={
            "session_id": "abc",
            "summary": "Done with task",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ended"


# ── Memories API ─────────────────────────────────────────────────────────────


class TestMemoriesAPI:
    @pytest.mark.asyncio
    async def test_create_memory(self, async_client, mock_manager):
        mem = _mem("New fact")
        from epimneme.core.models import RememberResult
        mock_manager.remember = AsyncMock(return_value=RememberResult(memory=mem))

        resp = await async_client.post("/api/memories", json={
            "content": "New fact",
            "kind": "fact",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["kind"] == "fact"
        assert "id" in data

    @pytest.mark.asyncio
    async def test_create_memory_dedup(self, async_client, mock_manager):
        mock_manager.remember = AsyncMock(return_value="Near-duplicate of memory abc")

        resp = await async_client.post("/api/memories", json={
            "content": "Duplicate fact",
            "kind": "fact",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "deduplicated"

    @pytest.mark.asyncio
    async def test_search_memories(self, async_client, mock_manager):
        mem = _mem("Found result")
        mr = MemoryResult(memory=mem, score=0.9, source="semantic")
        mock_manager.recall = AsyncMock(return_value=[mr])

        resp = await async_client.get("/api/memories/search", params={"query": "test"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 1
        assert data["results"][0]["content"] == "Found result"

    @pytest.mark.asyncio
    async def test_search_deep(self, async_client, mock_manager):
        bundle = ContextBundle()
        mock_manager.get_context = AsyncMock(return_value=bundle)

        resp = await async_client.get("/api/memories/search", params={
            "query": "test",
            "deep": "true",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "context" in data

    @pytest.mark.asyncio
    async def test_update_memory(self, async_client, mock_manager):
        _own(mock_manager)
        updated = _mem("Updated content")
        updated.version = 2
        updated.version_of = "orig-id"
        mock_manager.update_memory = AsyncMock(return_value=updated)

        resp = await async_client.put("/api/memories/some-id", json={
            "content": "Updated content",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["version"] == 2

    @pytest.mark.asyncio
    async def test_update_memory_rejects_another_owners_id(
        self, async_client, mock_manager
    ):
        """A by-id route used to act on any id in the installation.

        404, not 403: confirming that someone else's id exists is the leak.
        """
        _own(mock_manager, owner_id="99999999-9999-9999-9999-999999999999")
        mock_manager.update_memory = AsyncMock(return_value=_mem("leaked"))

        resp = await async_client.put("/api/memories/theirs", json={"content": "x"})
        assert resp.status_code == 404
        mock_manager.update_memory.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_rejects_a_project_the_key_lacks(
        self, async_client, mock_manager, agent_auth
    ):
        from epimneme.auth import get_auth
        from epimneme.server import app

        _own(mock_manager, project_name="not-granted")
        app.dependency_overrides[get_auth] = lambda: agent_auth
        try:
            resp = await async_client.delete("/api/memories/abc")
            assert resp.status_code == 404
        finally:
            app.dependency_overrides.pop(get_auth, None)

    @pytest.mark.asyncio
    async def test_update_memory_not_found(self, async_client, mock_manager):
        mock_manager.update_memory = AsyncMock(return_value=None)

        resp = await async_client.put("/api/memories/bad-id", json={
            "content": "Anything",
        })
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_memory_versions(self, async_client, mock_manager):
        _own(mock_manager)
        v1 = _mem("v1")
        v1.version = 1
        v2 = _mem("v2")
        v2.version = 2
        mock_manager.get_memory_versions = AsyncMock(return_value=[v1, v2])

        resp = await async_client.get("/api/memories/some-id/versions")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["versions"]) == 2

    @pytest.mark.asyncio
    async def test_delete_memory(self, async_client, mock_manager):
        _own(mock_manager)
        mock_manager.forget = AsyncMock(return_value="Memory abc marked obsolete")

        resp = await async_client.delete("/api/memories/abc")
        assert resp.status_code == 200
        data = resp.json()
        assert "obsolete" in data["message"]


# ── Projects API ─────────────────────────────────────────────────────────────


class TestProjectsAPI:
    @pytest.mark.asyncio
    async def test_list_projects(self, async_client, mock_manager):
        mock_manager.list_projects = AsyncMock(return_value=[_proj("a"), _proj("b")])

        resp = await async_client.get("/api/projects")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["projects"]) == 2

    @pytest.mark.asyncio
    async def test_create_project(self, async_client, mock_manager):
        proj = _proj("new")
        mock_manager.create_project = AsyncMock(return_value=proj)

        resp = await async_client.post("/api/projects", json={"name": "new"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "new"

    @pytest.mark.asyncio
    async def test_project_status(self, async_client, mock_manager):
        proj = _proj("p")
        mock_manager.get_project = AsyncMock(return_value=proj)
        mock_manager.project_status = AsyncMock(return_value={
            "project": proj.model_dump(),
            "memory_count": 5,
            "entity_count": 3,
            "open_issues": 1,
            "last_session": None,
            "recent_decisions": [],
            "entities_by_kind": {"file": 2, "module": 1},
        })

        resp = await async_client.get("/api/projects/p/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["memory_count"] == 5


# ── Entities API ─────────────────────────────────────────────────────────────


class TestEntitiesAPI:
    @pytest.mark.asyncio
    async def test_list_entities(self, async_client, mock_store):
        mock_store.get_project.return_value = None
        mock_store.list_entities.return_value = [
            _ent("a.py", EntityKind.FILE),
            _ent("b.py", EntityKind.FILE),
        ]

        resp = await async_client.get("/api/entities")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 2

    @pytest.mark.asyncio
    async def test_track_entity(self, async_client, mock_manager):
        ent = _ent("new.py")
        mock_manager.track_entity = AsyncMock(return_value=ent)

        resp = await async_client.post("/api/entities", json={
            "name": "new.py",
            "kind": "file",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "new.py"

    @pytest.mark.asyncio
    async def test_relate_entities(self, async_client, mock_manager):
        mock_manager.relate_entities = AsyncMock(return_value="a --[uses]--> b")

        resp = await async_client.post("/api/entities/relate", json={
            "from_entity": "a",
            "relation": "uses",
            "to_entity": "b",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "uses" in data["message"]
        assert mock_manager.relate_entities.call_args.kwargs["project_name"] is None

    @pytest.mark.asyncio
    async def test_relate_passes_the_project(self, async_client, mock_manager):
        mock_manager.relate_entities = AsyncMock(return_value="a --[uses]--> b")
        resp = await async_client.post("/api/entities/relate", json={
            "from_entity": "a", "relation": "uses", "to_entity": "b", "project": "saturn"})
        assert resp.status_code == 200
        assert mock_manager.relate_entities.call_args.kwargs["project_name"] == "saturn"

    @pytest.mark.asyncio
    async def test_relate_refuses_a_project_the_key_lacks(self, async_client, mock_manager):
        from epimneme.auth import AuthContext, get_auth
        from epimneme.server import app
        mock_manager.relate_entities = AsyncMock(return_value="x")
        app.dependency_overrides[get_auth] = lambda: AuthContext(
            name="scoped", role="agent", projects=["emu"], source="api_key")
        one = await async_client.post("/api/entities/relate", json={
            "from_entity": "a", "relation": "uses", "to_entity": "b", "project": "delta-it"})
        bulk = await async_client.post("/api/bulk/relationships", json={"project": "emu", "relationships": [
            {"from_entity": "a", "relation": "r", "to_entity": "b"},
            {"from_entity": "c", "relation": "r", "to_entity": "d", "project": "delta-it"}]})
        assert one.status_code == 403
        assert bulk.status_code == 403
        mock_manager.relate_entities.assert_not_called()      # a refused batch writes nothing

    @pytest.mark.asyncio
    async def test_explore_entity(self, async_client, mock_manager):
        ent = _ent("auth")
        rel = Relationship(from_entity="auth", to_entity="db", relation="uses")
        mock_manager.explore_entity = AsyncMock(
            return_value=[EntityResult(entity=ent, relationships=[rel])]
        )

        resp = await async_client.get("/api/entities/auth/explore")
        assert resp.status_code == 200
        data = resp.json()
        assert data["entity"] == "auth"
        assert len(data["connections"]) == 1


# ── Graph API ────────────────────────────────────────────────────────────────


class TestGraphAPI:
    @pytest.mark.asyncio
    async def test_entity_graph(self, async_client, mock_store):
        mock_store.get_graph_data.return_value = {
            "nodes": [{"id": "1", "name": "auth", "kind": "module"}],
            "edges": [],
        }

        resp = await async_client.get("/api/graph/entities")
        assert resp.status_code == 200
        data = resp.json()
        assert "nodes" in data

    @pytest.mark.asyncio
    async def test_similarity_graph(self, async_client, mock_store):
        mock_store.get_similarity_graph.return_value = {
            "nodes": [],
            "edges": [],
        }

        resp = await async_client.get("/api/graph/similarity")
        assert resp.status_code == 200
        data = resp.json()
        assert "nodes" in data


# ── Stats API ────────────────────────────────────────────────────────────────


class TestStatsAPI:
    @pytest.mark.asyncio
    async def test_stats(self, async_client, mock_manager):
        mock_manager.stats = AsyncMock(return_value={
            "total_memories": 100,
            "total_vectors": 80,
            "total_entities": 50,
            "total_projects": 3,
            "embeddings_enabled": True,
        })
        mock_manager.list_projects = AsyncMock(return_value=[_proj("a")])

        resp = await async_client.get("/api/stats")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_memories"] == 100
        assert "version" in data

    @pytest.mark.asyncio
    async def test_detailed_stats(self, async_client, mock_store):
        mock_store.get_detailed_stats.return_value = {
            "total_memories": 100,
            "memories_by_kind": {"fact": 50, "decision": 30},
        }

        resp = await async_client.get("/api/stats/detailed")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_memories"] == 100


# ── Admin API ────────────────────────────────────────────────────────────────


class TestAdminAPI:
    @pytest.mark.asyncio
    async def test_create_key(self, async_client, mock_store):
        mock_store.create_api_key.return_value = "engram_new_key_abc123"

        resp = await async_client.post("/api/admin/keys", json={
            "name": "test-key",
            "role": "agent",
            "projects": ["proj-a"],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["key"] == "engram_new_key_abc123"
        assert data["name"] == "test-key"

    @pytest.mark.asyncio
    async def test_list_keys(self, async_client, mock_store):
        mock_store.list_api_keys.return_value = [
            {"name": "k1", "role": "agent", "key_hash": "xxx"},
            {"name": "k2", "role": "admin", "key_hash": "yyy"},
        ]

        resp = await async_client.get("/api/admin/keys")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["keys"]) == 2
        # key_hash should be stripped
        for k in data["keys"]:
            assert "key_hash" not in k

    @pytest.mark.asyncio
    async def test_revoke_key(self, async_client, mock_store):
        mock_store.revoke_api_key.return_value = True

        resp = await async_client.delete("/api/admin/keys/test-key")
        assert resp.status_code == 200
        data = resp.json()
        assert "revoked" in data["message"]

    @pytest.mark.asyncio
    async def test_revoke_key_not_found(self, async_client, mock_store):
        mock_store.revoke_api_key.return_value = False

        resp = await async_client.delete("/api/admin/keys/nonexistent")
        assert resp.status_code == 404


# ── UI v2: agents and admin (group editing, aliases, runs-on, owners) ────────


class TestAgentsAdminAPI:
    """Routes behind Agents & groups, Keys, Overview and Owners. The store
    scopes every call to the caller's owner; these check the route rules."""

    @staticmethod
    def _as_agent():
        from epimneme.auth import AuthContext, get_auth, require_admin
        from epimneme.server import app

        async def _agent():
            return AuthContext(name="deepseek-pc", role="agent", projects=["emu"], source="api_key")
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides[get_auth] = _agent

    @pytest.mark.asyncio
    async def test_replace_group_projects(self, async_client, mock_store):
        mock_store.edit_key_group_projects.return_value = ["emu", "saturn"]
        resp = await async_client.put("/api/admin/groups/emu-agents/projects",
                                      json={"projects": ["emu", "saturn"]})
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"name": "emu-agents", "projects": ["emu", "saturn"]}
        assert mock_store.edit_key_group_projects.call_args.kwargs == {"replace": ["emu", "saturn"]}

    @pytest.mark.asyncio
    async def test_add_and_remove_group_projects(self, async_client, mock_store):
        mock_store.edit_key_group_projects.return_value = ["emu", "n64"]
        resp = await async_client.patch("/api/admin/groups/emu-agents/projects",
                                        json={"add": ["n64"], "remove": ["saturn"]})
        assert resp.status_code == 200
        assert mock_store.edit_key_group_projects.call_args.kwargs == {"add": ["n64"], "remove": ["saturn"]}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["*", "__global__", "global-x", "", "two words"])
    async def test_group_cannot_hold_wildcard_or_reserved(self, async_client, mock_store, bad):
        for method, body in (("put", {"projects": [bad]}), ("patch", {"add": [bad]})):
            resp = await getattr(async_client, method)("/api/admin/groups/g/projects", json=body)
            assert resp.status_code == 400, (method, bad)
        mock_store.edit_key_group_projects.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_group_is_404(self, async_client, mock_store):
        mock_store.edit_key_group_projects.return_value = None
        mock_store.get_key_group.return_value = None
        mock_store.rename_key_group.return_value = None
        mock_store.delete_key_group.return_value = None
        assert (await async_client.put("/api/admin/groups/nope/projects", json={"projects": []})).status_code == 404
        assert (await async_client.get("/api/admin/groups/nope")).status_code == 404
        assert (await async_client.put("/api/admin/groups/nope/name", json={"name": "x"})).status_code == 404
        assert (await async_client.delete("/api/admin/groups/nope")).status_code == 404

    @pytest.mark.asyncio
    async def test_rename_group(self, async_client, mock_store):
        from unittest.mock import patch
        from epimneme.handoff import HandoffConfig

        mock_store.rename_key_group.return_value = True
        cfg = HandoffConfig(key_buckets={"emu-agents": "handoff-emu"})
        with patch("epimneme.handoff._config", cfg):
            resp = await async_client.put("/api/admin/groups/emu-agents/name", json={"name": "emu-crew"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["name"] == "emu-crew" and body["renamed"] is True
        assert "handoff-emu" in body["handoff_note"]     # the bucket map is not carried over silently

    @pytest.mark.asyncio
    async def test_rename_taken_or_bad_name(self, async_client, mock_store):
        mock_store.rename_key_group.return_value = False
        assert (await async_client.put("/api/admin/groups/a/name", json={"name": "b"})).status_code == 409
        assert (await async_client.put("/api/admin/groups/a/name", json={"name": "b c"})).status_code == 400

    @pytest.mark.asyncio
    async def test_delete_group_refused_while_keys_are_in_it(self, async_client, mock_store):
        mock_store.delete_key_group.return_value = {"deleted": False, "members": ["deepseek-pc", "gaming-pc"]}
        resp = await async_client.delete("/api/admin/groups/emu-agents")
        assert resp.status_code == 409
        body = resp.json()
        assert body["members"] == ["deepseek-pc", "gaming-pc"]
        assert "deepseek-pc" in body["detail"] and "gaming-pc" in body["detail"]

    @pytest.mark.asyncio
    async def test_delete_empty_group(self, async_client, mock_store):
        mock_store.delete_key_group.return_value = {"deleted": True, "revoked_members": ["old"]}
        resp = await async_client.delete("/api/admin/groups/emu-agents")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True

    @pytest.mark.asyncio
    async def test_runs_on_set_and_clear(self, async_client, mock_store):
        mock_store.set_api_key_runs_on.return_value = True
        resp = await async_client.put("/api/admin/keys/gaming-pc/runs-on", json={"runs_on": "  gaming-pc, WSL "})
        assert resp.status_code == 200
        assert resp.json() == {"name": "gaming-pc", "runs_on": "gaming-pc, WSL"}
        resp = await async_client.put("/api/admin/keys/gaming-pc/runs-on", json={"runs_on": ""})
        assert resp.json()["runs_on"] is None
        assert mock_store.set_api_key_runs_on.call_args.args == ("gaming-pc", None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("note", [
        "engram_abcdef",                                   # a key's prefix
        "token " + "A1b2C3d4" * 5,                         # a long unbroken token
        "x" * 121,                                         # too long
        "line\nbreak",                                     # control character
    ])
    async def test_runs_on_refuses_what_looks_like_a_secret(self, async_client, mock_store, note):
        resp = await async_client.put("/api/admin/keys/k/runs-on", json={"runs_on": note})
        assert resp.status_code == 400
        mock_store.set_api_key_runs_on.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_on_unknown_key(self, async_client, mock_store):
        mock_store.set_api_key_runs_on.return_value = False
        resp = await async_client.put("/api/admin/keys/nope/runs-on", json={"runs_on": "pc"})
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_aliases(self, async_client, mock_store):
        from datetime import datetime, timezone
        mock_store.list_key_aliases.return_value = [
            {"alias": "coordinator", "key": "coordinator-emu",
             "last_used": datetime(2026, 12, 20, tzinfo=timezone.utc), "revoked_at": None}]
        resp = await async_client.get("/api/admin/key-aliases")
        assert resp.json() == {"aliases": [{"alias": "coordinator", "key": "coordinator-emu",
                                            "last_used": "2026-12-20T00:00:00+00:00", "revoked": False}]}
        mock_store.set_key_alias.return_value = {"alias": "coordinator", "key": "coordinator-emu"}
        resp = await async_client.put("/api/admin/key-aliases/coordinator", json={"key": "coordinator-emu"})
        assert resp.status_code == 200
        mock_store.set_key_alias.return_value = None
        resp = await async_client.put("/api/admin/key-aliases/coordinator", json={"key": "nope"})
        assert resp.status_code == 404
        resp = await async_client.put("/api/admin/key-aliases/bad%20name", json={"key": "k"})
        assert resp.status_code == 400
        mock_store.delete_key_alias.return_value = False
        assert (await async_client.delete("/api/admin/key-aliases/gone")).status_code == 404

    @pytest.mark.asyncio
    async def test_owners_lists_only_the_callers_owner(self, async_client, mock_store):
        mock_store.owner_summary.return_value = {
            "id": DEFAULT_OWNER_ID, "name": "default", "created_at": None, "projects": 3,
            "keys": 5, "live_keys": 4, "groups": 2, "memories": 10}
        resp = await async_client.get("/api/admin/owners")
        assert resp.status_code == 200
        body = resp.json()
        assert body["scope"] == "yours"
        assert [o["id"] for o in body["owners"]] == [DEFAULT_OWNER_ID]

    @pytest.mark.asyncio
    async def test_agent_key_is_refused_everywhere(self, async_client, mock_store):
        self._as_agent()
        calls = [
            ("GET", "/api/admin/groups/g", None),
            ("PUT", "/api/admin/groups/g/projects", {"projects": []}),
            ("PATCH", "/api/admin/groups/g/projects", {"add": []}),
            ("PUT", "/api/admin/groups/g/name", {"name": "h"}),
            ("DELETE", "/api/admin/groups/g", None),
            ("PUT", "/api/admin/keys/k/runs-on", {"runs_on": "pc"}),
            ("GET", "/api/admin/key-aliases", None),
            ("PUT", "/api/admin/key-aliases/a", {"key": "k"}),
            ("DELETE", "/api/admin/key-aliases/a", None),
            ("GET", "/api/admin/owners", None),
        ]
        for method, path, body in calls:
            resp = await async_client.request(method, path, json=body)
            assert resp.status_code == 403, (method, path)
        for m in ("edit_key_group_projects", "rename_key_group", "delete_key_group",
                  "set_api_key_runs_on", "set_key_alias", "delete_key_alias", "owner_summary"):
            getattr(mock_store, m).assert_not_called()


# ── Admin UI track C: shared activity, diagnostics, board thread index ───────


@pytest.fixture
def shared_bus(monkeypatch):
    """A fresh bus with a fake store attached (no writer task)."""
    import epimneme.activity as act
    bus = act.ActivityBus()
    monkeypatch.setattr(act, "_bus", bus)
    store = AsyncMock()
    store.list_activity_events.return_value = [
        {"id": 7, "ts": "2026-12-20T00:00:00+00:00", "type": "write", "summary": "s",
         "project": "proj-a", "agent": "k1", "detail": None, "memory_id": None}]
    store.activity_stats.return_value = {"kept": 1, "oldest": None, "last_hour": 60,
                                         "by_type_24h": {"write": 1}}
    bus._store = store
    return bus, store


def _as(auth):
    from epimneme.auth import get_auth, require_admin
    from epimneme.server import app
    app.dependency_overrides[get_auth] = lambda: auth
    app.dependency_overrides[require_admin] = require_admin
    return app


class TestSharedActivity:
    @pytest.mark.asyncio
    async def test_admin_reads_the_table_with_paging_and_agent(self, async_client, shared_bus):
        bus, store = shared_bus
        resp = await async_client.get("/api/activity",
                                      params={"since": 3, "before": 9, "agent": "k1", "limit": 50})
        assert resp.status_code == 200
        d = resp.json()
        assert d["shared"] is True and d["events"][0]["agent"] == "k1"
        kw = store.list_activity_events.call_args.kwargs
        assert kw["since"] == 3 and kw["before"] == 9 and kw["agent"] == "k1"
        assert kw["owner_id"] == DEFAULT_OWNER_ID and kw["projects_in"] is None
        assert d["stats"]["events_per_minute"] == 1.0 and d["stats"]["shared"] is True

    @pytest.mark.asyncio
    async def test_scoped_key_is_limited_to_its_projects_in_sql(self, async_client, shared_bus, agent_auth):
        bus, store = shared_bus
        _as(agent_auth)
        resp = await async_client.get("/api/activity")
        assert resp.status_code == 200
        assert store.list_activity_events.call_args.kwargs["projects_in"] == ["proj-a"]
        assert resp.json()["stats"] is None
        resp = await async_client.get("/api/activity", params={"project": "proj-b"})
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_buffer_path_unchanged_without_a_store(self, async_client, monkeypatch):
        import epimneme.activity as act
        monkeypatch.setattr(act, "_bus", act.ActivityBus())
        await act.get_activity_bus().emit("write", "one", agent="k9")
        await act.get_activity_bus().emit("write", "two")
        d = (await async_client.get("/api/activity")).json()
        assert d["shared"] is False and len(d["events"]) == 2
        d = (await async_client.get("/api/activity", params={"agent": "k9"})).json()
        assert [e["summary"] for e in d["events"]] == ["one"]

    @pytest.mark.asyncio
    async def test_emit_is_a_queue_append_and_stamps_the_caller(self, monkeypatch):
        import epimneme.activity as act
        from epimneme.auth import AuthContext, _activate
        bus = act.ActivityBus()
        store = AsyncMock()
        bus._store = store
        from epimneme.tenancy import set_current_owner
        _activate(AuthContext(name="coordinator", role="agent", projects=["p"], source="api_key"))
        try:
            ev = await bus.emit("write", "x", project="p")
        finally:
            act.set_current_agent(None)
            set_current_owner(DEFAULT_OWNER_ID)
        assert ev.agent == "coordinator"
        assert bus._pending[0]["agent"] == "coordinator"
        store.insert_activity_events.assert_not_called()        # nothing written on the request
        await bus.flush()
        store.insert_activity_events.assert_awaited_once()
        assert bus._pending == []


class TestDiagnosticsRoute:
    @pytest.mark.asyncio
    async def test_admin_sees_workers_db_and_model(self, async_client, mock_store):
        from unittest.mock import MagicMock
        mock_store.pool = MagicMock()
        mock_store.pool.get_stats.return_value = {"pool_size": 2, "pool_available": 1}
        mock_store.database_diagnostics.return_value = {
            "version": "16.4", "name": "epimneme", "size_bytes": 1234,
            "pgvector": "0.7.0", "embedding_column_dim": 384}
        d = (await async_client.get("/api/admin/diagnostics")).json()
        import os
        assert d["worker"]["pid"] == os.getpid() and d["worker"]["uptime_seconds"] >= 0
        assert d["workers"]["count"] >= 1
        assert d["database"]["version"] == "16.4" and d["database"]["size_bytes"] == 1234
        assert d["embedding"]["model"] and d["embedding"]["dimension"] == 384
        assert d["pool"]["pool_size"] == 2
        assert "dropped" in d["activity"]

    @pytest.mark.asyncio
    async def test_database_failure_is_reported_not_raised(self, async_client, mock_store):
        from unittest.mock import MagicMock
        mock_store.pool = MagicMock()
        mock_store.database_diagnostics.side_effect = RuntimeError("down")
        resp = await async_client.get("/api/admin/diagnostics")
        assert resp.status_code == 200 and "error" in resp.json()["database"]

    @pytest.mark.asyncio
    async def test_agent_key_is_refused(self, async_client, agent_auth):
        _as(agent_auth)
        assert (await async_client.get("/api/admin/diagnostics")).status_code == 403


class TestBoardThreadRoutes:
    @pytest.mark.asyncio
    async def test_index_passes_filters_and_pages(self, async_client, mock_store):
        board = Project(name="emu", log_mode=True)
        mock_store.get_project.return_value = board
        mock_store.board_threads.return_value = {"threads": [], "total": 0, "messages": 0,
                                                 "open": 0, "waiting": []}
        resp = await async_client.get("/api/boards/emu/threads",
                                      params={"state": "open", "wait": "aubrey", "limit": 20, "offset": 40})
        assert resp.status_code == 200
        d = resp.json()
        assert d["log_mode"] is True and d["limit"] == 20 and d["offset"] == 40
        args, kw = mock_store.board_threads.call_args
        assert args == (board.id,) and kw == {"state": "open", "wait": "aubrey", "thread": None,
                                              "limit": 20, "offset": 40}

    @pytest.mark.asyncio
    async def test_bad_state_and_unknown_board(self, async_client, mock_store):
        mock_store.get_project.return_value = None
        assert (await async_client.get("/api/boards/emu/threads", params={"state": "x"})).status_code == 400
        assert (await async_client.get("/api/boards/emu/threads")).status_code == 404
        assert (await async_client.get("/api/boards/emu/messages")).status_code == 400

    @pytest.mark.asyncio
    async def test_limit_is_capped(self, async_client, mock_store):
        mock_store.get_project.return_value = Project(name="emu")
        mock_store.board_threads.return_value = {"threads": [], "total": 0, "messages": 0,
                                                 "open": 0, "waiting": []}
        d = (await async_client.get("/api/boards/emu/threads", params={"limit": 9999})).json()
        assert d["limit"] == 500

    @pytest.mark.asyncio
    async def test_a_key_without_the_project_is_refused(self, async_client, mock_store, agent_auth):
        _as(agent_auth)
        assert (await async_client.get("/api/boards/other/threads")).status_code == 403
        assert (await async_client.get("/api/boards/other/messages",
                                       params={"thread": "t"})).status_code == 403
        mock_store.board_threads.assert_not_called()
        mock_store.board_messages.assert_not_called()

    @pytest.mark.asyncio
    async def test_messages_have_the_recent_shape(self, async_client, mock_store):
        from datetime import datetime, timezone
        board = Project(name="emu", log_mode=True)
        mock_store.get_project.return_value = board
        row = {"id": "m1"}
        mock_store.board_messages.return_value = [row]
        from unittest.mock import MagicMock
        mock_store._row_to_memory = MagicMock(return_value=_mem(
            "hi", kind=MemoryKind.OBSERVATION, project_id=board.id, tags=["msg", "thread:t"],
            created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)))
        d = (await async_client.get("/api/boards/emu/messages", params={"thread": "t"})).json()
        assert d["thread"] == "t" and d["count"] == 1
        m = d["memories"][0]
        assert m["content"] == "hi" and m["tags"] == ["msg", "thread:t"] and "written_by" in m
        assert mock_store.board_messages.call_args.args == (board.id, "t")
