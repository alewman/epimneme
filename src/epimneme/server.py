"""Engram server — FastAPI REST API + MCP/SSE dual transport + web dashboard.

Three ways to access:
  1. REST API at /api/* — standard HTTP JSON endpoints
  2. MCP over SSE at /sse — for MCP-compatible clients (VS Code, Cursor, etc.)
  3. Web dashboard at / — for humans (behind Traefik OAuth)
"""

from __future__ import annotations


import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional, Union

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Context
from mcp.server.transport_security import TransportSecuritySettings

from epimneme.activity import get_activity_bus, EventType
from epimneme.auth import (
    AuthContext,
    get_auth,
    get_mcp_auth,
    require_admin,
    set_auth_store,
)
from epimneme.skills import INSTRUCTIONS, register_skills

# ── SSE keepalive — patch before MCP imports use EventSourceResponse ─────────
# Reverse proxies (Traefik, Cloudflare) drop idle SSE connections.
# Inject a 15-second ping so the stream stays alive between tool calls.
import sse_starlette.sse as _sse_mod

_OriginalESR = _sse_mod.EventSourceResponse


class _PatchedEventSourceResponse(_OriginalESR):  # type: ignore[misc]
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("ping", 15)
        super().__init__(*args, **kwargs)


_sse_mod.EventSourceResponse = _PatchedEventSourceResponse  # type: ignore[misc]
from epimneme.core.config import default_config
from epimneme.core.models import (
    CreateKeyRequest,
    CreateProjectRequest,
    BulkImportRequest,
    BulkRelateRequest,
    BulkRememberRequest,
    BulkEntityRequest,
    RelateEntitiesRequest,
    SessionEndRequest,
    SessionStartRequest,
    StoreMemoryRequest,
    TrackEntityRequest,
    UpdateKeyRequest,
    UpdateMemoryRequest,
    HandoffUrlRequest,
    CreateKeyGroupRequest,
    SetKeyGroupRequest,
)
from epimneme import handoff as handoff_mod
from epimneme.bulk_import import (
    import_project_files,
    import_chat_directory,
)
from epimneme.manager import POSTFUSION_STAGES, RETRIEVAL_CHANNELS, MemoryManager
from epimneme.migrations.runner import MigrationRunner
from epimneme.tenancy import ReservedProjectName

# ── Logging ──────────────────────────────────────────────────────────────────

_log_level = getattr(
    logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO
)
_log_format = os.environ.get("LOG_FORMAT", "text").lower()

if _log_format == "json":
    from epimneme.logging import JSONFormatter

    _handler = logging.StreamHandler()
    _handler.setFormatter(JSONFormatter())
    logging.root.handlers = [_handler]
    logging.root.setLevel(_log_level)
