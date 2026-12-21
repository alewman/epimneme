"""Activity event bus — ring buffer plus a shared, capped table.

Captures all meaningful engram operations (writes, reads, sessions, entities,
reflection, dedup, etc.) in a lightweight ring buffer that the dashboard polls
via ``GET /api/activity``.

Since 2026-12-20 (admin UI track C) a worker whose bus has a store attached
(``attach``, done in the server lifespan) also queues each event for the
``activity_events`` table, so every worker reads every worker's events. The
write path stays off the request: ``emit`` only appends to a list, and a
background task inserts the queue in one batch about once a second. If the
database refuses, the batch is dropped with a warning and requests carry on.
The table is pruned to the last ``EPIMNEME_ACTIVITY_KEEP_ROWS`` rows or
``EPIMNEME_ACTIVITY_KEEP_DAYS`` days, whichever keeps less. It is an
operational view, not an audit log.

Each event carries ``agent``: the key name (or sign-in) of the caller it was
emitted for, read from a contextvar that auth sets with the owner.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from .tenancy import current_owner

logger = logging.getLogger("engram.activity")

# ── Ambient agent ────────────────────────────────────────────────────────────
# The name of the caller being served, set where an AuthContext is minted
# (auth._activate), like the owner in tenancy.py. emit() stamps it on events
# that do not name an agent. Background jobs (the reflection loop) have none.

_current_agent: ContextVar[Optional[str]] = ContextVar("epimneme_current_agent", default=None)


def current_agent() -> Optional[str]:
    return _current_agent.get()


def set_current_agent(name: Optional[str]):
    """Bind the caller's name for this task. Returns the token to reset with."""
    return _current_agent.set(name or None)


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


KEEP_ROWS = int(_env_number("EPIMNEME_ACTIVITY_KEEP_ROWS", 20000))
KEEP_DAYS = _env_number("EPIMNEME_ACTIVITY_KEEP_DAYS", 14)
FLUSH_SECONDS = 1.0       # how often the queue is written
PRUNE_SECONDS = 60.0      # how often each worker prunes the table
MAX_PENDING = 5000        # queue bound while the database is unreachable


class EventType(str, Enum):
    """Activity event types shown in the unified logger."""

    WRITE = "write"           # remember() stored a memory
    RECALL = "recall"         # recall() / search
    SESSION = "session"       # session_start / session_end
    ENTITY = "entity"         # entity_track / entity_relate / entity_explore
    REFLECT = "reflect"       # reflection cycle GC / consolidate / conflict resolution
    DEDUP = "dedup"           # duplicate blocked by simhash or semantic dedup
    FORGET = "forget"         # memory marked obsolete
    CONFLICT = "conflict"     # potential conflict surfaced during write
    HANDOFF = "handoff"       # presigned hand-off URL issued or files listed


# Color assignments for each type (used by dashboard)
EVENT_COLORS = {
    EventType.WRITE: "#3fb950",      # green
    EventType.RECALL: "#58a6ff",     # blue
    EventType.SESSION: "#bc8cff",    # purple
    EventType.ENTITY: "#d29922",     # yellow
    EventType.REFLECT: "#f0883e",    # orange
    EventType.DEDUP: "#8b949e",      # gray
    EventType.FORGET: "#f85149",     # red
    EventType.CONFLICT: "#d29922",   # yellow/warning
    EventType.HANDOFF: "#39c5cf",    # teal
}


@dataclass
class ActivityEvent:
    """A single activity event in the ring buffer."""

    id: int
    ts: str  # ISO 8601
    type: str
    summary: str
    project: Optional[str] = None
    agent: Optional[str] = None
    detail: Optional[str] = None
    memory_id: Optional[str] = None
    _epoch: float = field(default_factory=time.time, repr=False)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("_epoch", None)
        return d


