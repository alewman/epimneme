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
PAGES = ("overview", "boards", "memories", "activity", "backups", "diagnostics", "waiting")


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
    async def test_old_dashboard_still_served(self, async_client):
        resp = await async_client.get("/classic")
        assert resp.status_code == 200
        assert "<ep-app>" not in resp.text
        assert "nonce-" in resp.headers["content-security-policy"]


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
