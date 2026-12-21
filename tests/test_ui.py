# SPDX-License-Identifier: MIT
"""The new admin UI at /ui/: serving, headers, the routes added for it, and
the rules its files must keep (no CDN, no inline script, licences present)."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from epimneme.ui import UI_DIR

REPO = Path(__file__).resolve().parent.parent
PAGES = ("overview", "boards", "memories", "projects", "keys", "agents", "handoffs", "owners",
         "activity", "backups", "diagnostics", "waiting", "sessions", "entities", "reflection", "graph")


class TestShell:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/ui/", "/ui/overview", "/ui/boards", "/ui/memories",
                                      "/ui/boards?project=emu&thread=x", "/ui/no-such-page"])
    async def test_every_page_path_serves_the_shell(self, async_client, path):
        resp = await async_client.get(path)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert "<ep-app>" in resp.text
        assert "/ui/static/app.js" in resp.text

    @pytest.mark.asyncio
    async def test_bare_ui_redirects_to_slash(self, async_client):
        resp = await async_client.get("/ui")
        assert resp.status_code == 308
        assert resp.headers["location"] == "/ui/"

    @pytest.mark.asyncio
    async def test_shell_policy_has_no_inline_and_no_other_host(self, async_client):
        resp = await async_client.get("/ui/")
        csp = resp.headers["content-security-policy"]
        assert "script-src 'self';" in csp
        assert "style-src 'self';" in csp
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert "http" not in csp
        assert "frame-ancestors 'none'" in csp
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["cache-control"] == "no-store"

    @pytest.mark.asyncio
    async def test_root_opens_the_new_ui(self, async_client):
        resp = await async_client.get("/", follow_redirects=False)
        assert resp.status_code == 307
        assert resp.headers["location"] == "/ui/"

    @pytest.mark.asyncio
    async def test_old_dashboard_address_lands_on_the_new_ui(self, async_client):
        resp = await async_client.get("/classic", follow_redirects=False)
        assert resp.status_code == 308
        assert resp.headers["location"] == "/ui/"


class TestStatic:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path,ctype", [
        ("app.js", "javascript"),
        ("pages/boards.js", "javascript"),
        ("vendor/lit-core.min.js", "javascript"),
        ("styles.css", "text/css"),
        ("fonts/IBMPlexSans-Regular-Latin1.woff2", "font/woff2"),
    ])
    async def test_files_served_with_type_and_headers(self, async_client, path, ctype):
        resp = await async_client.get(f"/ui/static/{path}")
        assert resp.status_code == 200
        assert ctype in resp.headers["content-type"]
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "no-cache"

    @pytest.mark.asyncio
    async def test_missing_file_is_404_not_the_shell(self, async_client):
        resp = await async_client.get("/ui/static/nope.js")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_cannot_climb_out_of_the_ui_directory(self, async_client):
        for path in ("/ui/static/../../server.py", "/ui/static/%2e%2e/%2e%2e/server.py",
                     "/ui/static/..%2f..%2fserver.py"):
            resp = await async_client.get(path)
            assert "FastAPI" not in resp.text, path


class TestFiles:
    """Rules the files keep, checked without a browser."""

    def _sources(self):
        return [p for p in UI_DIR.rglob("*") if p.suffix in (".js", ".css", ".html")
                and "vendor" not in p.parts]

    def test_nothing_is_fetched_from_another_host(self):
        for p in self._sources():
            text = p.read_text(encoding="utf-8")
            assert not re.search(r"""(?:src|href|url\(|import|from)\s*=?\s*\(?['"]?(?:https?:)?//""", text), p

    def test_shell_has_no_inline_script_or_style(self):
        text = (UI_DIR / "index.html").read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text)
        assert "<style" not in text and " style=" not in text
        assert not re.search(r"\son\w+=", text)

    def test_no_string_built_markup(self):
        # Lit escapes what is interpolated into html`...`; these are the ways around it.
        for p in self._sources():
            text = p.read_text(encoding="utf-8")
            for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "unsafeHTML", "document.write", "eval("):
                assert banned not in text, f"{banned} in {p}"
            # Inline style attributes would be blocked by style-src 'self'.
            assert not re.search(r"<[a-z][^>]*\sstyle=", text), p

    def test_every_source_file_has_an_spdx_header(self):
        for p in self._sources():
            head = p.read_text(encoding="utf-8")[:200]
            assert "SPDX-License-Identifier: MIT" in head, p

    def test_every_page_in_the_sidebar_has_a_module(self):
        app = (UI_DIR / "app.js").read_text(encoding="utf-8")
        for page in PAGES:
            assert f"id: '{page}'" in app
            assert (UI_DIR / "pages" / f"{page}.js").is_file()

    def test_vendored_files_match_their_recorded_hashes(self):
        readme = (UI_DIR / "vendor" / "README.md").read_text(encoding="utf-8")
        recorded = dict(re.findall(r"`([0-9a-f]{64})`\s*\|\s*`([^`]+)`", readme))
        recorded = {name: digest for digest, name in recorded.items()}
        assert "vendor/lit-core.min.js" in recorded
        assert any(n.startswith("fonts/") and n.endswith(".woff2") for n in recorded)
        for name, digest in recorded.items():
            assert hashlib.sha256((UI_DIR / name).read_bytes()).hexdigest() == digest, name
        # Nothing vendored goes unrecorded.
        on_disk = {str(p.relative_to(UI_DIR)) for d in ("vendor", "fonts") for p in (UI_DIR / d).iterdir()
                   if p.name != "README.md"}
        assert on_disk == set(recorded)

    def test_licences_ship_with_what_they_cover(self):
        assert "BSD 3-Clause" in (UI_DIR / "vendor" / "LICENSE-lit.txt").read_text(encoding="utf-8")
        assert "BSD-3-Clause" in (UI_DIR / "vendor" / "lit-core.min.js").read_text(encoding="utf-8")[:200]
        assert "SIL OPEN FONT LICENSE" in (UI_DIR / "fonts" / "LICENSE-IBM-Plex.txt").read_text(encoding="utf-8")
        notice = (REPO / "NOTICE").read_text(encoding="utf-8")
        assert "Lit" in notice and "IBM Plex" in notice

    @pytest.mark.skipif(shutil.which("node") is None, reason="Node not installed")
    def test_boards_model(self):
        out = subprocess.run(["node", str(REPO / "tests" / "ui" / "boards-model.test.mjs")],
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        assert "boards-model: ok" in out.stdout


class TestWhoami:
    @pytest.mark.asyncio
    async def test_admin(self, async_client):
        resp = await async_client.get("/api/whoami")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "test-admin"
        assert data["role"] == "admin"
        assert data["all_projects"] is True
        assert set(data) == {"name", "role", "source", "group", "all_projects"}

    @pytest.mark.asyncio
    async def test_scoped_agent_sees_only_itself(self, async_client):
        from epimneme.auth import AuthContext, get_auth
        from epimneme.server import app

        async def _agent():
            return AuthContext(name="deepseek-pc", role="agent", projects=["emu"],
                               source="api_key", group_name="emu-agents")

        app.dependency_overrides[get_auth] = _agent
        resp = await async_client.get("/api/whoami")
        assert resp.json() == {"name": "deepseek-pc", "role": "agent", "source": "api_key",
                               "group": "emu-agents", "all_projects": False}

    @pytest.mark.asyncio
    async def test_requires_auth(self, async_client):
        from epimneme.server import app

        app.dependency_overrides.clear()
        resp = await async_client.get("/api/whoami")
        assert resp.status_code == 401


class TestRecentCarriesPinned:
    @pytest.mark.asyncio
    async def test_pinned_in_recent_rows(self, async_client, mock_store):
        from epimneme.core.models import Memory

        mock_store.get_recent_memories = AsyncMock(return_value=[
            Memory(content="a", kind="fact", pinned=True),
            Memory(content="b", kind="fact"),
        ])
        resp = await async_client.get("/api/memories/recent")
        assert resp.status_code == 200
        assert [m["pinned"] for m in resp.json()["memories"]] == [True, False]


class TestOpsPages:
    """Activity, Backups, Diagnostics and Waiting on you: the files and the server rules they rely on."""

    OPS = ("activity", "backups", "diagnostics", "waiting")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/ui/activity?types=write,forget&project=emu", "/ui/backups?file=x.json",
                                      "/ui/diagnostics", "/ui/waiting?project=emu"])
    async def test_pages_serve_the_shell(self, async_client, path):
        resp = await async_client.get(path)
        assert resp.status_code == 200
        assert "<ep-app>" in resp.text

    @pytest.mark.skipif(shutil.which("node") is None, reason="Node not installed")
    def test_page_modules_parse(self):
        for page in self.OPS:
            out = subprocess.run(["node", "--check", str(UI_DIR / "pages" / f"{page}.js")],
                                 capture_output=True, text=True, timeout=60)
            assert out.returncode == 0, (page, out.stderr)

    def test_waiting_reuses_the_boards_reading(self):
        text = (UI_DIR / "pages" / "waiting.js").read_text(encoding="utf-8")
        assert "from '../boards-model.js'" in text and "from '../boards-data.js'" in text
        assert "filterThreads" in text
        # No second reading of the tags: threads come only from boards-model.
        assert "buildThreads" not in text and "'to:'" not in text

    def test_backup_actions_ask_first(self):
        text = (UI_DIR / "pages" / "backups.js").read_text(encoding="utf-8")
        for fn in ("async _restore(", "async _delete("):
            body = text.split(fn, 1)[1].split("\n  }\n", 1)[0]
            assert body.index("confirmDialog") < body.index("api("), fn

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,path", [
        ("GET", "/api/admin/backups"),
        ("POST", "/api/admin/backup"),
        ("POST", "/api/admin/restore/epimneme_backup_x.json"),
        ("DELETE", "/api/admin/backups/epimneme_backup_x.json"),
        ("GET", "/api/admin/backups/epimneme_backup_x.json/download"),
        ("GET", "/api/stats/detailed"),
    ])
    async def test_admin_routes_refuse_a_scoped_key(self, async_client, method, path):
        from epimneme.auth import AuthContext, get_auth, require_admin
        from epimneme.server import app

        async def _agent():
            return AuthContext(name="deepseek-pc", role="agent", projects=["emu"], source="api_key")

        # conftest stubs require_admin out; drop the stub so the real check runs on the agent.
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides[get_auth] = _agent
        resp = await async_client.request(method, path, json={"mode": "merge"} if method == "POST" else None)
        assert resp.status_code == 403