else:
    logging.basicConfig(
        level=_log_level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
logger = logging.getLogger("engram.server")

from epimneme import __version__ as VERSION

# ── Globals (initialised in lifespan) ────────────────────────────────────────

_manager: Optional[MemoryManager] = None
_reflection_scheduler: Optional["ReflectionScheduler"] = None


def get_manager() -> MemoryManager:
    assert _manager is not None, "Manager not initialized"
    return _manager


def get_scheduler() -> "ReflectionScheduler":
    assert _reflection_scheduler is not None, "Scheduler not initialized"
    return _reflection_scheduler


def _validate_import_path(directory: str) -> str | None:
    """Validate that *directory* is under an allowed base directory.

    Returns None if valid, or an error message string if rejected.
    """
    mgr = get_manager()
    resolved = os.path.realpath(directory)
    for allowed in mgr.config.import_allowed_dirs:
        allowed_real = os.path.realpath(allowed)
        if resolved == allowed_real or resolved.startswith(allowed_real + os.sep):
            return None
    return (
        f"Directory {directory!r} is outside allowed import paths "
        f"({mgr.config.import_allowed_dirs})"
    )


async def _mcp_enforce_project(ctx: Context, project: Optional[str]) -> AuthContext:
    """Authenticate MCP request and enforce project access.

    If the agent's key lacks access but the project doesn't exist yet,
    the agent "claims" it.
    """
    auth = await get_mcp_auth(ctx)
    await _try_claim_project(auth, project)
    return auth


async def _authorized_memory(auth: AuthContext, memory_id: str):
    """Return the memory, or 404 if this caller has no business with it.

    The by-id routes took an id and acted on it: any authenticated key could
    edit, delete, or pin any memory in the installation, including another
    tenant's, just by knowing its id.

    404 rather than 403 throughout — telling a caller that someone else's id
    exists is itself the leak.
    """
    mgr = get_manager()
    memory = await mgr.store.get_memory(memory_id)
    if memory is None or not memory.project_id:
        raise HTTPException(status_code=404, detail="Memory not found")

    project = await mgr.store.get_project_by_id(memory.project_id)
    if project is None or project.owner_id != auth.owner_id:
        raise HTTPException(status_code=404, detail="Memory not found")
    if not auth.can_access_project(project.name):
        raise HTTPException(status_code=404, detail="Memory not found")
    return memory


async def _require_memory_access(auth: AuthContext, memory_id: str) -> None:
    """``_authorized_memory`` for callers that report errors as ValueError
    (MCP tools, and REST routes that turn ValueError into 403). Guards the
    by-id arguments that rode along with a project-checked call: a key could
    obsolete any memory in the installation through ``forget_id`` or
    ``supersedes`` just by knowing its id."""
    try:
        await _authorized_memory(auth, memory_id)
    except HTTPException:
        raise ValueError(f"Memory {memory_id} not found") from None


async def _require_session_access(auth: AuthContext, session_id: str) -> None:
    """Refuse to end a session in a project this key cannot access."""
    mgr = get_manager()
    session = await mgr.store.get_session_by_id(session_id)
    if session is None:
        return  # the manager reports an unknown session itself
    project = (await mgr.store.get_project_by_id(session.project_id)
               if session.project_id else None)
    if project is None:
        allowed = auth.can_access_project(None)  # admin / "*" keys only
    else:
        allowed = (project.owner_id == auth.owner_id
                   and auth.can_access_project(project.name))
    if not allowed:
        raise ValueError(f"Session {session_id} not found")


async def _try_claim_project(auth: AuthContext, project: Optional[str]) -> None:
    """If *auth* can't access *project* yet, auto-claim if it doesn't exist.

    Every write and session path, MCP and REST, passes through here, so this is
    also where a scoped key that omits the project is refused. It used to
    return early on a missing project, and the manager then resolved None to
    the owner's ``__global__`` project: OBSERVED 2026-11-24, a key scoped to
    named projects recalled, wrote and obsoleted global memories.
    """
    if auth.can_access_project(project):
        return
    if not project:
        raise ValueError(
            f"API key '{auth.name}' is scoped to specific projects, so "
            f"'project' is required; omitting it would use the global space."
        )

    mgr = get_manager()
    existing = await mgr.get_project(project)
    if existing:
        raise ValueError(
            f"Project '{project}' is already claimed by another key. "
            f"Use a different project name, or ask an admin to grant '{auth.name}' access."
        )
    if not auth.can_claim_project(project):
        raise ValueError(
            f"'{project}' is a reserved project name and cannot be claimed"
        )
    if not auth.api_key_id:
        raise ValueError(
            f"'{auth.name}' authenticated without an API key, so it has no "
            f"grant list to claim '{project}' into"
        )
    if auth.group_id:
        # The whole group gets it, so members never drift apart.
        await mgr.store.add_project_to_group(auth.group_id, project)
    else:
        await mgr.store.add_project_to_api_key(auth.api_key_id, project)
    auth.projects.append(project)
    logger.info(
        f"Key '{auth.name}' claimed project '{project}' in owner {auth.owner_id}"
        + (f" for group '{auth.group_name}'" if auth.group_name else "")
    )


# ── Lifespan ─────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _manager, _reflection_scheduler
    config = default_config()
    _manager = await MemoryManager.create(config)
    set_auth_store(_manager.store)

    # Run pending database migrations
    runner = MigrationRunner(_manager.store.pool)
    await runner.run_pending()

    # Start the reflection scheduler
    from epimneme.scheduler import ReflectionScheduler
    _reflection_scheduler = ReflectionScheduler(_manager, persist=True)
    _reflection_scheduler.start()

    # Admin UI track C: activity shared through the activity_events table.
    get_activity_bus().attach(_manager.store)

    logger.info(
        f"Engram v{VERSION} started — "
        f"embeddings={'on' if _manager._embeddings_enabled else 'off'}, "
        f"reflection={'on' if config.reflection_enabled else 'off'} "
        f"(every {config.reflection_interval_hours}h)"
    )

    # Starlette does not run a mounted sub-application's lifespan, so the
    # StreamableHTTP session manager has to be driven from here or every /mcp
    # request fails with "Task group is not initialized".
    async with mcp.session_manager.run():
        yield

    await _reflection_scheduler.stop()
    await get_activity_bus().detach()
    await _manager.close()
    logger.info("Engram server stopped")


# ── FastAPI App ──────────────────────────────────────────────────────────────

_config = default_config()

app = FastAPI(
    title="Engram",
    description="Persistent memory service for AI coding agents",
    version=VERSION,
    lifespan=lifespan,
)

@app.exception_handler(ReservedProjectName)
async def _reserved_project_name_handler(request, exc: ReservedProjectName):
    """A refused name is a bad request, not a server fault.

    Registered app-wide because several routes create projects, and they should
    all answer the same way.
    """
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# If no explicit origins are configured, fall back to '*' WITHOUT credentials.
# Browsers reject the '*' + credentials combination, so we mirror spec behaviour.
_cors_origins = _config.cors_origins
_cors_allow_credentials = bool(_cors_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins or ["*"],
    allow_credentials=_cors_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate limiting (per-IP token bucket) — must be added AFTER CORS so CORS
# headers are present even on 429 responses.
from epimneme.ratelimit import RATE_LIMIT_ENABLED, RateLimitMiddleware

if RATE_LIMIT_ENABLED:
    app.add_middleware(RateLimitMiddleware)

# Bearer auth for the MCP transport (/sse, /messages). The FastMCP app is
# mounted as a sub-application and so never runs the FastAPI dependency that
# guards /api/*: before this, GET /sse returned 200 and handed a session id to
# anyone. Production was relying on a Traefik HeadersRegexp rule to keep that
# shut, which put a routing rule in charge of security and left the endpoint
# open to anything already inside the network.
# EPIMNEME_MCP_AUTH_REQUIRED=0 restores the old behaviour for local development.
from epimneme.mcp_auth import MCPAuthMiddleware

_MCP_AUTH_REQUIRED = os.environ.get("EPIMNEME_MCP_AUTH_REQUIRED", "1") == "1"
if not _MCP_AUTH_REQUIRED:
    logger.warning(
        "EPIMNEME_MCP_AUTH_REQUIRED=0 — the MCP transport (/sse, /messages) is "
        "UNAUTHENTICATED. Do not run this way with a public route."
    )
app.add_middleware(MCPAuthMiddleware, enabled=_MCP_AUTH_REQUIRED)


# ── Web UI ───────────────────────────────────────────────────────────────────


@app.get("/", include_in_schema=False)
async def root_redirect():
    """The site opens the admin UI (epimneme/ui.py, docs/dashboard-v2.md)."""
    return RedirectResponse("/ui/", status_code=307)


@app.get("/classic", include_in_schema=False)
async def classic_redirect():
    """The old dashboard was retired on 2026-12-18; old bookmarks land on
    the new UI."""
    return RedirectResponse("/ui/", status_code=308)


# ── UI v2: admin ─────────────────────────────────────────────────────────────
# Routes the admin pages (Projects, Agents & groups, Hand-offs) need and no
# existing route gives. All admin-only (require_admin, like /api/admin/keys);
# none changes what an agent key can reach.

from pydantic import BaseModel as _UIBaseModel


@app.get("/api/admin/group-grants")
async def api_ui_group_grants(auth: AuthContext = Depends(require_admin)):
    """Each key group's own project list (GET /api/admin/groups gives only
    the count). The Projects page uses it to say which group holds a project."""
    return {"groups": await get_manager().store.list_key_group_projects()}


async def _ui_owner_buckets() -> dict[str, list[str]]:
    """Hand-off buckets the served owner's live keys reach: ``{bucket: [key
    name, ...]}``. Each key resolves exactly as on its own hand-off routes
    (``bucket_for``: its own entry, else its group's), with the group found
    by the key's group_id, never by matching names, so a key or group of
    another owner that shares a name cannot bring its bucket in."""
    cfg = handoff_mod.get_config()
    store = get_manager().store
    keys = [k for k in await store.list_api_keys() if not k.get("revoked_at")]
    group_name = {g["id"]: g["name"] for g in await store.list_key_groups()}
    out: dict[str, list[str]] = {}
    for k in sorted(keys, key=lambda k: k["name"]):
        try:
            bucket = handoff_mod.bucket_for(cfg, k["name"], group_name.get(k.get("group_id")))
        except handoff_mod.HandoffError:
            continue
        out.setdefault(bucket, []).append(k["name"])
    return out


async def _ui_check_bucket(bucket: str) -> None:
    if not handoff_mod.get_config().enabled:
        raise HTTPException(status_code=503, detail="hand-off storage is not configured on this server")
    if bucket not in await _ui_owner_buckets():
        raise HTTPException(status_code=404, detail=f"bucket '{bucket}' is not a hand-off bucket of yours")


@app.get("/api/admin/handoff/buckets")
async def api_ui_handoff_buckets(auth: AuthContext = Depends(require_admin)):
    """The hand-off buckets, and which keys or groups use each. The browser
    signs in as a person, who has no bucket of their own, so the admin pages
    pick one of these by name."""
    cfg = handoff_mod.get_config()
    if not cfg.enabled:
        return {"enabled": False, "buckets": []}
    buckets = await _ui_owner_buckets()
    return {"enabled": True,
            "buckets": [{"name": b, "holders": h} for b, h in sorted(buckets.items())]}


@app.get("/api/admin/handoff/files")
async def api_ui_handoff_files(
    bucket: str,
    project: str = "",
    limit: int = Query(default=1000, ge=1, le=1000),
    auth: AuthContext = Depends(require_admin),
):
    """Files in one hand-off bucket, under ``<project>/`` or, with no
    project, the whole bucket (first ``limit`` keys)."""
    import asyncio
    await _ui_check_bucket(bucket)
    if project:
        if "/" in project:
            raise HTTPException(status_code=400, detail="project may not contain '/'")
        await _require_existing_project(project)
    try:
        files, truncated = await asyncio.to_thread(
            handoff_mod.list_objects, handoff_mod.get_config(), bucket=bucket,
            prefix=f"{project}/" if project else "", limit=limit)
    except OSError as e:
        logger.warning(f"Hand-off listing failed: {e}")
        raise HTTPException(status_code=502, detail="hand-off storage did not answer")
    for f in files:
        f["project"], _, f["path"] = f["key"].partition("/")
    return {"bucket": bucket, "project": project or None, "files": files, "truncated": truncated}


class _UIHandoffLinkRequest(_UIBaseModel):
    bucket: str
    project: str
    path: str


@app.post("/api/admin/handoff/url")
async def api_ui_handoff_url(req: _UIHandoffLinkRequest, auth: AuthContext = Depends(require_admin)):
    """A download (GET) link for one file in a named bucket. Download only:
    the admin pages never upload."""
    await _ui_check_bucket(req.bucket)
    await _require_existing_project(req.project)
    try:
        out = handoff_mod.make_url(
            handoff_mod.get_config(), key_name=auth.name, project=req.project,
            path=req.path, method="GET", bucket=req.bucket)
    except handoff_mod.HandoffError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    logger.info(f"Hand-off URL for admin '{auth.name}': GET {out['key']} in {out['bucket']}")
    await get_activity_bus().emit(EventType.HANDOFF, f"GET URL issued to {auth.name} (admin UI)",
                                  project=req.project, detail=f"GET {out['key']}")
    return out


# ── UI v2: agents and admin ──────────────────────────────────────────────────
# Group editing, key aliases (board name -> key), the "runs on" note and the
# owner summary, for the Agents & groups, Keys, Overview and Owners pages.
# Admin-only (require_admin), and every store call acts inside the caller's
# owner (current_owner(), bound by get_auth): another owner's group, key or
# alias reads as not found. Agent routes are unchanged.

import re as _ui_re

from epimneme.tenancy import is_reserved_project_name as _ui_reserved

_UI_NAME_RE = _ui_re.compile(r"[A-Za-z0-9._\-]{1,64}")
# A runs-on note is a few words ("gaming-pc, WSL"). A long unbroken token or
# a key's prefix is refused: it is shown on every admin page, never a secret.
_UI_SECRETISH_RE = _ui_re.compile(r"engram_|[A-Za-z0-9+/=_\-]{32,}")
_UI_RUNS_ON_MAX = 120


def _ui_check_name(value: str, what: str) -> str:
    if not _UI_NAME_RE.fullmatch(value or ""):
        raise HTTPException(status_code=400,
                            detail=f"{what} must be 1-64 letters, digits, '.', '_' or '-'")
    return value


def _ui_check_projects(projects: list[str]) -> list[str]:
    if len(projects) > 500:
        raise HTTPException(status_code=400, detail="at most 500 projects per change")
    out = []
    for p in projects:
        p = (p or "").strip()
        if p == "*":
            raise HTTPException(status_code=400, detail="a group cannot hold the '*' wildcard")
        if _ui_reserved(p) or len(p) > 200 or any(c.isspace() for c in p):
            raise HTTPException(status_code=400, detail=f"'{p}' is not a project name a group can hold")
        out.append(p)
    return out


async def _ui_group_or_404(name: str) -> dict:
    g = await get_manager().store.get_key_group(name)
    if not g:
        raise HTTPException(status_code=404, detail=f"no group '{name}'")
    return g


def _ui_group_out(g: dict) -> dict:
    return {"name": g["name"], "projects": g["projects"], "members": g["members"],
            "revoked_members": g["revoked_members"],
            "created_at": g["created_at"].isoformat() if g.get("created_at") else None}


class _UIGroupProjectsReplace(_UIBaseModel):
    projects: list[str]


class _UIGroupProjectsEdit(_UIBaseModel):
    add: list[str] = []
    remove: list[str] = []


class _UIGroupRename(_UIBaseModel):
    name: str


class _UIRunsOn(_UIBaseModel):
    runs_on: Optional[str] = None


class _UIAliasSet(_UIBaseModel):
    key: str


@app.get("/api/admin/groups/{name}")
async def api_ui_group(name: str, auth: AuthContext = Depends(require_admin)):
    """One group of the caller's owner: its project list and its members
    (live and revoked)."""
    return _ui_group_out(await _ui_group_or_404(name))


@app.put("/api/admin/groups/{name}/projects")
async def api_ui_group_projects_replace(
    name: str, req: _UIGroupProjectsReplace, auth: AuthContext = Depends(require_admin)):
    """Replace a group's project list. Members lose any project dropped from
    it unless their own list holds it."""
    projects = _ui_check_projects(req.projects)
    new = await get_manager().store.edit_key_group_projects(name, replace=projects)
    if new is None:
        raise HTTPException(status_code=404, detail=f"no group '{name}'")
    logger.info(f"Admin '{auth.name}' set group '{name}' projects: {new}")
    return {"name": name, "projects": new}


@app.patch("/api/admin/groups/{name}/projects")
async def api_ui_group_projects_edit(
    name: str, req: _UIGroupProjectsEdit, auth: AuthContext = Depends(require_admin)):
    """Add projects to a group and/or remove them (``{"add": [...],
    "remove": [...]}``), in one step."""
    add = _ui_check_projects(req.add)
    remove = [p.strip() for p in req.remove][:500]
    new = await get_manager().store.edit_key_group_projects(name, add=add, remove=remove)
    if new is None:
        raise HTTPException(status_code=404, detail=f"no group '{name}'")
    logger.info(f"Admin '{auth.name}' edited group '{name}': +{add} -{remove}")
    return {"name": name, "projects": new}


@app.put("/api/admin/groups/{name}/name")
async def api_ui_group_rename(name: str, req: _UIGroupRename, auth: AuthContext = Depends(require_admin)):
    """Rename a group. Members keep their grant (they hold the group by id).
    A hand-off bucket mapped to the old name in EPIMNEME_HANDOFF_KEY_BUCKETS
    is not carried over: the answer says so, and the map is the operator's
    to change."""
    new_name = _ui_check_name(req.name.strip(), "group name")
    if new_name == name:
        return {"name": name, "renamed": False}
    ok = await get_manager().store.rename_key_group(name, new_name)
    if ok is None:
        raise HTTPException(status_code=404, detail=f"no group '{name}'")
    if ok is False:
        raise HTTPException(status_code=409, detail=f"the name '{new_name}' is taken")
    out: dict[str, Any] = {"name": new_name, "renamed": True, "old_name": name}
    buckets = handoff_mod.get_config().key_buckets
    if name in buckets and new_name not in buckets:
        out["handoff_note"] = (f"bucket '{buckets[name]}' is mapped to the old name '{name}' in "
                               f"EPIMNEME_HANDOFF_KEY_BUCKETS; members without their own entry "
                               f"have no hand-off bucket until the map names '{new_name}'")
    logger.info(f"Admin '{auth.name}' renamed group '{name}' to '{new_name}'")
    return out


@app.delete("/api/admin/groups/{name}")
async def api_ui_group_delete(name: str, force: bool = False,
                              auth: AuthContext = Depends(require_admin)):
    """Delete a group. Refused (409) while a live key is in it, unless
    ``force=true``, which takes those keys out and deletes the group in one
    transaction; the 409 names them in ``members``. Revoked keys still
    pointing at it are taken out. Projects are not touched."""
    r = await get_manager().store.delete_key_group(name, force=force)
    if r is None:
        raise HTTPException(status_code=404, detail=f"no group '{name}'")
    if not r["deleted"]:
        return JSONResponse(status_code=409, content={
            "detail": f"group '{name}' still holds {len(r['members'])} live key(s): "
                      f"{', '.join(r['members'])}. Take them out of the group first.",
            "members": r["members"]})
    logger.info(f"Admin '{auth.name}' deleted group '{name}'")
    return {"name": name, "deleted": True, "revoked_members_taken_out": r["revoked_members"],
            "members_taken_out": r.get("members_taken_out", [])}


@app.put("/api/admin/keys/{name}/runs-on")
async def api_ui_key_runs_on(name: str, req: _UIRunsOn, auth: AuthContext = Depends(require_admin)):
    """Set or clear (null or empty) a key's "runs on" note: where it is used,
    e.g. a machine name. A note shown to admins, so it must never hold a
    secret: anything that looks like a key or token is refused."""
    note = (req.runs_on or "").strip() or None
    if note is not None:
        if len(note) > _UI_RUNS_ON_MAX:
            raise HTTPException(status_code=400, detail=f"runs-on is at most {_UI_RUNS_ON_MAX} characters")
        if any(not c.isprintable() for c in note):
            raise HTTPException(status_code=400, detail="runs-on may not hold control characters")
        if _UI_SECRETISH_RE.search(note):
            raise HTTPException(status_code=400, detail=(
                "that looks like a key or token. Runs-on is a note shown to admins "
                "(a machine name): never put a secret in it"))
    if not await get_manager().store.set_api_key_runs_on(name, note):
        raise HTTPException(status_code=404, detail=f"no live key '{name}'")
    return {"name": name, "runs_on": note}


@app.get("/api/admin/key-aliases")
async def api_ui_key_aliases(auth: AuthContext = Depends(require_admin)):
    """Board names mapped to keys of the caller's owner, with each key's
    last use. Overview uses it to say when the agent behind a `to:` name
    last used its key."""
    rows = await get_manager().store.list_key_aliases()
    return {"aliases": [
        {"alias": r["alias"], "key": r["key"],
         "last_used": r["last_used"].isoformat() if r.get("last_used") else None,
         "revoked": bool(r.get("revoked_at"))}
        for r in rows]}


@app.put("/api/admin/key-aliases/{alias}")
async def api_ui_key_alias_set(alias: str, req: _UIAliasSet, auth: AuthContext = Depends(require_admin)):
    """Map a board name to a live key of the caller's owner (made, or moved
    if the name was mapped already)."""
    _ui_check_name(alias, "alias")
    out = await get_manager().store.set_key_alias(alias, req.key)
    if out is None:
        raise HTTPException(status_code=404, detail=f"no live key '{req.key}'")
    logger.info(f"Admin '{auth.name}' mapped alias '{alias}' to key '{req.key}'")
    return out


@app.delete("/api/admin/key-aliases/{alias}")
async def api_ui_key_alias_delete(alias: str, auth: AuthContext = Depends(require_admin)):
    if not await get_manager().store.delete_key_alias(alias):
        raise HTTPException(status_code=404, detail=f"no alias '{alias}'")
    return {"alias": alias, "deleted": True}


@app.get("/api/admin/owners")
async def api_ui_owners(auth: AuthContext = Depends(require_admin)):
    """The caller's own owner, with counts. Deliberately not every owner:
    an admin's reach ends at its owner (tenancy.py), so listing the others,
    or even how many there are, would tell one tenant about another."""
    o = await get_manager().store.owner_summary()
    if o.get("created_at") is not None:
        o["created_at"] = o["created_at"].isoformat()
    return {"owners": [o], "scope": "yours"}


# ── end UI v2: agents and admin ──────────────────────────────────────────────


# ── UI v2: knowledge ─────────────────────────────────────────────────────────


@app.get("/api/entities/{entity_name:path}/memories")
async def api_entity_memories(
    entity_name: str,
    project: Optional[str] = None,
    limit: int = Query(default=20, ge=1, le=100),
    auth: AuthContext = Depends(get_auth),
):
    """The current (not obsolete) memories linked to an entity, newest first.

    Added for the Entities page. The entity is looked up as ``explore`` does:
    by name in ``project`` (or in no project when it is omitted). A link can
    join an entity to a memory of another project, so a non-admin key sees
    only the linked memories that belong to the project it named; the rest
    are counted in ``hidden``, not shown.
    """
    auth.enforce_project_access(project)
    mgr = get_manager()
    project_id = await mgr._resolve_project_id(project)
    ids = await mgr.store.get_memories_for_entity(entity_name, project_id=project_id, limit=limit)
    rows, hidden = [], 0
    for mid in ids:
        m = await mgr.store.get_memory(mid)
        if m is None:
            continue
        if auth.role != "admin" and m.project_id != project_id:
            hidden += 1
            continue
        rows.append({
            "id": m.id,
            "kind": m.kind.value if hasattr(m.kind, "value") else m.kind,
            "subject": m.subject,
            "content": (m.content or "")[:300],
            "project_id": m.project_id,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        })
    return {"entity": entity_name, "memories": rows, "hidden": hidden}


# The new UI (dashboard v2) at /ui/, beside the old one until every page is
# ported. See epimneme/ui.py and docs/dashboard-v2.md.
from epimneme.ui import register_ui

register_ui(app)


# ── Health Check (no auth) ───────────────────────────────────────────────────


@app.get("/health")
async def health():
    mgr = get_manager()
    try:
        stats = await mgr.stats()
        return {
            "status": "healthy",
            "version": VERSION,
            "memories": stats["total_memories"],
            "vectors": stats["total_vectors"],
            "entities": stats["total_entities"],
            "embeddings": stats["embeddings_enabled"],
        }
    except Exception as e:
        logger.error("Health check failed: %s", e, exc_info=True)
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "error": "Database connection failed"},
        )


