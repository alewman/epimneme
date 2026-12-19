# SPDX-License-Identifier: MIT
"""The admin UI (dashboard v2), served at /ui/; / redirects here. The old
dashboard it replaced was retired on 2026-12-18.

Files live in ``static/ui``: a small HTML shell, ES modules, one stylesheet,
a vendored Lit build and the IBM Plex fonts. There is no build step and
nothing is fetched from another host at runtime.

Routing is by path, so a page can be linked to and refreshed:
``/ui/boards?project=emu&thread=x`` returns the same shell as ``/ui/`` and the
router in ``app.js`` picks the page. Files are under ``/ui/static/``.

The shell holds no data. Every figure comes from ``/api/*`` with the
browser's own credentials (the OAuth proxy's ``X-Forwarded-User``, exactly as
the old dashboard), so serving the shell without auth gives nothing away.

Unlike the old dashboard, no script or style is inline, so the policy needs
neither a nonce nor 'unsafe-inline'.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

UI_DIR = Path(__file__).parent / "static" / "ui"

UI_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "object-src 'none'"
)
_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


class _UIStatic(StaticFiles):
    """Static files with the UI's security headers.

    ``no-cache`` makes the browser revalidate (ETag) on every load, so a deploy
    is picked up at once without versioned file names.
    """

    async def get_response(self, path: str, scope: Scope):
        response = await super().get_response(path, scope)
        for k, v in _HEADERS.items():
            response.headers[k] = v
        response.headers["Cache-Control"] = "no-cache"
        return response


def register_ui(app: FastAPI) -> None:
    """Add the /ui routes. Call before the catch-all MCP mount at "/"."""
    app.mount("/ui/static", _UIStatic(directory=UI_DIR), name="ui-static")

    def _shell() -> HTMLResponse:
        # Read per request: the file is ~1 KB, and an edit shows on reload.
        body = (UI_DIR / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(content=body, headers={
            **_HEADERS,
            "Cache-Control": "no-store",
            "Content-Security-Policy": UI_CSP,
        })

    @app.get("/ui", include_in_schema=False)
    async def ui_root():
        return RedirectResponse(url="/ui/", status_code=308)

    @app.get("/ui/", include_in_schema=False)
    async def ui_index():
        return _shell()

    @app.get("/ui/{page:path}", include_in_schema=False)
    async def ui_page(page: str):
        # Any page path gets the shell; the client router shows "not found"
        # for one it does not know. /ui/static/* never reaches here (mount).
        return _shell()