# ── admin pages: the routes added for Projects, Agents & groups, Hand-offs ──


class TestAdminRoutes:
    """/api/admin/group-grants and /api/admin/handoff/*: admin-only, and a
    bucket must be one mapped to this owner's keys or groups."""

    XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>handoff-emu</Name><Prefix></Prefix><IsTruncated>false</IsTruncated>
  <Contents><Key>saturn/carry/a.patch</Key><LastModified>2026-12-18T22:00:00.000Z</LastModified>
    <ETag>"abc"</ETag><Size>42</Size></Contents>
  <Contents><Key>emu/x.txt</Key><LastModified>2026-12-17T22:00:00.000Z</LastModified>
    <ETag>"def"</ETag><Size>7</Size></Contents>
</ListBucketResult>"""

    @pytest.fixture
    def cfg(self, mock_store):
        from unittest.mock import patch
        from epimneme.core.models import Project
        from epimneme.handoff import HandoffConfig

        cfg = HandoffConfig(
            public_url="https://s3.example.test", internal_url="http://garage:3900",
            access_key_id="GKTESTKEYID", secret_access_key="testsecret",
            key_buckets={"emu-agents": "handoff-emu", "solo-key": "handoff-solo",
                         "someone-elses-key": "handoff-other"})
        mock_store.list_api_keys.return_value = [
            {"name": "deepseek-pc", "group_id": "g1", "revoked_at": None},
            {"name": "solo-key", "group_id": None, "revoked_at": None},
        ]
        mock_store.list_key_groups.return_value = [
            {"id": "g1", "name": "emu-agents", "project_count": 2, "members": ["deepseek-pc"]}]
        mock_store.get_project.side_effect = lambda name: Project(name=name) if name != "gone" else None
        with patch("epimneme.handoff._config", cfg):
            yield cfg

    @staticmethod
    def _as_agent():
        from epimneme.auth import AuthContext, get_auth, require_admin
        from epimneme.server import app

        async def _agent():
            return AuthContext(name="deepseek-pc", role="agent", projects=["saturn"],
                               source="api_key", group_name="emu-agents", group_id="g1")
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides[get_auth] = _agent

    @staticmethod
    def _resp(body):
        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return body
        return _Resp()

    @pytest.mark.asyncio
    async def test_group_grants(self, async_client, mock_store):
        mock_store.list_key_group_projects = AsyncMock(return_value=[
            {"name": "emu-agents", "projects": ["emu", "saturn"]}])
        resp = await async_client.get("/api/admin/group-grants")
        assert resp.status_code == 200
        assert resp.json() == {"groups": [{"name": "emu-agents", "projects": ["emu", "saturn"]}]}

    @pytest.mark.asyncio
    async def test_buckets_are_this_owners_only(self, async_client, cfg):
        resp = await async_client.get("/api/admin/handoff/buckets")
        assert resp.status_code == 200
        assert resp.json() == {"enabled": True, "buckets": [
            {"name": "handoff-emu", "holders": ["deepseek-pc"]},
            {"name": "handoff-solo", "holders": ["solo-key"]}]}

    @pytest.mark.asyncio
    async def test_bucket_comes_by_group_id_not_by_name(self, async_client, cfg, mock_store):
        # A key of this owner named like another owner's group must not bring
        # that group's bucket in: buckets resolve per key, as on agent routes.
        cfg.key_buckets["work"] = "handoff-work"
        mock_store.list_api_keys.return_value = [{"name": "work", "group_id": None, "revoked_at": None}]
        mock_store.list_key_groups.return_value = []
        resp = await async_client.get("/api/admin/handoff/buckets")
        # "work" maps as a key name here, so its bucket is its own (key entry wins, like bucket_for);
        # a group named "work" of someone else is never consulted.
        assert resp.json()["buckets"] == [{"name": "handoff-work", "holders": ["work"]}]
        mock_store.list_api_keys.return_value = [{"name": "k", "group_id": "other-owners-gid", "revoked_at": None}]
        resp = await async_client.get("/api/admin/handoff/buckets")
        assert resp.json()["buckets"] == []

    @pytest.mark.asyncio
    async def test_buckets_when_storage_is_off(self, async_client):
        from unittest.mock import patch
        from epimneme.handoff import HandoffConfig
        with patch("epimneme.handoff._config", HandoffConfig()):
            resp = await async_client.get("/api/admin/handoff/buckets")
        assert resp.json() == {"enabled": False, "buckets": []}

    @pytest.mark.asyncio
    async def test_whole_bucket_listing_splits_project(self, async_client, cfg):
        from unittest.mock import patch
        with patch("epimneme.handoff.urllib.request.urlopen", return_value=self._resp(self.XML)) as op:
            resp = await async_client.get("/api/admin/handoff/files", params={"bucket": "handoff-emu"})
        assert resp.status_code == 200, resp.text
        assert op.call_args.args[0].startswith("http://garage:3900/handoff-emu?")
        files = resp.json()["files"]
        assert [(f["project"], f["path"], f["size"]) for f in files] == [
            ("saturn", "carry/a.patch", 42), ("emu", "x.txt", 7)]

    @pytest.mark.asyncio
    async def test_project_listing_uses_its_prefix(self, async_client, cfg):
        from unittest.mock import patch
        import urllib.parse
        with patch("epimneme.handoff.urllib.request.urlopen", return_value=self._resp(self.XML)) as op:
            resp = await async_client.get("/api/admin/handoff/files",
                                          params={"bucket": "handoff-emu", "project": "saturn"})
        assert resp.status_code == 200
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(op.call_args.args[0]).query))
        assert q["prefix"] == "saturn/"

    @pytest.mark.asyncio
    async def test_bucket_not_of_this_owner_is_refused(self, async_client, cfg):
        for bucket in ("handoff-other", "no-such-bucket"):
            files = await async_client.get("/api/admin/handoff/files", params={"bucket": bucket})
            url = await async_client.post("/api/admin/handoff/url",
                                          json={"bucket": bucket, "project": "emu", "path": "x.txt"})
            assert files.status_code == 404, bucket
            assert url.status_code == 404, bucket

    @pytest.mark.asyncio
    async def test_unknown_project_is_404(self, async_client, cfg):
        files = await async_client.get("/api/admin/handoff/files", params={"bucket": "handoff-emu", "project": "gone"})
        url = await async_client.post("/api/admin/handoff/url",
                                      json={"bucket": "handoff-emu", "project": "gone", "path": "x.txt"})
        assert files.status_code == 404
        assert url.status_code == 404

    @pytest.mark.asyncio
    async def test_download_link_is_get_in_the_named_bucket(self, async_client, cfg):
        resp = await async_client.post("/api/admin/handoff/url",
                                       json={"bucket": "handoff-emu", "project": "saturn", "path": "carry/a.patch",
                                             "method": "PUT"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["method"] == "GET"          # a method in the body is ignored: download only
        assert body["bucket"] == "handoff-emu"
        assert body["key"] == "saturn/carry/a.patch"
        assert body["url"].startswith("https://s3.example.test/handoff-emu/saturn/carry/a.patch?")

    @pytest.mark.asyncio
    async def test_bad_path_refused(self, async_client, cfg):
        resp = await async_client.post("/api/admin/handoff/url",
                                       json={"bucket": "handoff-emu", "project": "saturn", "path": "../x"})
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_agent_key_is_refused_everywhere(self, async_client, cfg, mock_store):
        mock_store.list_key_group_projects = AsyncMock(return_value=[])
        self._as_agent()
        calls = [
            async_client.get("/api/admin/group-grants"),
            async_client.get("/api/admin/handoff/buckets"),
            async_client.get("/api/admin/handoff/files", params={"bucket": "handoff-emu", "project": "saturn"}),
            async_client.post("/api/admin/handoff/url",
                              json={"bucket": "handoff-emu", "project": "saturn", "path": "a.txt"}),
        ]
        for call in calls:
            resp = await call
            assert resp.status_code == 403, resp.request.url

    @pytest.mark.asyncio
    async def test_agent_routes_unchanged(self, async_client, cfg):
        # The agent's own routes still resolve the bucket from its key or group.
        self._as_agent()
        resp = await async_client.post("/api/handoff/url",
                                       json={"project": "saturn", "path": "a.txt", "method": "GET"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["bucket"] == "handoff-emu"
        other = await async_client.post("/api/handoff/url",
                                        json={"project": "emu", "path": "a.txt", "method": "GET"})
        assert other.status_code == 403


from tests.test_integration import _pg_available, store  # noqa: E402,F401  (the live-DB fixture)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not reachable")
class TestGroupGrantsStore:
    @pytest.mark.asyncio
    async def test_lists_each_groups_projects_for_this_owner_only(self, store):
        from epimneme.tenancy import set_current_owner, current_owner

        mine = current_owner()
        await store.create_key_group("ui-grp-a", ["emu", "saturn", "emu"])
        await store.create_key_group("ui-grp-b", [])
        await store.create_key_group("ui-grp-other", ["secret"], owner_id="someone-else")
        set_current_owner(mine)
        got = {g["name"]: g["projects"] for g in await store.list_key_group_projects()}
        assert got.get("ui-grp-a") == ["emu", "saturn"]
        assert got.get("ui-grp-b") == []
        assert "ui-grp-other" not in got


class TestKnowledgePages:
    """Sessions, Entities, Reflection, Graph: d3 vendoring and the one route added."""

    @staticmethod
    def _as_agent(projects):
        from epimneme.auth import AuthContext, get_auth
        from epimneme.server import app

        async def _agent():
            return AuthContext(name="deepseek-pc", role="agent", projects=projects, source="api_key")

        app.dependency_overrides[get_auth] = _agent

    @staticmethod
    def _memories(mock_store, by_id):
        mock_store.get_memories_for_entity = AsyncMock(return_value=list(by_id))
        mock_store.get_memory = AsyncMock(side_effect=lambda mid: by_id.get(mid))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("page", ["sessions", "entities", "reflection", "graph"])
    async def test_page_paths_serve_the_shell(self, async_client, page):
        resp = await async_client.get(f"/ui/{page}?id=x")
        assert resp.status_code == 200
        assert "<ep-app>" in resp.text

    @pytest.mark.asyncio
    async def test_entity_memories_for_admin(self, async_client, mock_store):
        from epimneme.core.models import Memory, Project

        emu = Project(name="emu")
        mock_store.get_project.return_value = emu
        a = Memory(content="alpha", subject="a", kind="fact", project_id=emu.id)
        b = Memory(content="beta", kind="decision", project_id="elsewhere")
        self._memories(mock_store, {a.id: a, b.id: b, "gone": None})
        resp = await async_client.get("/api/entities/pytest/memories", params={"project": "emu"})
        assert resp.status_code == 200
        data = resp.json()
        assert [m["id"] for m in data["memories"]] == [a.id, b.id]
        assert data["memories"][0]["subject"] == "a" and data["memories"][1]["kind"] == "decision"
        assert data["hidden"] == 0
        args = mock_store.get_memories_for_entity.call_args
        assert args.args == ("pytest",) and args.kwargs["project_id"] == emu.id

    @pytest.mark.asyncio
    async def test_scoped_key_sees_only_its_projects_memories(self, async_client, mock_store):
        from epimneme.core.models import Memory, Project

        emu = Project(name="emu")
        mock_store.get_project.return_value = emu
        a = Memory(content="alpha", kind="fact", project_id=emu.id)
        b = Memory(content="other tenant", kind="fact", project_id="elsewhere")
        self._memories(mock_store, {a.id: a, b.id: b})
        self._as_agent(["emu"])
        resp = await async_client.get("/api/entities/pytest/memories", params={"project": "emu"})
        assert resp.status_code == 200
        data = resp.json()
        assert [m["id"] for m in data["memories"]] == [a.id]
        assert data["hidden"] == 1
        assert "other tenant" not in resp.text

    @pytest.mark.asyncio
    async def test_scoped_key_refused_for_other_or_no_project(self, async_client, mock_store):
        self._memories(mock_store, {})
        self._as_agent(["emu"])
        resp = await async_client.get("/api/entities/pytest/memories", params={"project": "secret"})
        assert resp.status_code == 403
        resp = await async_client.get("/api/entities/pytest/memories")
        assert resp.status_code == 400
        mock_store.get_memories_for_entity.assert_not_called()

    @pytest.mark.asyncio
    async def test_entity_memories_limit_bounded(self, async_client, mock_store):
        self._memories(mock_store, {})
        resp = await async_client.get("/api/entities/x/memories", params={"limit": 1000})
        assert resp.status_code == 422

    def test_d3_is_the_retired_dashboards_file_with_its_licence(self):
        import base64

        # The SRI the retired dashboard pinned for its CDN copy of d3.
        D3_SRI = "sha384-CjloA8y00+1SDAUkjs099PVfnY2KmDC2BZnws9kh8D/lX1s46w6EPhpXdqMfjK6i"
        body = (UI_DIR / "vendor" / "d3.min.js").read_bytes()
        assert body.startswith(b"// https://d3js.org v7.9.0")
        sri = "sha384-" + base64.b64encode(hashlib.sha384(body).digest()).decode()
        assert sri == D3_SRI
        licence = (UI_DIR / "vendor" / "LICENSE-d3.txt").read_text(encoding="utf-8")
        assert "Mike Bostock" in licence and "Permission to use, copy, modify" in licence
        assert "d3 7.9.0 (ISC)" in (REPO / "NOTICE").read_text(encoding="utf-8")

    def test_d3_is_loaded_by_the_graph_page_only(self):
        users = sorted(str(p.relative_to(UI_DIR)) for p in UI_DIR.rglob("*")
                       if p.suffix in (".js", ".html") and "vendor" not in p.parts
                       and "d3.min.js" in p.read_text(encoding="utf-8"))
        assert users == ["pages/graph.js"]
        assert "import('../vendor/d3.min.js')" in (UI_DIR / "pages" / "graph.js").read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_d3_served_as_javascript(self, async_client):
        resp = await async_client.get("/ui/static/vendor/d3.min.js")
        assert resp.status_code == 200
        assert "javascript" in resp.headers["content-type"]


class TestEntityNamesWithSlash:
    """File entities are named by path; their routes take the whole name."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", ["explore", "memories"])
    async def test_route_matches_a_name_with_slashes(self, async_client, suffix):
        from epimneme.server import app
        names = [r.path for r in app.routes if getattr(r, "path", "").endswith("/" + suffix)
                 and r.path.startswith("/api/entities/")]
        assert names == ["/api/entities/{entity_name:path}/" + suffix]