# ── REST API: Sessions ──────────────────────────────────────────────────────


@app.post("/api/sessions/start")
async def api_session_start(
    req: SessionStartRequest,
    auth: AuthContext = Depends(get_auth),
):
    try:
        await _try_claim_project(auth, req.project)
    except ValueError as exc:
        return JSONResponse(status_code=403, content={"error": str(exc)})
    mgr = get_manager()
    bundle = await mgr.session_start(project_name=req.project, task=req.task, tier=req.tier)
    prompt = bundle.to_prompt(tier=req.tier) if req.tier else bundle.to_prompt()
    return {
        "status": "started",
        "session_id": bundle.session_id,
        "context": prompt if prompt.strip() else "No previous context found.",
        "project": bundle.project.model_dump() if bundle.project else None,
        "last_session": bundle.last_session.model_dump() if bundle.last_session else None,
        "memory_count": len(bundle.relevant_memories),
        "entity_count": len(bundle.related_entities),
    }


@app.post("/api/sessions/end")
async def api_session_end(
    req: SessionEndRequest,
    auth: AuthContext = Depends(get_auth),
):
    try:
        await _require_session_access(auth, req.session_id)
    except ValueError as exc:
        return JSONResponse(status_code=404, content={"error": str(exc)})
    mgr = get_manager()
    result = await mgr.session_end(
        session_id=req.session_id, summary=req.summary, handoff=req.handoff
    )
    return {"status": "ended", "message": result}


# ── REST API: Memories ───────────────────────────────────────────────────────


@app.post("/api/memories")
async def api_remember(
    req: StoreMemoryRequest,
    auth: AuthContext = Depends(get_auth),
):
    try:
        await _try_claim_project(auth, req.project)
    except ValueError as exc:
        return JSONResponse(status_code=403, content={"error": str(exc)})
    if req.supersedes:
        try:
            await _require_memory_access(auth, req.supersedes)
        except ValueError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
    mgr = get_manager()
    result = await mgr.remember(
        written_by=auth.name,
        content=req.content,
        kind=req.kind,
        project_name=req.project,
        subject=req.subject,
        tags=req.tags,
        confidence=req.confidence,
        supersedes=req.supersedes,
        related_to=req.related_to if req.related_to else None,
        session_id=req.session_id,
    )
    if isinstance(result, str):
        return {"status": "deduplicated", "message": result}
    response = {
        "id": result.memory.id,
        "kind": result.memory.kind.value,
        "content": result.memory.content[:200],
    }
    if result.potential_conflicts:
        response["potential_conflicts"] = [
            {
                "id": c.memory.id,
                "kind": c.memory.kind.value,
                "content": c.memory.content[:200],
                "similarity": round(c.score, 3),
            }
            for c in result.potential_conflicts
        ]
    return response


@app.put("/api/memories/{memory_id}")
async def api_update_memory(
    memory_id: str,
    req: UpdateMemoryRequest,
    auth: AuthContext = Depends(get_auth),
):
    await _authorized_memory(auth, memory_id)
    mgr = get_manager()
    new_version = await mgr.update_memory(
        memory_id=memory_id,
        content=req.content,
        subject=req.subject,
        tags=req.tags,
        confidence=req.confidence,
        written_by=auth.name,
    )
    if not new_version:
        return JSONResponse(status_code=404, content={"error": "Memory not found"})
    return {
        "id": new_version.id,
        "version": new_version.version,
        "version_of": new_version.version_of,
    }


@app.get("/api/memories/{memory_id}/versions")
async def api_memory_versions(
    memory_id: str,
    auth: AuthContext = Depends(get_auth),
):
    await _authorized_memory(auth, memory_id)
    mgr = get_manager()
    versions = await mgr.get_memory_versions(memory_id)
    return {
        "memory_id": memory_id,
        "versions": [
            {
                "id": m.id,
                "version": m.version,
                "kind": m.kind.value if hasattr(m.kind, 'value') else m.kind,
                "content": m.content,
                "subject": m.subject,
                "tags": m.tags,
                "confidence": m.confidence,
                "created_at": m.created_at.isoformat(),
            }
            for m in versions
        ],
    }


@app.get("/api/memories/search")
async def api_recall(
    query: str,
    project: Optional[str] = None,
    kind: Optional[str] = None,
    tags: Optional[str] = None,
    limit: int = Query(default=10, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    deep: bool = False,
    assemble: bool = False,
    debug: bool = False,
    reference_date: Optional[str] = None,
    skip: Optional[str] = None,
    update_access: bool = True,
    all_projects: bool = False,
    auth: AuthContext = Depends(get_auth),
):
    """Search memories with multi-signal RRF hybrid fusion.

    `skip` (comma-separated post-fusion stage names) and `update_access=false`
    are ablation controls used by `benchmarks/ablate_stages.py`. They let one
    ingested corpus be queried once per configuration; `update_access=false`
    suppresses the decay/access writes so an earlier query cannot change the
    state a later one is scored under. Both default to normal behaviour.

    `all_projects=true` (opt-in; the default with no project is still only
    the memories in no project): search every project this key may read.
    An admin or ``*`` key searches all of its owner's projects, including
    the no-project memories; a scoped key searches its granted projects (its
    own and its group's). Not with `project`, `deep` or `assemble`. Each
    result then carries `project` (its name; null for no project).
    """
    # ── UI v2 track A: cross-project search ──
    search_ids: Optional[list[str]] = None
    if all_projects:
        if project:
            raise HTTPException(status_code=400, detail="pass either project or all_projects, not both")
        if deep or assemble:
            raise HTTPException(status_code=400, detail="all_projects cannot be combined with deep or assemble")
        readable = await _ui_readable_projects(auth)
        search_ids = list(readable)
    else:
        auth.enforce_project_access(project)
    mgr = get_manager()

    skip_stages = [x.strip() for x in skip.split(",") if x.strip()] if skip else []
    if skip_stages:
        valid = POSTFUSION_STAGES | RETRIEVAL_CHANNELS
        unknown = sorted(set(skip_stages) - valid)
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"unknown recall stage(s) to skip: {unknown}; "
                       f"valid: {sorted(valid)}",
            )

    # Parse comma-separated tags
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None

    if deep:
        bundle = await mgr.get_context(query, project_name=project)
        return {"context": bundle.to_prompt() or f"No context found for: {query}"}

    debug_info: Optional[dict] = {} if debug else None

    assembled_context = None
    if assemble:
        # Assembly runs on the full (unpaginated) recall — offset/limit still
        # apply to the raw `results` list below; assembly always sees the
        # same top-`limit` window as page 0, backward-compatible when unused.
        results, assembled = await mgr.recall_assembled(
            query, project_name=project, kind=kind, tags=tag_list,
            limit=limit + offset, reference_date=reference_date,
        )
        assembled_context = {
            "text": assembled.text,
            "excerpt_count": assembled.excerpt_count,
            "char_count": assembled.char_count,
            "truncated": assembled.truncated,
        }
    else:
        # Fetch limit+offset so we can slice for offset-based pagination
        fetch_count = limit + offset
        results = await mgr.recall(
            query, project_name=project, kind=kind, tags=tag_list,
            limit=fetch_count, reference_date=reference_date, debug=debug_info,
            skip=skip_stages, update_access=update_access,
            **({"project_ids": search_ids} if search_ids is not None else {}),
        )

    # has_more is judged before the id guard so a dropped repeat never hides
    # a further page.
    has_more = len(results) == (limit + offset)
    # Guard: one row per memory id. The fusion keys results by id, so a
    # repeat should be impossible; OBSERVED by a client on 2026-12-18 but not
    # reproduced here (cause unknown), so it is dropped rather than trusted.
    _seen: set[str] = set()
    results = [r for r in results
               if not (r.memory.id in _seen or _seen.add(r.memory.id))]
    page = results[offset : offset + limit]
    # total is a lower bound — true total requires a separate count query
    response = {
        "count": len(page),
        "total": len(results),
        "has_more": has_more,
        "limit": limit,
        "offset": offset,
        "results": [
            {
                "id": r.memory.id,
                "kind": r.memory.kind.value,
                "content": r.memory.content,
                "subject": r.memory.subject,
                "score": round(r.score, 3),
                "source": r.source,
                "project_id": r.memory.project_id,
                "version": r.memory.version,
                "version_of": r.memory.version_of,
                "tags": r.memory.tags,
                "pinned": r.memory.pinned,
                "confidence": r.memory.confidence,
                "session_ordinal": r.memory.session_ordinal,
                "written_by": r.memory.written_by,
                "created_at": r.memory.created_at.isoformat() if r.memory.created_at else None,
            }
            for r in page
        ],
    }
    if search_ids is not None:
        for row in response["results"]:
            row["project"] = readable.get(row["project_id"])
    if assembled_context is not None:
        response["assembled_context"] = assembled_context
    if debug_info:
        response["debug"] = debug_info
    return response


@app.delete("/api/memories/{memory_id}")
async def api_forget(
    memory_id: str,
    reason: str = "",
    hard: bool = False,
    auth: AuthContext = Depends(get_auth),
):
    await _authorized_memory(auth, memory_id)
    mgr = get_manager()
    if hard:
        result = await mgr.hard_forget(memory_id, reason=reason)
    else:
        result = await mgr.forget(memory_id, reason=reason)
    return {"message": result}


@app.post("/api/memories/{memory_id}/pin")
async def api_pin_memory(
    memory_id: str,
    auth: AuthContext = Depends(get_auth),
):
    """Pin a memory so it is always included in context and never garbage-collected."""
    await _authorized_memory(auth, memory_id)
    mgr = get_manager()
    ok = await mgr.store.pin_memory(memory_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"message": f"Memory {memory_id[:8]}… pinned"}


@app.post("/api/memories/{memory_id}/unpin")
async def api_unpin_memory(
    memory_id: str,
    auth: AuthContext = Depends(get_auth),
):
    """Remove the pin from a memory."""
    await _authorized_memory(auth, memory_id)
    mgr = get_manager()
    ok = await mgr.store.unpin_memory(memory_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"message": f"Memory {memory_id[:8]}… unpinned"}


# ── REST API: Projects ───────────────────────────────────────────────────────


@app.get("/api/projects")
async def api_list_projects(auth: AuthContext = Depends(get_auth)):
    mgr = get_manager()
    projects = await mgr.list_projects()
    visible = [p for p in projects if auth.can_access_project(p.name)]
    return {"projects": [p.model_dump() for p in visible]}


@app.post("/api/projects")
async def api_create_project(
    req: CreateProjectRequest,
    auth: AuthContext = Depends(get_auth),
):
    auth.enforce_project_access(req.name)
    mgr = get_manager()
    project = await mgr.create_project(
        name=req.name, path=req.path, description=req.description,
        persistent_memories=req.persistent_memories,
        log_mode=req.log_mode,
    )
    return project.model_dump()


# ── File hand-offs (presigned URLs on the S3 store; see handoff.py) ──────────


async def _require_existing_project(project: str) -> None:
    # Files outlive projects (14-day expiry): signing for a name that no
    # longer exists would let whoever claims it next read the old files.
    if not await get_manager().get_project(project):
        raise HTTPException(status_code=404, detail=f"project '{project}' not found")


