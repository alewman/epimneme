# SPDX-License-Identifier: MIT
"""Key groups and written_by on the request paths (mocked store)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from epimneme.auth import AuthContext
from epimneme.backup import CURRENT_FORMAT_VERSION, upgrade_archive
from epimneme.core.models import Memory, MemoryKind, RememberResult


def _member(name="ps02", group_id="g1", group_name="work", projects=("delta-it",)):
    return AuthContext(name=name, role="agent", projects=list(projects), source="api_key",
                       api_key_id=f"key-{name}", group_id=group_id, group_name=group_name)


class TestClaims:
    @pytest.mark.asyncio
    async def test_member_claim_goes_to_group(self, mock_manager, mock_store):
        import epimneme.server as srv
        srv_manager, srv._manager = srv._manager, mock_manager
        try:
            mock_store.get_project.return_value = None
            auth = _member()
            await srv._try_claim_project(auth, "sr099")
        finally:
            srv._manager = srv_manager
        mock_store.add_project_to_group.assert_awaited_once_with("g1", "sr099")
        mock_store.add_project_to_api_key.assert_not_awaited()
        assert "sr099" in auth.projects

    @pytest.mark.asyncio
    async def test_solo_claim_goes_to_key(self, mock_manager, mock_store):
        import epimneme.server as srv
        srv_manager, srv._manager = srv._manager, mock_manager
        try:
            mock_store.get_project.return_value = None
            auth = _member(group_id=None, group_name=None)
            await srv._try_claim_project(auth, "sr099")
        finally:
            srv._manager = srv_manager
        mock_store.add_project_to_api_key.assert_awaited_once_with("key-ps02", "sr099")
        mock_store.add_project_to_group.assert_not_awaited()


class TestWrittenBy:
    @pytest.mark.asyncio
    async def test_rest_write_records_the_key_and_ignores_the_client(
            self, async_client, mock_manager):
        mock_manager.remember = AsyncMock(return_value=RememberResult(
            memory=Memory(kind=MemoryKind.FACT, content="x", written_by="test-admin")))
        resp = await async_client.post("/api/memories", json={
            "content": "x", "kind": "fact", "written_by": "someone-else"})
        assert resp.status_code == 200
        assert mock_manager.remember.await_args.kwargs["written_by"] == "test-admin"

    @pytest.mark.asyncio
    async def test_manager_stores_written_by(self, mock_manager, mock_store):
        await mock_manager.remember(content="hello", kind="fact", written_by="ps02")
        stored = mock_store.store_memory.await_args.args[0]
        assert stored.written_by == "ps02"


class TestMyGroup:
    @pytest.mark.asyncio
    async def test_member_sees_group(self, async_client, mock_store):
        from datetime import datetime, timezone
        from epimneme.auth import get_auth
        from epimneme.server import app
        app.dependency_overrides[get_auth] = lambda: _member()
        mock_store.group_members.return_value = [
            {"name": "ps02", "last_used": datetime(2026, 12, 18, tzinfo=timezone.utc)},
            {"name": "work-ws", "last_used": None}]
        resp = await async_client.get("/api/groups/mine")
        assert resp.json() == {"group": "work", "members": [
            {"name": "ps02", "last_used": "2026-12-18T00:00:00+00:00"},
            {"name": "work-ws", "last_used": None}]}
        mock_store.group_members.assert_awaited_once_with("g1")

    @pytest.mark.asyncio
    async def test_solo_key_sees_nothing(self, async_client, mock_store):
        from epimneme.auth import get_auth
        from epimneme.server import app
        app.dependency_overrides[get_auth] = lambda: _member(group_id=None, group_name=None)
        resp = await async_client.get("/api/groups/mine")
        assert resp.json() == {"group": None, "members": []}
        mock_store.group_members.assert_not_awaited()


class TestAdminGroups:
    @pytest.mark.asyncio
    async def test_create_from_key_copies_its_grant(self, async_client, mock_store):
        mock_store.list_api_keys.return_value = [{"name": "peoplesoft-agent", "projects": ["a", "b"]}]
        mock_store.create_key_group.return_value = {"id": "g", "name": "work", "projects": ["a", "b"]}
        resp = await async_client.post("/api/admin/groups", json={
            "name": "work", "copy_from_key": "peoplesoft-agent"})
        assert resp.status_code == 200
        mock_store.create_key_group.assert_awaited_once_with("work", ["a", "b"])

    @pytest.mark.asyncio
    async def test_wildcard_refused(self, async_client, mock_store):
        resp = await async_client.post("/api/admin/groups", json={"name": "x", "projects": ["*"]})
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_set_key_group(self, async_client, mock_store):
        mock_store.set_api_key_group.return_value = True
        resp = await async_client.put("/api/admin/keys/work-ws/group", json={"group": "work"})
        assert resp.status_code == 200
        mock_store.set_api_key_group.assert_awaited_once_with("work-ws", "work")


def test_backup_v3_archive_gains_written_by():
    archive = {"format_version": 3, "tables": {"memories": [{"id": "m1"}]}}
    out = upgrade_archive(archive)
    assert out["format_version"] == CURRENT_FORMAT_VERSION == 4
    assert out["tables"]["memories"][0]["written_by"] is None


def test_handoff_bucket_by_group():
    from epimneme.handoff import HandoffConfig, bucket_for
    cfg = HandoffConfig(key_buckets={"work": "handoff-work", "special": "handoff-x"})
    assert bucket_for(cfg, "work-ws", "work") == "handoff-work"
    assert bucket_for(cfg, "special", "work") == "handoff-x"   # key entry wins