class TestOpsTrackC:
    """Admin UI track C: graph palette, shared activity, diagnostics, board index."""

    @staticmethod
    def _theme_blocks() -> dict[str, dict[str, str]]:
        """Token values per theme block of styles.css: light, dark (system), dark (chosen)."""
        css = (UI_DIR / "styles.css").read_text(encoding="utf-8")
        starts = {
            "light": css.index(":root {"),
            "dark-system": css.index(":root:not([data-theme=light]) {"),
            "dark-chosen": css.index(":root[data-theme=dark] {"),
        }
        out = {}
        for name, i in starts.items():
            block = css[i:css.index("}", i)]
            out[name] = dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9A-Fa-f]{6})", block))
        return out

    @staticmethod
    def _contrast(a: str, b: str) -> float:
        def lum(h: str) -> float:
            def ch(c: int) -> float:
                c = c / 255
                return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
            r, g, bl = (int(h[i:i + 2], 16) for i in (1, 3, 5))
            return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(bl)
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    def test_categorical_palette_is_3_to_1_on_the_graph_background_in_both_themes(self):
        blocks = self._theme_blocks()
        assert blocks["dark-system"] == blocks["dark-chosen"]   # the two dark blocks stay identical
        for theme, tok in blocks.items():
            cats = {k: v for k, v in tok.items() if k.startswith("cat-")}
            assert sorted(cats) == [f"cat-{i}" for i in range(10)], theme
            # The drawing sits on --bg (.graph-svg); nodes are ringed with --surf.
            for bg in ("bg", "surf"):
                for k, v in cats.items():
                    ratio = self._contrast(v, tok[bg])
                    assert ratio >= 3.0, f"{theme}: --{k} {v} on --{bg} {tok[bg]} is {ratio:.2f}:1"
            assert len(set(cats.values())) == 10, theme

    def test_graph_colours_by_kind_with_a_legend_and_text(self):
        js = (UI_DIR / "pages" / "graph.js").read_text(encoding="utf-8")
        css = (UI_DIR / "styles.css").read_text(encoding="utf-8")
        assert "kindSlots" in js and 'class="legend' in js
        assert "graph-node cat-" in js                    # the drawing
        assert "kindKey(d.slots, n.kind)" in js           # the tables: swatch and the kind in text
        for i in range(1, 10):
            assert f".graph-node.cat-{i} {{ fill: var(--cat-{i}); }}" in css
            assert f".swatch.cat-{i} {{ background: var(--cat-{i}); }}" in css

    def test_boards_use_the_thread_index(self):
        data = (UI_DIR / "boards-data.js").read_text(encoding="utf-8")
        page = (UI_DIR / "pages" / "boards.js").read_text(encoding="utf-8")
        assert "/threads" in data and "/messages" in data
        assert "loadThreadIndex" in page and "loadThread(" in page
        assert "loadBoard(" not in page

    def test_activity_and_diagnostics_pages_read_the_new_fields(self):
        act = (UI_DIR / "pages" / "activity.js").read_text(encoding="utf-8")
        assert "e.agent" in act and "since" in act and "before" in act
        diag = (UI_DIR / "pages" / "diagnostics.js").read_text(encoding="utf-8")
        assert "/api/admin/diagnostics" in diag

    @pytest.mark.asyncio
    async def test_new_routes_are_registered_with_their_auth(self):
        from epimneme.server import app
        from epimneme.auth import get_auth, require_admin
        want = {"/api/admin/diagnostics": require_admin,
                "/api/boards/{project}/threads": get_auth,
                "/api/boards/{project}/messages": get_auth}
        for path, dep in want.items():
            route = next(r for r in app.routes if getattr(r, "path", "") == path)
            deps = [d.call for d in route.dependant.dependencies]
            assert dep in deps, path