async def _handoff_url(auth: AuthContext, req: HandoffUrlRequest) -> dict:
    auth.enforce_project_access(req.project)
    await _require_existing_project(req.project)
    try:
        out = handoff_mod.make_url(
            handoff_mod.get_config(), key_name=auth.name, group_name=auth.group_name,
            project=req.project,
            path=req.path, method=req.method, content_length=req.content_length,
            sha256=req.sha256, expires_in=req.expires_in,
        )
    except handoff_mod.HandoffError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    detail = f"{out['method']} {out['key']}"
    if req.content_length is not None:
        detail += f" {req.content_length} bytes"
    if req.sha256:
        detail += f" sha256={req.sha256[:12]}…"
    logger.info(f"Hand-off URL for key '{auth.name}': {detail} in {out['bucket']}")
    await get_activity_bus().emit(EventType.HANDOFF, f"{out['method']} URL issued to {auth.name}",
                                  project=req.project, detail=detail)
    return out


async def _handoff_list(auth: AuthContext, project: str, prefix: str, limit: int) -> dict:
    import asyncio
    auth.enforce_project_access(project)
    await _require_existing_project(project)
    try:
        return await asyncio.to_thread(
            handoff_mod.list_files, handoff_mod.get_config(), key_name=auth.name,
            project=project, prefix=prefix, limit=limit, group_name=auth.group_name)
    except handoff_mod.HandoffError as e:
        raise HTTPException(status_code=e.status, detail=str(e))
    except OSError as e:
        logger.warning(f"Hand-off listing failed: {e}")
        raise HTTPException(status_code=502, detail="hand-off storage did not answer")


@app.post("/api/handoff/url")
async def api_handoff_url(
    req: HandoffUrlRequest,
    auth: AuthContext = Depends(get_auth),
):
    """A short-lived URL to PUT or GET ``<project>/<path>`` in the caller's
    hand-off bucket. A PUT must declare ``content_length`` and send exactly
    that many bytes. The server never sees the file."""
    return await _handoff_url(auth, req)


@app.get("/api/handoff/files")
async def api_handoff_files(
    project: str,
    prefix: str = "",
    limit: int = Query(default=200, ge=1, le=1000),
    auth: AuthContext = Depends(get_auth),
):
    """List hand-off files under ``<project>/<prefix>`` in the caller's bucket.
    Files expire from the store on their own (14 days on this server)."""
    return await _handoff_list(auth, project, prefix, limit)


@app.get("/api/projects/{project_name}/status")
async def api_project_status(
    project_name: str,
    auth: AuthContext = Depends(get_auth),
):
    auth.enforce_project_access(project_name)
    mgr = get_manager()
    existing = await mgr.get_project(project_name)
    if not existing:
        await mgr.create_project(name=project_name)
    status = await mgr.project_status(project_name)
    if "error" in status:
        return JSONResponse(status_code=404, content=status)
    return status


@app.post("/api/projects/{project_name}/persistent")
async def api_set_project_persistent(
    project_name: str,
    auth: AuthContext = Depends(get_auth),
):
    """Enable persistent memories for a project (memories skip decay/GC)."""
    auth.enforce_project_access(project_name)
    mgr = get_manager()
    existing = await mgr.get_project(project_name)
    if not existing:
        return JSONResponse(status_code=404, content={"error": f"Project '{project_name}' not found"})
    ok = await mgr.set_project_persistent(project_name, True)
    if ok:
        bus = get_activity_bus()
        await bus.emit(EventType.SESSION, f"Persistent memories enabled for {project_name}", project=project_name)
    return {"project": project_name, "persistent_memories": True}


@app.delete("/api/projects/{project_name}/persistent")
async def api_unset_project_persistent(
    project_name: str,
    auth: AuthContext = Depends(get_auth),
):
    """Disable persistent memories for a project (memories resume normal decay)."""
    auth.enforce_project_access(project_name)
    mgr = get_manager()
    existing = await mgr.get_project(project_name)
    if not existing:
        return JSONResponse(status_code=404, content={"error": f"Project '{project_name}' not found"})
    ok = await mgr.set_project_persistent(project_name, False)
    if ok:
        bus = get_activity_bus()
        await bus.emit(EventType.SESSION, f"Persistent memories disabled for {project_name}", project=project_name)
    return {"project": project_name, "persistent_memories": False}


async def _set_log_mode(project_name: str, enabled: bool, auth: AuthContext):
    auth.enforce_project_access(project_name)
    mgr = get_manager()
    existing = await mgr.get_project(project_name)
    if not existing:
        return JSONResponse(status_code=404, content={"error": f"Project '{project_name}' not found"})
    ok = await mgr.set_project_log_mode(project_name, enabled)
    if ok:
        bus = get_activity_bus()
        state = "enabled" if enabled else "disabled"
        await bus.emit(EventType.SESSION, f"Log mode {state} for {project_name}", project=project_name)
    return {"project": project_name, "log_mode": enabled}


@app.post("/api/projects/{project_name}/log-mode")
async def api_set_project_log_mode(
    project_name: str,
    auth: AuthContext = Depends(get_auth),
):
    """Turn log mode on: every write is kept (no near-duplicate refusal) and
    reflection neither consolidates nor conflict-resolves the project.
    For message boards."""
    return await _set_log_mode(project_name, True, auth)


@app.delete("/api/projects/{project_name}/log-mode")
async def api_unset_project_log_mode(
    project_name: str,
    auth: AuthContext = Depends(get_auth),
):
    """Turn log mode off: duplicates are refused and reflection resumes."""
    return await _set_log_mode(project_name, False, auth)


# ── REST API: Entities ───────────────────────────────────────────────────────


@app.get("/api/entities")
async def api_list_entities(
    project: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    q: Optional[str] = Query(default=None, max_length=200),
    auth: AuthContext = Depends(get_auth),
):
    """List entities, optionally filtered by project and/or kind.

    Supports pagination via limit/offset.  Returns total count for UI paging.
    `q` (UI v2 track A): keep only entities whose name contains it, case
    ignored; `total` counts the matches.
    """
    auth.enforce_project_access(project)
    mgr = get_manager()
    project_id = None
    if project:
        proj = await mgr.get_project(project)
        if proj:
            project_id = proj.id

    from epimneme.core.models import EntityKind

    kind_enum = EntityKind(kind) if kind else None
    name_q = (q or "").strip() or None
    entities = await mgr.store.list_entities(
        project_id=project_id, kind=kind_enum, limit=limit, offset=offset,
        **({"name_contains": name_q} if name_q else {}),
    )
    total = await mgr.store.count_entities(
        project_id=project_id, kind=kind_enum,
        **({"name_contains": name_q} if name_q else {}),
    )
    results = []
    for e in entities:
        results.append({
            "id": e.id,
            "name": e.name,
            "kind": e.kind.value,
            "project_id": e.project_id,
            "properties": e.properties,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        })
    return {
        "count": len(results),
        "total": total,
        "limit": limit,
        "offset": offset,
        "entities": results,
    }


@app.post("/api/entities")
async def api_track_entity(
    req: TrackEntityRequest,
    auth: AuthContext = Depends(get_auth),
):
    auth.enforce_project_access(req.project)
    mgr = get_manager()
    entity = await mgr.track_entity(
        name=req.name,
        kind=req.kind,
        project_name=req.project,
        properties=req.properties,
    )
    return {"id": entity.id, "name": entity.name, "kind": entity.kind.value}


@app.post("/api/entities/relate")
async def api_relate_entities(
    req: RelateEntitiesRequest,
    auth: AuthContext = Depends(get_auth),
):
    auth.enforce_project_access(req.project)
    mgr = get_manager()
    result = await mgr.relate_entities(
        from_entity=req.from_entity,
        relation=req.relation,
        to_entity=req.to_entity,
        project_name=req.project,
    )
    return {"message": result}


@app.get("/api/entities/{entity_name:path}/explore")
async def api_explore_entity(
    entity_name: str,
    depth: int = Query(default=2, ge=1, le=5),
    direction: str = "both",
    project: Optional[str] = None,
    auth: AuthContext = Depends(get_auth),
):
    auth.enforce_project_access(project)
    mgr = get_manager()
    results = await mgr.explore_entity(
        entity_name=entity_name,
        depth=depth,
        direction=direction,
        project_name=project,
    )
    return {
        "entity": entity_name,
        "connections": [
            {
                "entity": {"name": er.entity.name, "kind": er.entity.kind.value},
                "relationships": [
                    {"relation": r.relation, "to": r.to_entity}
                    for r in er.relationships
                ],
            }
            for er in results
        ],
    }


@app.delete("/api/entities/{entity_id}")
async def api_delete_entity(
    entity_id: str,
    auth: AuthContext = Depends(get_auth),
):
    """Delete an entity and its relationships from the knowledge graph."""
    mgr = get_manager()
    deleted = await mgr.store.delete_entity(entity_id)
    if deleted:
        return {"message": f"Entity '{entity_id}' deleted"}
    return JSONResponse(status_code=404, content={"error": "Entity not found"})


# ── REST API: Graph ──────────────────────────────────────────────────────────


@app.get("/api/graph/entities")
async def api_entity_graph(
    project: Optional[str] = None,
    limit: int = 300,
    auth: AuthContext = Depends(get_auth),
):
    """Entity relationship graph — nodes are entities, edges are relationships."""
    auth.enforce_project_access(project)
    mgr = get_manager()
    return await mgr.store.get_graph_data(project_name=project, limit_nodes=limit)


@app.get("/api/graph/similarity")
async def api_similarity_graph(
    project: Optional[str] = None,
    limit: int = 100,
    threshold: float = 0.75,
    auth: AuthContext = Depends(get_auth),
):
    """Memory similarity graph — nodes are memories, edges are cosine sim > threshold."""
    auth.enforce_project_access(project)
    mgr = get_manager()
    return await mgr.store.get_similarity_graph(
        project_name=project, limit=limit, threshold=threshold
    )


# ── REST API: Bulk Operations ────────────────────────────────────────────────


@app.post("/api/bulk/memories")
async def api_bulk_remember(
    req: BulkRememberRequest,
    auth: AuthContext = Depends(get_auth),
):
    """Store multiple memories in one request. Max 100 per call.

    Dedup and conflict detection run for each item. Items that are
    deduplicated are reported but don't block the rest.
    """
    try:
        await _try_claim_project(auth, req.project)
    except ValueError as exc:
        return JSONResponse(status_code=403, content={"error": str(exc)})

    mgr = get_manager()

    # Pre-compute all embeddings in a single batched model.encode() call
    # (much faster than N individual encode calls inside remember())
    texts = [item.content for item in req.memories]
    embeddings = await mgr._embed_batch(texts)

    results = []
    for item, precomputed in zip(req.memories, embeddings):
        result = await mgr.remember(
            written_by=auth.name,
            content=item.content,
            kind=item.kind,
            project_name=req.project,
            subject=item.subject,
            tags=item.tags,
            confidence=item.confidence,
            related_to=item.related_to if item.related_to else None,
            session_id=req.session_id,
            _precomputed_embedding=precomputed,
        )
        if isinstance(result, str):
            results.append({"status": "deduplicated", "message": result})
        else:
            entry = {"status": "stored", "id": result.memory.id, "kind": result.memory.kind.value}
            if result.potential_conflicts:
                entry["conflicts"] = len(result.potential_conflicts)
            results.append(entry)

    stored = sum(1 for r in results if r["status"] == "stored")
    deduped = sum(1 for r in results if r["status"] == "deduplicated")
    return {
        "total": len(results),
        "stored": stored,
        "deduplicated": deduped,
        "results": results,
    }


@app.post("/api/bulk/entities")
async def api_bulk_entity_track(
    req: BulkEntityRequest,
    auth: AuthContext = Depends(get_auth),
):
    """Track multiple entities in one request. Max 200 per call."""
    auth.enforce_project_access(req.project)
    mgr = get_manager()
    results = []
    for item in req.entities:
        entity = await mgr.track_entity(
            name=item.name,
            kind=item.kind,
            project_name=req.project,
            properties=item.properties,
        )
        results.append({"id": entity.id, "name": entity.name, "kind": entity.kind.value})
    return {"total": len(results), "entities": results}


@app.post("/api/bulk/relationships")
async def api_bulk_relate(
    req: BulkRelateRequest,
    auth: AuthContext = Depends(get_auth),
):
    """Create multiple entity relationships in one request. Max 200 per call."""
    mgr = get_manager()
    # Check every item's project before writing any, so a refusal writes nothing.
    for item in req.relationships:
        auth.enforce_project_access(item.project or req.project)
    results = []
    for item in req.relationships:
        msg = await mgr.relate_entities(
            from_entity=item.from_entity,
            relation=item.relation,
            to_entity=item.to_entity,
            project_name=item.project or req.project,
        )
        results.append(msg)
    return {"total": len(results), "relationships": results}