class ActivityBus:
    """Thread-safe in-memory ring buffer for activity events.

    Max ``capacity`` events are kept.  Consumers poll with ``since=<last_id>``
    to get only new events since their last fetch.
    """

    def __init__(self, capacity: int = 2000) -> None:
        self._capacity = capacity
        self._events: list[ActivityEvent] = []
        self._counter = 0
        self._lock = asyncio.Lock()
        # Per-type counters (for dashboard rate display)
        self._type_counts: dict[str, int] = {}
        self._started_at = time.time()
        # Shared table (attach): queue, writer task, counters for diagnostics.
        self._store: Any = None
        self._pending: list[dict[str, Any]] = []
        self._writer: Optional[asyncio.Task] = None
        self._written = 0
        self._dropped = 0
        self._last_error: Optional[str] = None

    # ── Shared table ─────────────────────────────────────────────────────

    @property
    def store(self) -> Any:
        """The store events are shared through, or None (this worker only)."""
        return self._store

    def attach(self, store: Any) -> None:
        """Share events through ``store`` and start the background writer.

        Call from a running event loop (the server lifespan).
        """
        self._store = store
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write_loop())

    async def detach(self) -> None:
        """Stop the writer, writing what is queued first (best effort)."""
        task, self._writer = self._writer, None
        if task:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.flush()
        except Exception:
            pass
        self._store = None

    async def flush(self) -> int:
        """Write the queue in one batch. On failure the batch is dropped."""
        if not self._pending or self._store is None:
            return 0
        batch, self._pending = self._pending, []
        try:
            await self._store.insert_activity_events(batch)
        except Exception as e:  # never let the feed hurt anything else
            self._dropped += len(batch)
            if str(e) != self._last_error:
                logger.warning("activity: dropped %d events, table write failed: %s", len(batch), e)
            self._last_error = str(e)
            return 0
        self._written += len(batch)
        self._last_error = None
        return len(batch)

    async def _write_loop(self) -> None:
        last_prune = 0.0
        while True:
            try:
                await asyncio.sleep(FLUSH_SECONDS)
                await self.flush()
                now = time.monotonic()
                if self._store is not None and now - last_prune >= PRUNE_SECONDS:
                    last_prune = now
                    await self._store.prune_activity_events(KEEP_ROWS, KEEP_DAYS)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("activity: writer error: %s", e)

    def writer_stats(self) -> dict[str, Any]:
        return {
            "shared": self._store is not None,
            "queued": len(self._pending),
            "written": self._written,
            "dropped": self._dropped,
            "last_error": self._last_error,
            "keep_rows": KEEP_ROWS,
            "keep_days": KEEP_DAYS,
        }

    async def emit(
        self,
        event_type: EventType | str,
        summary: str,
        *,
        project: str | None = None,
        agent: str | None = None,
        detail: str | None = None,
        memory_id: str | None = None,
    ) -> ActivityEvent:
        """Emit an activity event into the ring buffer and text log."""
        etype = event_type.value if isinstance(event_type, EventType) else event_type
        if agent is None:
            agent = current_agent()
        now = datetime.now(timezone.utc)
        async with self._lock:
            self._counter += 1
            event = ActivityEvent(
                id=self._counter,
                ts=now.isoformat(),
                type=etype,
                summary=summary,
                project=project,
                agent=agent,
                detail=detail,
                memory_id=memory_id,
            )
            self._events.append(event)
            # Trim to capacity
            if len(self._events) > self._capacity:
                self._events = self._events[-self._capacity:]
            # Update counter
            self._type_counts[etype] = self._type_counts.get(etype, 0) + 1
            # Queue for the shared table: a list append, nothing awaited.
            if self._store is not None:
                self._pending.append({
                    "ts": now, "type": etype, "summary": summary, "project": project,
                    "agent": agent, "detail": detail, "memory_id": memory_id,
                    "owner_id": current_owner(), "pid": os.getpid(),
                })
                if len(self._pending) > MAX_PENDING:
                    over = len(self._pending) - MAX_PENDING
                    del self._pending[:over]
                    self._dropped += over

        # Write to disk outside the lock (fire-and-forget, never block the bus)
        try:
            from .textlog import log_event_to_disk
            await log_event_to_disk(event)
        except Exception:
            pass  # Disk logging must never break the activity bus

        return event

    async def get_events(
        self,
        since: int = 0,
        types: list[str] | None = None,
        project: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Get events newer than ``since`` (event ID), optionally filtered by type/project."""
        async with self._lock:
            events = self._events
            if since:
                events = [e for e in events if e.id > since]
            if types:
                type_set = set(types)
                events = [e for e in events if e.type in type_set]
            if project:
                events = [e for e in events if e.project == project]
            # Return newest first (reverse chronological), capped at limit
            return [e.to_dict() for e in reversed(events[-limit:])]

    async def get_stats(self) -> dict[str, Any]:
        """Get activity stats for the dashboard header."""
        async with self._lock:
            uptime = time.time() - self._started_at
            total = sum(self._type_counts.values())
            rate = total / max(uptime, 1) * 60  # events per minute
            return {
                "total_events": total,
                "events_per_minute": round(rate, 1),
                "by_type": dict(self._type_counts),
                "buffer_size": len(self._events),
                "buffer_capacity": self._capacity,
                "uptime_seconds": round(uptime),
            }


# ── Singleton ────────────────────────────────────────────────────────────────
# Created once at import, shared across the process.

_bus: ActivityBus | None = None


def get_activity_bus() -> ActivityBus:
    """Get the global activity bus (creates lazily)."""
    global _bus
    if _bus is None:
        _bus = ActivityBus()
    return _bus
