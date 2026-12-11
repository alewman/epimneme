# SPDX-License-Identifier: MIT
"""MCP ``remember``/``recall`` accept list-like arguments as a JSON list of
strings or a comma-separated string.

These go through ``mcp.call_tool`` rather than the bare coroutine, because
FastMCP's pydantic argument validation only runs on that path — and that is
where ``tags=["a", "b"]`` used to be rejected ("Input should be a valid
string").
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.server.fastmcp.exceptions import ToolError


def _server():
    # Imported lazily, as conftest does: importing epimneme.server at
    # collection time binds it to the epimneme.auth that
    # test_auth_forwarded_user.py later reloads, and the REST tests' auth
    # overrides then miss (every request 401s).
    import epimneme.server as server

    return server

# Applied per class: the sync TestSplitList must stay unmarked.
asyncio = pytest.mark.asyncio


@pytest.fixture
def fake_manager(monkeypatch):
    """Stand in for auth and the manager; record what the tools pass on."""
    server = _server()

    async def _no_enforce(ctx, project):
        return MagicMock()

    monkeypatch.setattr(server, "_mcp_enforce_project", _no_enforce)

    mgr = MagicMock()
    mgr.remember = AsyncMock(return_value="dedup: already stored")
    mgr.recall = AsyncMock(return_value=[])
    monkeypatch.setattr(server, "get_manager", lambda: mgr)
    return mgr


async def _call(name, args):
    return await _server().mcp.call_tool(name, args)


@asyncio
class TestRememberTags:
    async def test_tags_as_list(self, fake_manager):
        await _call("remember", {"content": "x", "tags": ["a", "b"]})
        assert fake_manager.remember.call_args.kwargs["tags"] == ["a", "b"]

    async def test_tags_as_comma_string_drops_blanks(self, fake_manager):
        await _call("remember", {"content": "x", "tags": "a, ,b,,c "})
        assert fake_manager.remember.call_args.kwargs["tags"] == ["a", "b", "c"]

    async def test_tags_list_items_stripped_and_blanks_dropped(self, fake_manager):
        await _call("remember", {"content": "x", "tags": [" a ", "", "b"]})
        assert fake_manager.remember.call_args.kwargs["tags"] == ["a", "b"]

    async def test_tags_as_json_encoded_list_string(self, fake_manager):
        # FastMCP pre-parses JSON strings once the annotation is not plain str.
        await _call("remember", {"content": "x", "tags": '["a","b"]'})
        assert fake_manager.remember.call_args.kwargs["tags"] == ["a", "b"]

    async def test_tags_omitted(self, fake_manager):
        await _call("remember", {"content": "x"})
        assert fake_manager.remember.call_args.kwargs["tags"] == []

    async def test_non_string_item_is_a_clear_error(self, fake_manager):
        with pytest.raises(ToolError) as exc:
            await _call("remember", {"content": "x", "tags": ["a", 1]})
        assert "tags" in str(exc.value)
        fake_manager.remember.assert_not_called()


@asyncio
class TestRememberRelatedTo:
    async def test_related_to_as_list(self, fake_manager):
        await _call("remember", {"content": "x", "related_to": ["auth.py", "db"]})
        assert fake_manager.remember.call_args.kwargs["related_to"] == ["auth.py", "db"]

    async def test_related_to_as_string(self, fake_manager):
        await _call("remember", {"content": "x", "related_to": "auth.py, ,db,"})
        assert fake_manager.remember.call_args.kwargs["related_to"] == ["auth.py", "db"]

    async def test_related_to_all_blank_is_none(self, fake_manager):
        await _call("remember", {"content": "x", "related_to": " , "})
        assert fake_manager.remember.call_args.kwargs["related_to"] is None


@asyncio
class TestRecallTags:
    async def test_tags_as_list(self, fake_manager):
        await _call("recall", {"query": "q", "tags": ["auth", "security"]})
        assert fake_manager.recall.call_args.kwargs["tags"] == ["auth", "security"]

    async def test_tags_as_string(self, fake_manager):
        await _call("recall", {"query": "q", "tags": "auth, security,"})
        assert fake_manager.recall.call_args.kwargs["tags"] == ["auth", "security"]

    async def test_empty_tags_is_none(self, fake_manager):
        await _call("recall", {"query": "q", "tags": []})
        assert fake_manager.recall.call_args.kwargs["tags"] is None

    async def test_non_string_item_is_a_clear_error(self, fake_manager):
        with pytest.raises(ToolError):
            await _call("recall", {"query": "q", "tags": ["a", 2]})
        fake_manager.recall.assert_not_called()


class TestSplitList:
    def test_backstop_rejects_non_string_items(self):
        with pytest.raises(ValueError, match="list of strings"):
            _server()._split_list([1], "tags")

    @pytest.mark.parametrize("value", [None, "", [], " , "])
    def test_empty_inputs(self, value):
        assert _server()._split_list(value, "tags") == []