@app.post("/api/bulk/import")
async def api_bulk_import(
    req: BulkImportRequest,
    auth: AuthContext = Depends(get_auth),
):
    """Import project files or chat exports as memories in bulk.

    Scans a directory, chunks content, deduplicates, and stores as memories.
    Modes:
        project — import source code, configs, docs (25 file types)
        chat    — import conversation exports (Claude JSON, ChatGPT JSON,
                  Claude Code JSONL, plain text)
    """
    import os

    directory = os.path.abspath(req.directory)
    if not os.path.isdir(directory):
        return JSONResponse(status_code=400, content={"error": f"Not a directory: {directory}"})

    path_err = _validate_import_path(directory)
    if path_err:
        return JSONResponse(status_code=403, content={"error": path_err})

    try:
        await _try_claim_project(auth, req.project)
    except ValueError as exc:
        return JSONResponse(status_code=403, content={"error": str(exc)})

    mgr = get_manager()

    if req.mode == "chat":
        chunks, result = import_chat_directory(directory, wing=req.project or "default", limit=req.limit)
    else:
        chunks, result = import_project_files(directory, wing=req.project or "default", limit=req.limit)

    # Store each chunk as a memory
    stored = 0
    store_errors: list[str] = []
    for chunk in chunks:
        try:
            await mgr.remember(
                written_by=auth.name,
                content=chunk.content,
                kind=chunk.kind,
                project_name=req.project,
                subject=chunk.subject,
                tags=chunk.tags,
            )
            stored += 1
        except Exception as e:
            store_errors.append(f"{chunk.source_file}: {e}")

    return {
        "status": "completed",
        "directory": directory,
        "mode": req.mode,
        "files_processed": result.files_processed,
        "files_skipped": result.files_skipped,
        "chunks_found": result.chunks_created,
        "stored": stored,
        "errors": (result.errors + store_errors)[:20],
    }


# ── REST API: Stats ──────────────────────────────────────────────────────────


@app.get("/api/memories/recent")
async def api_recent_memories(
    request: Request,
    auth: AuthContext = Depends(get_auth),
):
    """Get recent memories newest-first with full content.  For the Logger tab.

    Query params:
        limit:   max rows (default 100, max 500)
        offset:  pagination offset (default 0)
        project: filter by project name
        kind:    filter by memory kind
        since:   ISO timestamp — only memories created after this
        tags:    comma-separated; only memories carrying every one of them
        pinned:  true/false — only pinned (or only unpinned) memories
    """
    mgr = get_manager()
    params = request.query_params
    limit = min(int(params.get("limit", "100")), 500)
    offset = int(params.get("offset", "0"))
    project = params.get("project") or None
    kind = params.get("kind") or None
    since = params.get("since") or None
    tag_list = [t.strip() for t in params.get("tags", "").split(",") if t.strip()] or None
    # UI v2 track A: pinned filter. Absent or empty means no filter.
    pinned_raw = (params.get("pinned") or "").strip().lower()
    pinned: Optional[bool] = None
    if pinned_raw in ("1", "true", "yes"):
        pinned = True
    elif pinned_raw in ("0", "false", "no"):
        pinned = False
    elif pinned_raw:
        raise HTTPException(status_code=400, detail="pinned must be true or false")

    # Resolve project name → id
    project_id = None
    if project:
        auth.enforce_project_access(project)
        p = await mgr.store.get_project(project)
        if p:
            project_id = p.id
        else:
            return {"memories": [], "total": 0}

    memories = await mgr.store.get_recent_memories(
        project_id=project_id,
        kind=kind,
        since=since,
        limit=limit,
        offset=offset,
        tags=tag_list,
        **({"pinned": pinned} if pinned is not None else {}),
    )

    # The per-row scope check needs project *names* — `can_access_project`
    # matches against the key's list of names, and passing a project id made it
    # false for every row on any non-admin key. That silently returned an empty
    # listing, which in turn made `clear_project()` (which enumerates through
    # this endpoint) delete nothing at all.
    _project_names: dict[str, str] = {}
    if any(m.project_id for m in memories):
        _project_names = {pr.id: pr.name for pr in await mgr.store.list_projects()}

    return {
        "memories": [
            {
                "id": m.id,
                "kind": m.kind.value,
                "content": m.content,
                "subject": m.subject,
                "project_id": m.project_id,
                "session_id": m.session_id,
                "confidence": m.confidence,
                "tags": m.tags,
                "version": m.version,
                "version_of": m.version_of,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "written_by": m.written_by,
                "pinned": m.pinned,
            }
            for m in memories
            if auth.can_access_project(_project_names.get(m.project_id) if m.project_id else None)
        ],
        "count": len(memories),
        "limit": limit,
        "offset": offset,
    }


# ── UI v2 track A: memories and sessions by id ───────────────────────────────
# Registered here, after /api/memories/search and /api/memories/recent, so the
# {memory_id} path cannot shadow them (FastAPI matches in registration order).


async def _ui_readable_projects(auth: AuthContext) -> dict[str, Optional[str]]:
    """``{project id: name}`` for every project of the caller's owner that
    this key may read; the owner's no-project space maps to None and is
    included only for admin and ``*`` keys (``can_access_project(None)``).
    A scoped key's list already holds its group's projects."""
    from epimneme.tenancy import GLOBAL_PROJECT_NAME
    out: dict[str, Optional[str]] = {}
    for p in await get_manager().store.list_projects(include_global=True):
        if p.owner_id != auth.owner_id:
            continue
        if p.name == GLOBAL_PROJECT_NAME:
            if auth.can_access_project(None):
                out[p.id] = None
        elif auth.can_access_project(p.name):
            out[p.id] = p.name
    return out


def _ui_project_label(project) -> Optional[str]:
    from epimneme.tenancy import GLOBAL_PROJECT_NAME
    if project is None or project.name == GLOBAL_PROJECT_NAME:
        return None
    return project.name


@app.get("/api/memories/{memory_id}")
async def api_get_memory(
    memory_id: str,
    auth: AuthContext = Depends(get_auth),
):
    """One memory by id, with its project's name, writer, pin and where it
    stands in its version chain (``versions``: how many; ``current_id``: the
    version not obsolete, if any). Obsolete versions are returned too, marked
    ``obsolete``. 404 for an id this key cannot read, as on every by-id route."""
    m = await _authorized_memory(auth, memory_id)
    mgr = get_manager()
    project = await mgr.store.get_project_by_id(m.project_id)
    chain = await mgr.get_memory_versions(memory_id)
    current = [v for v in chain if not v.obsolete]
    current.sort(key=lambda v: v.version, reverse=True)
    return {
        "id": m.id,
        "kind": m.kind.value if hasattr(m.kind, "value") else m.kind,
        "content": m.content,
        "subject": m.subject,
        "project_id": m.project_id,
        "project": _ui_project_label(project),
        "session_id": m.session_id,
        "confidence": m.confidence,
        "tags": m.tags,
        "pinned": m.pinned,
        "obsolete": m.obsolete,
        "supersedes": m.supersedes,
        "written_by": m.written_by,
        "version": m.version,
        "version_of": m.version_of,
        "versions": len(chain) or 1,
        "current_id": current[0].id if current else None,
        "access_count": m.access_count,
        "last_accessed": m.last_accessed.isoformat() if m.last_accessed else None,
        "created_at": m.created_at.isoformat() if m.created_at else None,
        "updated_at": m.updated_at.isoformat() if m.updated_at else None,
    }


def _ui_session_row(s: dict) -> dict:
    def iso(v):
        return v.isoformat() if hasattr(v, "isoformat") else v
    return {
        "id": s["id"],
        "project_id": s.get("project_id"),
        "project_name": s.get("project_name"),
        "task": s.get("task"),
        "started_at": iso(s.get("started_at")),
        "ended_at": iso(s.get("ended_at")),
        "summary": s.get("summary"),
        "handoff": s.get("handoff"),
        "session_ordinal": s.get("session_ordinal"),
    }


@app.get("/api/admin/sessions")
async def api_ui_list_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    before: Optional[str] = None,
    project: Optional[str] = None,
    auth: AuthContext = Depends(require_admin),
):
    """Sessions newest-started first, a page at a time (``offset``, or
    ``before`` an ISO time). Admin-only, like ``/api/admin/sessions/open``.
    ``has_more`` says whether an older page exists."""
    from datetime import datetime as _dt
    mgr = get_manager()
    before_dt = None
    if before:
        try:
            before_dt = _dt.fromisoformat(before.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="before must be an ISO time")
    project_id = None
    if project:
        p = await mgr.store.get_project(project)
        if p is None:
            raise HTTPException(status_code=404, detail=f"project '{project}' not found")
        project_id = p.id
    rows = await mgr.store.list_sessions(
        limit=limit + 1, offset=offset, before=before_dt, project_id=project_id)
    from epimneme.tenancy import GLOBAL_PROJECT_NAME
    out = [_ui_session_row(r) for r in rows[:limit]]
    for r in out:
        r["no_project"] = r["project_name"] in (None, GLOBAL_PROJECT_NAME)
        if r["no_project"]:
            r["project_name"] = None
    return {"sessions": out, "count": len(out), "limit": limit, "offset": offset,
            "has_more": len(rows) > limit}


