# SPDX-License-Identifier: MIT
"""Fixes from the 2026-12-18 review of log mode, hand-offs and key groups."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from epimneme.activity import EventType, get_activity_bus
from epimneme.auth import AuthContext
from epimneme.core.models import Memory, MemoryKind


def _scoped(projects=("proj-a",)):
    return AuthContext(name="scoped", role="agent", projects=list(projects),
                       source="api_key", api_key_id="k")


@pytest.fixture(autouse=True)
def fresh_bus(monkeypatch):
    """A new bus per test: the global one's asyncio.Lock binds to the first
    event loop that uses it, and pytest-asyncio gives each test its own loop."""
    import epimneme.activity as act
    monkeypatch.setattr(act, "_bus", act.ActivityBus())


class TestActivityIsScoped:
    @pytest.mark.asyncio
    async def test_scoped_key_sees_only_its_projects(self, async_client):
        from epimneme.auth import get_auth  # here, not at import: test_auth_* reloads the module
        from epimneme.server import app
        bus = get_activity_bus()
        await bus.emit(EventType.WRITE, "mine", project="proj-a", detail="ok")
        await bus.emit(EventType.WRITE, "theirs", project="proj-b", detail="secret preview")
        await bus.emit(EventType.REFLECT, "system", detail="no project")
        app.dependency_overrides[get_auth] = lambda: _scoped()
        resp = await async_client.get("/api/activity", params={"limit": 500})
        events = resp.json()["events"]
        assert events and all(e["project"] == "proj-a" for e in events)
        assert resp.json()["stats"] is None

    @pytest.mark.asyncio
    async def test_scoped_key_cannot_ask_for_another_project(self, async_client):
        from epimneme.auth import get_auth
        from epimneme.server import app
        app.dependency_overrides[get_auth] = lambda: _scoped()
        resp = await async_client.get("/api/activity", params={"project": "proj-b"})
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_admin_still_sees_everything(self, async_client):
        bus = get_activity_bus()
        await bus.emit(EventType.WRITE, "theirs", project="proj-b")
        resp = await async_client.get("/api/activity", params={"limit": 500})
        assert any(e["project"] == "proj-b" for e in resp.json()["events"])
        assert resp.json()["stats"] is not None


class TestEditRecordsEditor:
    @pytest.mark.asyncio
    async def test_rest_edit_passes_the_key(self, async_client, mock_manager, mock_store):
        from epimneme.core.models import Project
        proj = Project(name="test-proj")
        mock_store.get_memory.return_value = Memory(kind=MemoryKind.FACT, content="old",
                                                    project_id=proj.id)
        mock_store.get_project_by_id.return_value = proj
        mock_manager.update_memory = AsyncMock(
            return_value=Memory(kind=MemoryKind.FACT, content="new", written_by="test-admin"))
        resp = await async_client.put("/api/memories/some-id", json={"content": "new"})
        assert resp.status_code == 200, resp.text
        assert mock_manager.update_memory.await_args.kwargs["written_by"] == "test-admin"


class TestGroupErrorsDoNotEchoDatabaseText:
    @pytest.mark.asyncio
    async def test_conflict_message_is_clean(self, async_client, mock_store):
        mock_store.create_key_group.side_effect = Exception('duplicate key value violates "secret_detail"')
        resp = await async_client.post("/api/admin/groups", json={"name": "work"})
        assert resp.status_code == 409
        assert "secret_detail" not in resp.text
