# SPDX-License-Identifier: MIT
"""Log mode: a project (a message board) that keeps every write as written.

Mocked store and manager; no DB. Covers the write path (both dedup passes
skipped), reflection (consolidation and conflict resolution skip the project),
the REST/MCP switch, and the board-facing search fixes (created_at, one row
per id, tags on /api/memories/recent).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from epimneme.core.models import (
    Memory,
    MemoryKind,
    MemoryResult,
    Project,
    RememberResult,
)
from epimneme.reflection import ReflectionConfig, ReflectionEngine


def _mem(content="ack", **kw) -> Memory:
    return Memory(kind=MemoryKind.OBSERVATION, content=content, **kw)


# ── Write path ───────────────────────────────────────────────────────────────


class TestRememberInLogMode:
    @pytest.mark.asyncio
    async def test_simhash_duplicate_is_stored(self, mock_manager, mock_store):
        board = Project(name="work-board", log_mode=True)
        mock_store.get_project.return_value = board
        mock_store.is_log_mode_project.return_value = True
        mock_store.find_similar_by_simhash.return_value = [_mem("ack, thanks")]

        result = await mock_manager.remember(
            content="ack, thanks", kind="observation", project_name="work-board")

        assert isinstance(result, RememberResult)
        mock_store.find_similar_by_simhash.assert_not_awaited()
        mock_store.store_memory.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_semantic_duplicate_is_stored(self, mock_manager, mock_store):
        mock_manager.config.semantic_dedup_enabled = True
        board = Project(name="work-board", log_mode=True)
        mock_store.get_project.return_value = board
        mock_store.is_log_mode_project.return_value = True
        mock_store.find_semantic_duplicates.return_value = [
            MemoryResult(memory=_mem("done, thanks"), score=0.97, source="semantic")]

        result = await mock_manager.remember(
            content="done, thanks", kind="observation", project_name="work-board",
            _precomputed_embedding=[0.1] * 384)

        assert isinstance(result, RememberResult)
        mock_store.find_semantic_duplicates.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_normal_project_still_refuses_duplicates(self, mock_manager, mock_store):
        mock_store.get_project.return_value = Project(name="delta-it")
        mock_store.is_log_mode_project.return_value = False
        mock_store.find_similar_by_simhash.return_value = [_mem("ack, thanks")]

        result = await mock_manager.remember(
            content="ack, thanks", kind="observation", project_name="delta-it")

        assert isinstance(result, str) and "Near-duplicate" in result
        mock_store.store_memory.assert_not_awaited()


# ── Reflection ───────────────────────────────────────────────────────────────


NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)


class TestReflectionSkipsLogMode:
    @pytest.mark.asyncio
    async def test_consolidation_skips_log_project(self):
        mgr = AsyncMock()
        mgr.config = MagicMock()
        board = Project(name="work-board", log_mode=True)
        normal = Project(name="delta-it")
        mgr.store.list_projects.return_value = [board, normal]
        mgr.store.find_similar_clusters.return_value = []

        await ReflectionEngine(mgr, ReflectionConfig())._phase_consolidate()

        asked = [c.kwargs["project_id"] for c in mgr.store.find_similar_clusters.await_args_list]
        assert board.id not in asked
        assert normal.id in asked

    @pytest.mark.asyncio
    async def test_conflict_resolution_skips_log_project(self):
        mgr = AsyncMock()
        board = Project(name="work-board", log_mode=True)
        newer = _mem("ready: SR032", project_id=board.id, created_at=NOW)
        older = _mem("ready: SR031", project_id=board.id,
                     created_at=NOW - timedelta(days=30), confidence=0.5)
        mgr.store.get_log_mode_project_ids.return_value = {board.id}
        mgr.store.find_conflicting_pairs.side_effect = [[(newer, older, 0.95)], []]

        count = await ReflectionEngine(mgr, ReflectionConfig())._phase_resolve_conflicts()

        assert count == 0
        mgr.store.mark_obsolete.assert_not_awaited()


# ── REST ─────────────────────────────────────────────────────────────────────


class TestLogModeEndpoints:
    @pytest.mark.asyncio
    async def test_turn_on_and_off(self, async_client, mock_manager):
        mock_manager.get_project = AsyncMock(return_value=Project(name="work-board"))
        mock_manager.set_project_log_mode = AsyncMock(return_value=True)

        on = await async_client.post("/api/projects/work-board/log-mode")
        off = await async_client.delete("/api/projects/work-board/log-mode")

        assert on.status_code == 200 and on.json()["log_mode"] is True
        assert off.status_code == 200 and off.json()["log_mode"] is False
        assert [c.args for c in mock_manager.set_project_log_mode.await_args_list] == [
            ("work-board", True), ("work-board", False)]

    @pytest.mark.asyncio
    async def test_unknown_project_is_404(self, async_client, mock_manager):
        mock_manager.get_project = AsyncMock(return_value=None)
        resp = await async_client.post("/api/projects/nope/log-mode")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_project_listing_shows_log_mode(self, async_client, mock_manager):
        mock_manager.list_projects = AsyncMock(
            return_value=[Project(name="work-board", log_mode=True)])
        resp = await async_client.get("/api/projects")
        assert resp.json()["projects"][0]["log_mode"] is True


class TestBoardFacingSearch:
    @pytest.mark.asyncio
    async def test_search_results_carry_created_at(self, async_client, mock_manager):
        mem = _mem("hello", created_at=NOW)
        mock_manager.recall = AsyncMock(
            return_value=[MemoryResult(memory=mem, score=0.9, source="semantic")])

        resp = await async_client.get("/api/memories/search", params={"query": "hello"})

        assert resp.json()["results"][0]["created_at"] == NOW.isoformat()

    @pytest.mark.asyncio
    async def test_search_returns_one_row_per_id(self, async_client, mock_manager):
        mem = _mem("hello")
        other = _mem("other")
        mock_manager.recall = AsyncMock(return_value=[
            MemoryResult(memory=mem, score=0.9, source="semantic"),
            MemoryResult(memory=mem, score=0.8, source="fulltext"),
            MemoryResult(memory=other, score=0.7, source="semantic"),
        ])

        resp = await async_client.get("/api/memories/search", params={"query": "hello"})

        ids = [r["id"] for r in resp.json()["results"]]
        assert ids == [mem.id, other.id]

    @pytest.mark.asyncio
    async def test_recent_passes_tags_to_store(self, async_client, mock_manager, mock_store):
        mock_store.get_project.return_value = Project(name="work-board")
        mock_store.get_recent_memories.return_value = []

        resp = await async_client.get(
            "/api/memories/recent",
            params={"project": "work-board", "tags": "msg, to:work-ws"})

        assert resp.status_code == 200
        assert mock_store.get_recent_memories.await_args.kwargs["tags"] == ["msg", "to:work-ws"]