@app.get("/api/sessions/{session_id}")
async def api_get_session(
    session_id: str,
    auth: AuthContext = Depends(get_auth),
):
    """One session by id, with its summary and hand-off. 404 unless the key
    may read the session's project (a session with no project: admin and
    ``*`` keys only), the same rule as ending one."""
    mgr = get_manager()
    session = await mgr.store.get_session_by_id(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    try:
        await _require_session_access(auth, session_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    project = (await mgr.store.get_project_by_id(session.project_id)
               if session.project_id else None)
    row = session.model_dump()
    row["project_name"] = _ui_project_label(project)
    out = _ui_session_row(row)
    out["no_project"] = out["project_name"] is None
    return out


@app.get("/api/stats")
async def api_stats(auth: AuthContext = Depends(get_auth)):
    mgr = get_manager()
    stats = await mgr.stats()
    projects = await mgr.list_projects()
    visible = [p.name for p in projects if auth.can_access_project(p.name)]
    stats["projects"] = visible
    stats["version"] = VERSION
    return stats


@app.get("/api/stats/detailed")
async def api_detailed_stats(auth: AuthContext = Depends(require_admin)):
    """Detailed stats for the dashboard — admin only."""
    mgr = get_manager()
    return await mgr.store.get_detailed_stats()


# ── REST API: Admin ──────────────────────────────────────────────────────────


@app.post("/api/admin/keys")
async def api_create_key(
    req: CreateKeyRequest,
    auth: AuthContext = Depends(require_admin),
):
    mgr = get_manager()
    raw_key = await mgr.store.create_api_key(
        name=req.name,
        role=req.role,
        projects=req.projects,
        expires_in_days=req.expires_in_days,
    )
    return {
        "key": raw_key,
        "name": req.name,
        "role": req.role,
        "projects": req.projects,
    }


@app.get("/api/admin/keys")
async def api_list_keys(auth: AuthContext = Depends(require_admin)):
    mgr = get_manager()
    keys = await mgr.store.list_api_keys()
    for k in keys:
        k.pop("key_hash", None)
    return {"keys": keys}


@app.put("/api/admin/keys/{name}")
async def api_update_key(
    name: str,
    req: UpdateKeyRequest,
    auth: AuthContext = Depends(require_admin),
):
    mgr = get_manager()
    result = await mgr.store.update_api_key(
        name=name, role=req.role, projects=req.projects
    )
    if not result:
        return JSONResponse(
            status_code=404, content={"error": "Key not found or revoked"}
        )
    return result


# ── Key groups ───────────────────────────────────────────────────────────────


@app.post("/api/admin/groups")
async def api_create_group(
    req: CreateKeyGroupRequest,
    auth: AuthContext = Depends(require_admin),
):
    """Create a key group. ``projects`` lists its grant; ``copy_from_key``
    starts it from that key's current list instead (for moving a shared key's
    grant into a group)."""
    mgr = get_manager()
    projects = list(req.projects or [])
    if req.copy_from_key:
        keys = {k["name"]: k for k in await mgr.store.list_api_keys()}
        src = keys.get(req.copy_from_key)
        if not src:
            return JSONResponse(status_code=404, content={"error": f"key '{req.copy_from_key}' not found"})
        projects = list(src.get("projects") or []) + projects
    if any(p == "*" for p in projects):
        return JSONResponse(status_code=400, content={"error": "a group cannot hold the '*' wildcard"})
    try:
        return await mgr.store.create_key_group(req.name, projects)
    except Exception:  # unique name; never echo database text
        logger.exception(f"creating key group '{req.name}' failed")
        return JSONResponse(status_code=409, content={"error": f"could not create group '{req.name}' (name taken?)"})


@app.get("/api/admin/groups")
async def api_list_groups(auth: AuthContext = Depends(require_admin)):
    return {"groups": await get_manager().store.list_key_groups()}


@app.put("/api/admin/keys/{name}/group")
async def api_set_key_group(
    name: str,
    req: SetKeyGroupRequest,
    auth: AuthContext = Depends(require_admin),
):
    """Put a key in a group (``{"group": "work"}``) or take it out
    (``{"group": null}``). The key keeps its own list; the group's is added."""
    ok = await get_manager().store.set_api_key_group(name, req.group)
    if not ok:
        return JSONResponse(status_code=404, content={"error": "key or group not found"})
    return {"key": name, "group": req.group}


@app.get("/api/whoami")
async def api_whoami(auth: AuthContext = Depends(get_auth)):
    """Who the server takes the caller to be: the name it stamps on
    ``written_by``, the role, and how the caller signed in. About the caller
    only, so there is nothing to scope. The UI uses it to mark "you" on the
    boards and to show what a reply will be recorded as."""
    return {
        "name": auth.name,
        "role": auth.role,
        "source": auth.source,
        "group": auth.group_name,
        "all_projects": auth.role == "admin" or "*" in auth.projects,
    }


@app.get("/api/groups/mine")
async def api_my_group(auth: AuthContext = Depends(get_auth)):
    """The caller's group and when each member key was last used.
    Members only: a key sees its own group and nothing else."""
    if not auth.group_id:
        return {"group": None, "members": []}
    members = await get_manager().store.group_members(auth.group_id)
    return {
        "group": auth.group_name,
        "members": [
            {"name": m["name"],
             "last_used": m["last_used"].isoformat() if m.get("last_used") else None}
            for m in members
        ],
    }


@app.delete("/api/admin/keys/{name}")
async def api_revoke_key(
    name: str,
    auth: AuthContext = Depends(require_admin),
):
    mgr = get_manager()
    if await mgr.store.revoke_api_key(name):
        return {"message": f"Key '{name}' revoked"}
    return JSONResponse(
        status_code=404, content={"error": "Key not found or already revoked"}
    )


@app.post("/api/admin/keys/{name}/cycle")
async def api_cycle_key(
    name: str,
    auth: AuthContext = Depends(require_admin),
):
    """Rotate an API key: revoke the old one and issue a new key with the same name/role/projects."""
    mgr = get_manager()
    new_raw_key = await mgr.store.cycle_api_key(name)
    if not new_raw_key:
        return JSONResponse(
            status_code=404, content={"error": "Key not found or already revoked"}
        )
    return {"key": new_raw_key, "name": name, "message": "Key cycled — old key is now revoked"}


@app.post("/api/admin/purge-obsolete")
async def api_purge_obsolete(
    auth: AuthContext = Depends(require_admin),
):
    """Permanently delete all memories marked obsolete. Irreversible."""
    mgr = get_manager()
    count = await mgr.store.purge_obsolete_memories()
    logger.info(f"Purged {count} obsolete memories")
    return {"purged": count, "message": f"Permanently deleted {count} obsolete memories"}


# ── REST API: Session Management ─────────────────────────────────────────────


@app.get("/api/admin/sessions/open")
async def api_list_open_sessions(
    older_than_hours: Optional[float] = None,
    auth: AuthContext = Depends(require_admin),
):
    """List sessions that were started but never ended (potential leaks)."""
    mgr = get_manager()
    sessions = await mgr.store.list_open_sessions(older_than_hours=older_than_hours)
    return {
        "count": len(sessions),
        "sessions": [
            {
                "id": s.id,
                "project_id": s.project_id,
                "task": s.task,
                "started_at": s.started_at.isoformat() if s.started_at else None,
            }
            for s in sessions
        ],
    }


@app.post("/api/admin/sessions/{session_id}/close")
async def api_force_close_session(
    session_id: str,
    request: Request,
    auth: AuthContext = Depends(require_admin),
):
    """Force-close an open session that was never ended."""
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    summary = body.get("summary", "Session force-closed by admin")

    mgr = get_manager()
    closed = await mgr.store.force_close_session(session_id, summary=summary)
    if closed:
        return {"message": f"Session {session_id[:8]}… force-closed"}
    return JSONResponse(
        status_code=404, content={"error": "Session not found or already ended"}
    )


# ── REST API: Backup & Restore ───────────────────────────────────────────────


@app.post("/api/admin/backup")
async def api_create_backup(
    request: Request,
    auth: AuthContext = Depends(require_admin),
):
    """Create a new backup archive of the full database."""
    from epimneme.backup import rotate_backups, save_backup

    mgr = get_manager()
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    label = body.get("label", "")

    result = await save_backup(
        pool=mgr.store.pool,
        backup_dir=mgr.config.backup_dir,
        epimneme_version=VERSION,
        label=label,
    )

    # Auto-rotate old backups
    deleted = rotate_backups(
        mgr.config.backup_dir,
        keep_last=mgr.config.backup_keep_last,
        keep_days=mgr.config.backup_keep_days,
    )
    if deleted:
        result["rotated"] = deleted

    return result


@app.get("/api/admin/backups")
async def api_list_backups(auth: AuthContext = Depends(require_admin)):
    """List available backup files."""
    from epimneme.backup import list_backups

    mgr = get_manager()
    backups = list_backups(mgr.config.backup_dir)
    return {"backups": backups}


@app.post("/api/admin/restore/{filename}")
async def api_restore_backup(
    filename: str,
    request: Request,
    auth: AuthContext = Depends(require_admin),
):
    """Restore from a backup file. Body: {"mode": "merge"} or {"mode": "clean"}."""
    from epimneme.backup import load_backup_file, restore_backup

    mgr = get_manager()
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    mode = body.get("mode", "merge")
    if mode not in ("merge", "clean"):
        return JSONResponse(status_code=400, content={"error": "mode must be 'merge' or 'clean'"})

    try:
        archive = load_backup_file(mgr.config.backup_dir, filename)
    except FileNotFoundError:
        return JSONResponse(status_code=404, content={"error": f"Backup not found: {filename}"})
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})

    result = await restore_backup(
        pool=mgr.store.pool,
        archive=archive,
        mode=mode,
    )
    return result


@app.delete("/api/admin/backups/{filename}")
async def api_delete_backup(
    filename: str,
    auth: AuthContext = Depends(require_admin),
):
    """Delete a backup file."""
    from epimneme.backup import delete_backup

    mgr = get_manager()
    if delete_backup(mgr.config.backup_dir, filename):
        return {"message": f"Backup '{filename}' deleted"}
    return JSONResponse(status_code=404, content={"error": "Backup not found"})


@app.get("/api/admin/backups/{filename}/download")
async def api_download_backup(
    filename: str,
    auth: AuthContext = Depends(require_admin),
):
    """Download a backup file."""
    from fastapi.responses import FileResponse

    mgr = get_manager()
    from epimneme.backup import _safe_backup_path
    try:
        filepath = _safe_backup_path(mgr.config.backup_dir, filename)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "Invalid filename"})
    if not filepath.exists():
        return JSONResponse(status_code=404, content={"error": "Backup not found"})
    return FileResponse(
        path=str(filepath),
        filename=filename,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Reflection API ───────────────────────────────────────────────────────────


@app.get("/api/admin/reflection/status")
async def api_reflection_status(auth: AuthContext = Depends(require_admin)):
    """Get the current reflection scheduler status & history."""
    scheduler = get_scheduler()
    # Last run and history from reflection_runs (shared, kept across restarts).
    return await scheduler.get_status_shared()


@app.post("/api/admin/reflection/run")
async def api_reflection_run(auth: AuthContext = Depends(require_admin)):
    """Trigger an immediate reflection cycle."""
    import asyncio

    scheduler = get_scheduler()

    # Run in background so the HTTP response returns immediately
    async def _run_and_log():
        result = await scheduler.run_now()
        if result.error:
            logger.warning(f"Manual reflection failed: {result.error}")

    asyncio.create_task(_run_and_log())
    return {"message": "Reflection cycle started", "running": True}


# ── Activity Stream API ──────────────────────────────────────────────────────


@app.get("/api/activity")
async def api_activity(
    request: Request,
    auth: AuthContext = Depends(get_auth),
):
    """Poll the activity event stream for the unified logger.

    Query params:
        since:   event ID — only return events newer than this (default 0)
        types:   comma-separated event types to include (default all)
        project: filter by project name (default all)
        limit:   max events (default 200, max 500)
        before:  event ID — only events older than this (paging back; added 2026-12-20)
        agent:   only events caused by this key or sign-in name (added 2026-12-20)

    With the shared table attached (the server), events come from every worker
    and ``id`` is the table's; ``shared`` in the answer says which. Without it
    (tests, a bare manager) this worker's ring buffer answers, as before.
    """
    params = request.query_params
    since = int(params.get("since", "0"))
    types_str = params.get("types", "")
    types = [t.strip() for t in types_str.split(",") if t.strip()] or None
    project = params.get("project") or None
    limit = min(int(params.get("limit", "200")), 500)
    before = int(params.get("before", "0") or 0)
    agent = params.get("agent") or None

    if project:
        auth.enforce_project_access(project)
    bus = get_activity_bus()
    if bus.store is not None:
        return await _activity_shared(bus, auth, since=since, before=before, types=types,
                                      project=project, agent=agent, limit=limit)
    events = await bus.get_events(since=since, types=types, project=project, limit=limit)
    if agent:
        events = [e for e in events if e.get("agent") == agent]
    if before:
        events = [e for e in events if e["id"] < before]
    stats = await bus.get_stats()
    # A scoped key sees only events from projects in its grant; events with
    # no project (system-wide) are for admins. Before 2026-12-18 any key read
    # every project's events, including memory previews (review finding).
    if not (auth.role == "admin" or "*" in auth.projects):
        events = [e for e in events
                  if e.get("project") and auth.can_access_project(e["project"])]
        stats = None

    return {
        "events": events,
        "stats": stats,
        "shared": False,
        "note": "Events are ephemeral (in-memory ring buffer) and lost on restart.",
    }


# ── Admin UI track C: shared activity, diagnostics, board thread index ───────
# Added 2026-12-20 for the admin UI (docs/dashboard-v2.md). Store side:
# stores/ops.py. Every route here uses the same auth as its neighbours.

_WORKER_STARTED = time.time()


async def _activity_shared(bus, auth: AuthContext, *, since: int, before: int,
                           types, project, agent, limit: int) -> dict:
    """/api/activity read from the activity_events table (every worker)."""
    scoped = not (auth.role == "admin" or "*" in auth.projects)
    store = bus.store
    events = await store.list_activity_events(
        owner_id=auth.owner_id, since=since, before=before, types=types,
        project=project, agent=agent, limit=limit,
        # A scoped key sees only its projects' events; events with no
        # project (system-wide) are for admins, as in the buffer path.
        projects_in=list(auth.projects) if scoped else None,
    )
    stats = None
    if not scoped:
        a = await store.activity_stats(auth.owner_id)
        w = bus.writer_stats()
        stats = {
            # Same keys as the buffer's stats, read over the shared table.
            "total_events": a["kept"],
            "events_per_minute": round(a["last_hour"] / 60.0, 1),
            "by_type": a["by_type_24h"],
            "buffer_size": a["kept"],
            "buffer_capacity": w["keep_rows"],
            "uptime_seconds": round(time.time() - _WORKER_STARTED),
            # Added with the table.
            "shared": True,
            "by_type_window": "24h",
            "oldest": a["oldest"],
            "keep_rows": w["keep_rows"],
            "keep_days": w["keep_days"],
            "worker_pid": os.getpid(),
            "worker_queued": w["queued"],
            "worker_dropped": w["dropped"],
        }
    return {
        "events": events,
        "stats": stats,
        "shared": True,
        "note": (f"Events from every worker, kept in the database: the last "
                 f"{bus.writer_stats()['keep_rows']} or {bus.writer_stats()['keep_days']:g} days, "
                 f"whichever is less. Written in batches about once a second."),
    }


def _uvicorn_workers() -> dict:
    """How many worker processes serve this app, read from /proc. OBSERVED, Linux only.

    uvicorn --workers N starts each worker with multiprocessing spawn, so a
    worker's command line holds ``spawn_main`` and its siblings are the
    parent's other children with the same mark. A process that is not such a
    worker is the only one.
    """
    def cmdline(pid: int) -> str:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return ""

    me = os.getpid()
    if "spawn_main" not in cmdline(me):
        return {"count": 1, "how": "single process (not a spawned uvicorn worker)"}
    ppid = os.getppid()
    children: list[int] = []
    try:
        for task in os.listdir(f"/proc/{ppid}/task"):
            with open(f"/proc/{ppid}/task/{task}/children") as f:
                children.extend(int(p) for p in f.read().split())
    except OSError:
        env = os.environ.get("WEB_CONCURRENCY")
        return {"count": int(env) if env and env.isdigit() else None,
                "how": "WEB_CONCURRENCY" if env else "unknown: /proc children not readable"}
    workers = [p for p in children if "spawn_main" in cmdline(p)]
    return {"count": len(workers) or 1, "how": "the parent process's spawned children (/proc)"}


@app.get("/api/admin/diagnostics")
async def api_admin_diagnostics(auth: AuthContext = Depends(require_admin)):
    """Server facts no other route reports: workers, this worker, Postgres,
    the embedding model, the activity writer. Admin only, as /api/stats/detailed.
    Each answer is from the worker that served it (``worker.pid``)."""
    mgr = get_manager()
    cfg = mgr.config
    out: dict = {
        "workers": _uvicorn_workers(),
        "worker": {
            "pid": os.getpid(),
            "started_at": datetime.fromtimestamp(_WORKER_STARTED, timezone.utc).isoformat(),
            "uptime_seconds": round(time.time() - _WORKER_STARTED),
        },
        "embedding": {
            "enabled": bool(mgr._embeddings_enabled),
            "backend": getattr(cfg, "embedding_backend", None),
            "model": cfg.embedding_model,
            "dimension": cfg.embedding_dim,
        },
        "activity": get_activity_bus().writer_stats(),
        "version": VERSION,
    }
    try:
        pool_stats = mgr.store.pool.get_stats()
        out["pool"] = {k: pool_stats.get(k) for k in
                       ("pool_min", "pool_max", "pool_size", "pool_available", "requests_waiting")}
    except Exception:
        out["pool"] = None
    try:
        out["database"] = await mgr.store.database_diagnostics()
    except Exception as e:
        logger.warning("diagnostics: database read failed: %s", e)
        out["database"] = {"error": "Could not read the database facts"}
    return out


def _board_limits(params) -> tuple[int, int]:
    try:
        limit = max(1, min(int(params.get("limit", "100")), 500))
        offset = max(0, int(params.get("offset", "0")))
    except ValueError:
        raise HTTPException(status_code=400, detail="limit and offset must be whole numbers")
    return limit, offset


async def _board_project(auth: AuthContext, project: str):
    """Resolve a board by name with the same checks as reading it via
    /api/memories/recent: project access, then the owner-scoped lookup."""
    auth.enforce_project_access(project)
    p = await get_manager().store.get_project(project)
    if not p:
        raise HTTPException(status_code=404, detail=f"No project named {project!r}")
    return p


@app.get("/api/boards/{project}/threads")
async def api_board_threads(
    project: str,
    request: Request,
    auth: AuthContext = Depends(get_auth),
):
    """A board's thread index, computed in SQL from the message tags.

    Query params:
        state:  open | done | all (default all)
        wait:   only open threads whose latest message is to:<wait>
        thread: only this thread slug ("-" for messages with no thread: tag)
        limit:  default 100, max 500; offset: default 0

    Threads are most recently active first. ``waiting`` (who open threads
    wait on), ``open`` and ``messages`` cover the whole board, not the page.
    The reading is the boards convention in docs/dashboard-v2.md.
    """
    params = request.query_params
    state = params.get("state") or "all"
    if state not in ("open", "done", "all"):
        raise HTTPException(status_code=400, detail="state must be open, done or all")
    limit, offset = _board_limits(params)
    p = await _board_project(auth, project)
    index = await get_manager().store.board_threads(
        p.id, state=state, wait=params.get("wait") or None,
        thread=params.get("thread") or None, limit=limit, offset=offset)
    return {"project": p.name, "log_mode": bool(getattr(p, "log_mode", False)),
            "limit": limit, "offset": offset, **index}


@app.get("/api/boards/{project}/messages")
async def api_board_messages(
    project: str,
    request: Request,
    auth: AuthContext = Depends(get_auth),
):
    """One thread's messages, oldest first, in the shape of /api/memories/recent.

    Query params: thread (required; "-" for no thread: tag), limit (default 100,
    max 500), offset.
    """
    params = request.query_params
    thread = params.get("thread")
    if not thread:
        raise HTTPException(status_code=400, detail="thread is required")
    limit, offset = _board_limits(params)
    p = await _board_project(auth, project)
    store = get_manager().store
    rows = await store.board_messages(p.id, thread, limit=limit, offset=offset)
    memories = [store._row_to_memory(r) for r in rows]
    return {
        "project": p.name,
        "thread": thread,
        "memories": [
            {
                "id": m.id,
                "kind": m.kind.value,
                "content": m.content,
                "subject": m.subject,
                "project_id": m.project_id,
                "session_id": m.session_id,
                "confidence": m.confidence,
                "tags": m.tags,
                "version": m.version,
                "version_of": m.version_of,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "written_by": m.written_by,
                "pinned": m.pinned,
            }
            for m in memories
        ],
        "count": len(memories),
        "limit": limit,
        "offset": offset,
    }

# ── end admin UI track C ─────────────────────────────────────────────────────


# ── MCP Server (SSE transport) ──────────────────────────────────────────────

_extra_hosts = [
    h.strip()
    for h in os.environ.get("EPIMNEME_ALLOWED_HOSTS", "").split(",")
    if h.strip()
]
if _extra_hosts:
    _transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"]
        + [f"{h}:*" for h in _extra_hosts]
        + _extra_hosts,
        allowed_origins=[
            "http://127.0.0.1:*",
            "http://localhost:*",
            "http://[::1]:*",
        ]
        + [f"https://{h}" for h in _extra_hosts],
    )
else:
    _transport_security = None  # SDK defaults

mcp = FastMCP(
    "epimneme",
    instructions=INSTRUCTIONS,
    transport_security=_transport_security,
    # Streamable HTTP in STATELESS mode. The SSE transport keeps its session
    # map in process, which is why this server is pinned to --workers 1: a POST
    # to /messages lands on whichever worker the balancer picks and ~3 in 4 miss
    # (measured: 1 worker 6/6 accepted, 4 workers 2/6). Stateless streamable
    # HTTP carries no cross-request state, so /mcp is safe to serve from any
    # number of workers.
    stateless_http=True,
    # The streamable app carries its own route at `streamable_http_path`
    # (default "/mcp"). Mounting that app at /mcp would serve it from
    # /mcp/mcp, so point the internal route at the mount root.
    streamable_http_path="/",
)
register_skills(mcp)


# ── MCP Tools ────────────────────────────────────────────────────────────────


def _split_list(value: Optional[Union[str, list[str]]], name: str) -> list[str]:
    """Normalise a list-like MCP argument to a list of non-empty strings.

    Agents send these both ways — ``"a,b"`` and ``["a", "b"]`` — so accept a
    comma-separated string or a list of strings. Items are stripped and blanks
    dropped; None, "" and [] give []. Pydantic normally rejects non-string
    list items before we get here; this is the backstop.
    """
    if not value:
        return []
    if isinstance(value, str):
        items = value.split(",")
    else:
        bad = [v for v in value if not isinstance(v, str)]
        if bad:
            raise ValueError(
                f"{name} must be a comma-separated string or a list of strings; "
                f"got non-string item(s): {bad!r}"
            )
        items = value
    return [s for s in (item.strip() for item in items) if s]


@mcp.tool()
async def session_start(
    ctx: Context,
    project: Optional[str] = None,
    task: Optional[str] = None,
    tier: Optional[str] = None,
) -> str:
    """Start a working session — call this FIRST in every conversation.

    Returns previous session context, decisions, known issues, and handoff
    notes so you can pick up where the last agent left off.

    IMPORTANT: The response includes a session_id. You MUST save it and pass
    it to session_end when you are done, and optionally to remember calls.

    Args:
        project: Project name to scope the session to.
        task: Brief description of what you'll work on — improves context relevance.
        tier: Context loading tier — controls how much context is returned.
              L0 = minimal (project header only, ~170 tokens)
              L1 = handoff + pinned + decisions
              L2 = + issues, procedures, preferences
              L3/full = everything including semantic matches and graph (default)
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()
    bundle = await mgr.session_start(project_name=project, task=task, tier=tier)
    prompt = bundle.to_prompt(tier=tier) if tier else bundle.to_prompt()
    header = f"session_id: {bundle.session_id}\n\n"
    if not prompt.strip():
        return (
            header
            + "New session started. No previous context found — this may be a fresh project."
        )
    return header + f"Session started. Here's what I know:\n\n{prompt}"


@mcp.tool()
async def session_end(
    ctx: Context,
    session_id: str,
    summary: str,
    handoff: Optional[str] = None,
) -> str:
    """End your session — call this LAST before you finish.

    Your summary and handoff notes will be shown to the next agent at the
    start of their session. Write them as if briefing a colleague.

    Args:
        session_id: The session_id from session_start (required)
        summary: What you accomplished — be specific about changes made
        handoff: Instructions for the next agent — next steps, blockers, etc.
    """
    auth = await get_mcp_auth(ctx)
    await _require_session_access(auth, session_id)
    mgr = get_manager()
    return await mgr.session_end(
        session_id=session_id, summary=summary, handoff=handoff
    )


@mcp.tool()
async def remember(
    ctx: Context,
    content: str,
    kind: str = "fact",
    project: Optional[str] = None,
    subject: Optional[str] = None,
    tags: Optional[Union[str, list[str]]] = None,
    confidence: float = 1.0,
    supersedes: Optional[str] = None,
    related_to: Optional[Union[str, list[str]]] = None,
    forget_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Store a memory that persists across sessions and agents.

    Use this to record anything a future agent should know. Write content as
    a self-contained statement — another agent will read it without your context.

    Kind guide:
      fact       — objective truth ("PostgreSQL runs on port 5432")
      decision   — a choice that was made and why
      procedure  — how to do something
      pattern    — recurring observation
      preference — user or team preference
      observation — something noticed
      issue      — a known problem

    Args:
        content: The memory — be specific, self-contained, and concise
        kind: One of: fact, decision, procedure, pattern, preference, observation, issue
        project: Project name to scope to (omit for cross-project knowledge)
        subject: Topic identifier — a file path, module name, or concept
        tags: Tags, as a comma-separated string or a list of strings
              (e.g. "auth,security,login" or ["auth", "security", "login"])
        confidence: 0.0-1.0 certainty (default 1.0, lower if speculative)
        supersedes: ID of a previous memory this corrects or replaces
        related_to: Entity names to link in the knowledge graph, as a
              comma-separated string or a list of strings
              (e.g. "auth.py,login" or ["auth.py", "login"])
        forget_id: Pass a memory ID here to mark it obsolete (content becomes the reason)
        session_id: Session ID from session_start (links memory to this session)
    """
    auth = await _mcp_enforce_project(ctx, project)
    mgr = get_manager()

    if forget_id:
        await _require_memory_access(auth, forget_id)
        return await mgr.forget(forget_id, reason=content)
    if supersedes:
        await _require_memory_access(auth, supersedes)

    tag_list = _split_list(tags, "tags")
    entity_list = _split_list(related_to, "related_to")

    result = await mgr.remember(
        written_by=auth.name,
        content=content,
        kind=kind,
        project_name=project,
        subject=subject,
        tags=tag_list,
        confidence=confidence,
        supersedes=supersedes,
        related_to=entity_list if entity_list else None,
        session_id=session_id,
    )
    if isinstance(result, str):
        return result  # dedup message
    msg = f"Stored [{result.memory.kind.value}] {result.memory.id[:8]}…: {content[:100]}"
    if result.potential_conflicts:
        msg += "\n\n⚠️ Potential conflicts with existing memories:"
        for c in result.potential_conflicts:
            msg += (
                f"\n- ({c.score:.2f}) {c.memory.kind.value}: "
                f"{c.memory.content[:120]}\n"
                f"  id: {c.memory.id}  "
                f"(use supersedes='{c.memory.id}' to replace)"
            )
    return msg


@mcp.tool()
async def recall(
    ctx: Context,
    query: str,
    project: Optional[str] = None,
    kind: Optional[str] = None,
    tags: Optional[Union[str, list[str]]] = None,
    limit: int = 10,
    deep: bool = False,
    assemble: bool = False,
) -> str:
    """Search for relevant memories using semantic similarity and keywords.

    Use this when you need to find what's been recorded about a topic.
    Results are ranked by relevance. Use deep=True for rich context including
    knowledge graph traversal.

    Args:
        query: What you're looking for — natural language works best
        project: Scope search to a specific project
        kind: Filter by memory kind (e.g. "decision", "issue")
        tags: Tags to filter by, as a comma-separated string or a list of
              strings (e.g. "auth,security" or ["auth", "security"]) — only
              returns memories with ALL specified tags
        limit: Maximum results (default 10)
        deep: If True, returns rich context bundle with graph traversal
        assemble: If True, also returns a deterministically assembled context
            block (precomputed date arithmetic, supersession pruning,
            chronological grouping) better suited for a reader LLM than the
            raw ranked list
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()

    tag_list = _split_list(tags, "tags") or None

    if deep:
        bundle = await mgr.get_context(query, project_name=project)
        return bundle.to_prompt() or f"No context found for: {query}"

    if assemble:
        results, assembled = await mgr.recall_assembled(query, project_name=project, kind=kind, tags=tag_list, limit=limit)
        if not results:
            return f"No memories found for: {query}"
        return f"Assembled context ({assembled.excerpt_count} excerpts):\n\n{assembled.text}"

    results = await mgr.recall(query, project_name=project, kind=kind, tags=tag_list, limit=limit)
    if not results:
        return f"No memories found for: {query}"

    lines = [f"Found {len(results)} memories:\n"]
    for r in results:
        m = r.memory
        score = f"{r.score:.2f}"
        project_tag = f" @{m.project_id[:8]}" if m.project_id else " @global"
        subject_tag = f" [{m.subject}]" if m.subject else ""
        lines.append(
            f"- ({score}) **{m.kind.value}**{subject_tag}{project_tag}: {m.content}"
        )
        lines.append(f"  id: {m.id}")
    return "\n".join(lines)


@mcp.tool()
async def project_status(
    ctx: Context,
    project: str,
    description: Optional[str] = None,
    path: Optional[str] = None,
) -> str:
    """Get a project's status, stats, and recent activity. Auto-registers new projects.

    Call this to understand a project's current state: memory count, entity
    count, open issues, last session summary, and recent decisions.
    If the project doesn't exist yet, it will be created.

    Args:
        project: Project name (e.g. "epimneme", "dns-redirect")
        description: One-line description (only needed for new projects)
        path: Filesystem path to the project root (only for new projects)
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()

    existing = await mgr.get_project(project)
    if not existing:
        await mgr.create_project(name=project, path=path, description=description)

    status = await mgr.project_status(project)
    if "error" in status:
        return status["error"]

    stats = await mgr.stats()
    lines = [f"## {project}\n"]
    lines.append(f"- Memories: {status['memory_count']}")
    lines.append(f"- Entities: {status['entity_count']}")
    lines.append(f"- Open issues: {status['open_issues']}")

    if status.get("entities_by_kind"):
        lines.append(
            f"- Entity breakdown: {json.dumps(status['entities_by_kind'])}"
        )

    if status.get("last_session"):
        s = status["last_session"]
        lines.append("\n### Last Session")
        if s.get("task"):
            lines.append(f"Task: {s['task']}")
        if s.get("summary"):
            lines.append(f"Summary: {s['summary'][:300]}")

    if status.get("recent_decisions"):
        lines.append("\n### Recent Decisions")
        for d in status["recent_decisions"]:
            lines.append(f"- {d['content'][:200]}")

    all_projects = await mgr.list_projects()
    lines.append("\n### Engram Stats")
    lines.append(f"- Total memories: {stats['total_memories']}")
    lines.append(f"- Total entities: {stats['total_entities']}")
    lines.append(
        f"- Projects: {', '.join(p.name for p in all_projects)}"
    )
    lines.append(
        f"- Embeddings: {'enabled' if stats['embeddings_enabled'] else 'disabled (FTS only)'}"
    )

    return "\n".join(lines)


@mcp.tool()
async def entity_track(
    ctx: Context,
    name: str,
    kind: str,
    project: Optional[str] = None,
    properties: Optional[dict[str, Any]] = None,
) -> str:
    """Track an entity in the knowledge graph. Creates or updates.

    Use this to register important things you encounter — files, modules,
    tools, people, concepts. Once tracked, entities can be linked to memories
    and to each other.

    Entity kinds: project, file, module, concept, tool, person, library, config, command

    Args:
        name: Entity name (e.g. "postgresql.py", "auth-module", "React")
        kind: One of: project, file, module, concept, tool, person, library, config, command
        project: Project to scope to (entities without a project are global)
        properties: Key-value metadata (e.g. {"language": "python", "version": "3.12"})
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()
    entity = await mgr.track_entity(
        name=name,
        kind=kind,
        project_name=project,
        properties=properties or {},
    )
    return f"Tracking entity: {entity.name} ({entity.kind.value})"


@mcp.tool()
async def entity_relate(
    ctx: Context,
    from_entity: str,
    relation: str,
    to_entity: str,
    project: Optional[str] = None,
) -> str:
    """Create a directed relationship between two entities.

    Builds the knowledge graph edges. Both entities are auto-created if
    they don't exist yet (as kind=concept). Pass the project the entities
    belong to: with it, names resolve to that project's entities (else the
    global ones) and new ones are made there; without it, only global
    entities are used, and a project entity gets a separate global copy.

    Common relations: depends_on, part_of, uses, implements, created_by,
    replaces, tests, configures, deploys, calls, extends, contains

    Args:
        from_entity: Source entity name (the subject)
        relation: Relationship type (verb-like, e.g. "depends_on")
        to_entity: Target entity name (the object)
        project: Project whose entities to join (recommended)
    """
    if project:
        await _mcp_enforce_project(ctx, project)
    else:
        await get_mcp_auth(ctx)
    mgr = get_manager()
    return await mgr.relate_entities(
        from_entity=from_entity, relation=relation, to_entity=to_entity,
        project_name=project,
    )


@mcp.tool()
async def entity_explore(
    ctx: Context,
    entity: str,
    depth: int = 2,
    direction: str = "both",
    project: Optional[str] = None,
) -> str:
    """Explore the knowledge graph from an entity — see what's connected.

    Use this to understand the relationships around a concept, file, or module.
    Returns connected entities and their relationships up to N hops away.

    Args:
        entity: Starting entity name (e.g. "auth-module")
        depth: How many hops to traverse (1-5, default 2)
        direction: "outgoing" (what it uses), "incoming" (what uses it), or "both"
        project: Scope traversal to a project
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()
    results = await mgr.explore_entity(
        entity_name=entity,
        depth=depth,
        direction=direction,
        project_name=project,
    )

    if not results:
        return f"No connections found for entity: {entity}"

    lines = [f"Graph from '{entity}' (depth={depth}, {direction}):\n"]
    for er in results:
        e = er.entity
        lines.append(f"- **{e.name}** ({e.kind.value})")
        for r in er.relationships:
            lines.append(f"    --[{r.relation}]--> {r.to_entity}")
    return "\n".join(lines)


@mcp.tool()
async def project_set_persistent(
    ctx: Context,
    project: str,
    enabled: bool = True,
) -> str:
    """Enable or disable persistent memories for a project.

    When enabled, ALL memories in the project skip decay and garbage
    collection — they never fade.  When disabled, memories resume
    normal decay behavior.  Default for all projects is non-persistent
    (memories fade naturally over time).

    Agents can always delete individual memories regardless of this setting.

    Args:
        project: Project name
        enabled: True to make memories persistent, False to allow normal decay
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()
    existing = await mgr.get_project(project)
    if not existing:
        return f"Error: project '{project}' not found"
    ok = await mgr.set_project_persistent(project, enabled)
    if ok:
        bus = get_activity_bus()
        state = "enabled" if enabled else "disabled"
        await bus.emit(EventType.SESSION, f"Persistent memories {state} for {project}", project=project)
        return f"Persistent memories {'enabled' if enabled else 'disabled'} for project '{project}'"
    return f"No changes made (project '{project}' may already have that setting)"


@mcp.tool()
async def handoff_url(
    ctx: Context,
    project: str,
    path: str,
    method: str = "GET",
    content_length: Optional[int] = None,
    sha256: Optional[str] = None,
    expires_in: Optional[int] = None,
) -> str:
    """Get a short-lived URL to upload (PUT) or download (GET) a file hand-off.

    Files live in object storage, not in memory: this returns a presigned URL
    for ``<project>/<path>`` in your key's hand-off bucket. Files expire on
    their own after about two weeks. Never hand off secrets or keys.

    To share a file: compute its size and sha256, call with method="PUT",
    content_length=<bytes>, sha256=<hex>, upload with
    ``curl --fail -T <file> '<url>'``, then post a message carrying the
    returned ``file:`` tag and ``sha256:`` tag. The receiver calls with
    method="GET", downloads with ``curl --fail -o <file> '<url>'`` and checks
    the sha256.

    Args:
        project: a project your key can access
        path: relative path inside the project, e.g. "reports/sr032.sql"
        method: "PUT" or "GET"
        content_length: exact size in bytes (required for PUT)
        sha256: lowercase hex digest, echoed back as a tag
        expires_in: URL lifetime in seconds, 60-3600 (default 900)
    """
    auth = await get_mcp_auth(ctx)
    req = HandoffUrlRequest(project=project, path=path, method=method,
                            content_length=content_length, sha256=sha256,
                            expires_in=expires_in)
    try:
        out = await _handoff_url(auth, req)
    except HTTPException as e:
        return f"Error: {e.detail}"
    return json.dumps(out, indent=2)


@mcp.tool()
async def handoff_files(
    ctx: Context,
    project: str,
    prefix: str = "",
    limit: int = 200,
) -> str:
    """List hand-off files under ``<project>/<prefix>`` in your key's bucket
    (path, size, last_modified). Files expire on their own after about two
    weeks.

    Args:
        project: a project your key can access
        prefix: optional relative path prefix, e.g. "reports/"
        limit: most files to return (1-1000)
    """
    auth = await get_mcp_auth(ctx)
    try:
        out = await _handoff_list(auth, project, prefix, max(1, min(limit, 1000)))
    except HTTPException as e:
        return f"Error: {e.detail}"
    return json.dumps(out, indent=2)


@mcp.tool()
async def project_set_log_mode(
    ctx: Context,
    project: str,
    enabled: bool = True,
) -> str:
    """Turn log mode on or off for a project (for message boards).

    In log mode every write is kept as written: near-duplicates are not
    refused, and the nightly reflection neither merges similar memories nor
    retires older facts contradicted by newer ones. Decay and garbage
    collection are separate: see project_set_persistent.

    Args:
        project: Project name
        enabled: True for log mode, False for normal dedup and reflection
    """
    await _mcp_enforce_project(ctx, project)
    mgr = get_manager()
    existing = await mgr.get_project(project)
    if not existing:
        return f"Error: project '{project}' not found"
    ok = await mgr.set_project_log_mode(project, enabled)
    if ok:
        bus = get_activity_bus()
        state = "enabled" if enabled else "disabled"
        await bus.emit(EventType.SESSION, f"Log mode {state} for {project}", project=project)
        return f"Log mode {state} for project '{project}'"
    return f"No changes made to project '{project}'"


@mcp.tool()
async def bulk_import(
    ctx: Context,
    directory: str,
    mode: str = "project",
    project: Optional[str] = None,
    limit: int = 500,
) -> str:
    """Import files from a directory into engram as memories.

    Scans a directory, chunks the content, and stores each chunk as a
    memory. Supports two modes:

    - **project**: Import source code, configs, docs, and other project
      files (25 file types including .py, .ts, .md, .yaml, etc.)
    - **chat**: Import conversation exports — auto-detects Claude JSON,
      ChatGPT JSON, Claude Code JSONL, and plain text formats.

    Args:
        directory: Absolute path to the directory to import.
        mode: Import mode — "project" for code/docs, "chat" for conversations.
        project: Project to store the memories under.
        limit: Maximum number of files to process (default 500, max 5000).
    """
    import os

    auth = await _mcp_enforce_project(ctx, project)
    directory = os.path.abspath(directory)
    if not os.path.isdir(directory):
        return f"Error: not a directory: {directory}"

    path_err = _validate_import_path(directory)
    if path_err:
        return f"Error: {path_err}"

    mgr = get_manager()
    limit = max(1, min(limit, 5000))

    if mode == "chat":
        chunks, result = import_chat_directory(directory, wing=project or "default", limit=limit)
    else:
        chunks, result = import_project_files(directory, wing=project or "default", limit=limit)

    stored = 0
    store_errors: list[str] = []
    for chunk in chunks:
        try:
            await mgr.remember(
                written_by=auth.name,
                content=chunk.content,
                kind=chunk.kind,
                project_name=project,
                subject=chunk.subject,
                tags=chunk.tags,
            )
            stored += 1
        except Exception as e:
            store_errors.append(str(e))

    lines = [
        f"Bulk import completed ({mode} mode):",
        f"  Directory: {directory}",
        f"  Files processed: {result.files_processed}",
        f"  Files skipped: {result.files_skipped}",
        f"  Chunks created: {result.chunks_created}",
        f"  Memories stored: {stored}",
    ]
    if result.errors or store_errors:
        all_errs = (result.errors + store_errors)[:10]
        lines.append(f"  Errors ({len(result.errors) + len(store_errors)} total):")
        for err in all_errs:
            lines.append(f"    - {err}")
    return "\n".join(lines)


# ── Mount MCP on / ──────────────────────────────────────────────────────────
# The FastMCP SSE transport is mounted as a sub-application.
# Clients connect to /sse for the SSE stream and /messages for posting.
# Main app routes (/, /api/*, /health) take precedence.

# Streamable HTTP at /mcp (stateless, multi-worker safe) — mounted first so the
# catch-all SSE mount at "/" cannot shadow it.
#
# Starlette hands a mounted sub-application an EMPTY path for a request to the
# mount point itself, so with `streamable_http_path="/"` a POST to /mcp 404s
# while /mcp/ works. Clients overwhelmingly write /mcp, so redirect the
# slashless spelling. 307 preserves both method and body, which matters because
# every MCP call is a POST with a JSON-RPC payload.
from fastapi.responses import RedirectResponse


@app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def _mcp_slash_redirect() -> RedirectResponse:
    return RedirectResponse("/mcp/", status_code=307)


streamable_app = mcp.streamable_http_app()
app.mount("/mcp", streamable_app)

# Legacy SSE transport. Stateful and therefore single-worker only; kept so
# existing clients keep working while they migrate to /mcp.
mcp_app = mcp.sse_app()
app.mount("/", mcp_app)


# ── Entry point ──────────────────────────────────────────────────────────────


def main():
    import uvicorn

    uvicorn.run(
        "engram.server:app",
        host="0.0.0.0",
        port=8000,
        log_level="info",
    )


if __name__ == "__main__":
    main()
