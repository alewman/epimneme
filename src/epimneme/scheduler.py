"""Background scheduler for periodic reflection cycles.

Runs as an asyncio task inside the FastAPI lifespan — no external cron needed.
Keeps run history in memory, and with ``persist=True`` (the server) also in the
``reflection_runs`` table, so "last run" and the history survive a restart and
read the same from every worker (admin UI track C, 2026-12-20).
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone, timedelta
from typing import Optional, TYPE_CHECKING

from epimneme.reflection import ReflectionConfig, ReflectionEngine, ReflectionResult

if TYPE_CHECKING:
    from epimneme.manager import MemoryManager

logger = logging.getLogger("engram.scheduler")

# Maximum run history entries kept in memory
_MAX_HISTORY = 50

# Postgres advisory-lock key held while a cycle runs. Every uvicorn worker runs
# its own scheduler loop; the lock makes sure only one cycle runs at a time
# across all of them (2026-12-20: two cycles at once could merge the same
# cluster twice). The shared history reads it to say whether a run is live.
from epimneme.stores.ops import _REFLECTION_LOCK_KEY as _LOCK_KEY  # noqa: E402


class ReflectionScheduler:
    """Manages the periodic reflection background task."""

    def __init__(self, manager: "MemoryManager", persist: bool = False):
        self.manager = manager
        self._persist = persist
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._enabled: bool = manager.config.reflection_enabled
        self._interval_hours: float = manager.config.reflection_interval_hours
        self._history: list[dict] = []
        self._last_result: Optional[ReflectionResult] = None
        self._next_run: Optional[datetime] = None

    def _build_reflection_config(self) -> ReflectionConfig:
        """Build ReflectionConfig from the EngramConfig."""
        cfg = self.manager.config
        return ReflectionConfig(
            gc_retrievability_threshold=cfg.reflection_gc_threshold,
            gc_min_age_days=cfg.reflection_gc_min_age_days,
            consolidation_similarity=cfg.reflection_consolidation_similarity,
            min_cluster_size=cfg.reflection_min_cluster_size,
            max_consolidations_per_run=cfg.reflection_max_consolidations,
            conflict_similarity=cfg.reflection_conflict_similarity,
            conflict_age_gap_days=cfg.reflection_conflict_age_gap_days,
        )

    def start(self) -> None:
        """Start the background scheduler task."""
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())
        logger.info(
            f"Reflection scheduler started — "
            f"interval={self._interval_hours}h, "
            f"enabled={self._enabled}"
        )

    async def stop(self) -> None:
        """Stop the background scheduler."""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Reflection scheduler stopped")

    async def run_now(self, trigger: str = "manual") -> ReflectionResult:
        """Trigger an immediate reflection cycle (manual or API-driven)."""
        if self._running:
            return ReflectionResult(
                error="A reflection cycle is already running",
                started_at=datetime.now(timezone.utc),
                finished_at=datetime.now(timezone.utc),
            )

        return await self._execute_cycle(trigger)

    # ── Shared history (reflection_runs) ── never fails a cycle ──────────────

    async def _record_start(self, trigger: str) -> Optional[int]:
        if not self._persist:
            return None
        try:
            return await self.manager.store.start_reflection_run(trigger, os.getpid())
        except Exception as e:
            logger.warning(f"Could not record the reflection run start: {e}")
            return None

    async def _record_finish(self, run_id: Optional[int], result: ReflectionResult) -> None:
        if run_id is None:
            return
        try:
            await self.manager.store.finish_reflection_run(run_id, result.to_dict())
        except Exception as e:
            logger.warning(f"Could not record the reflection run result: {e}")

    async def _execute_cycle(self, trigger: str = "scheduled") -> ReflectionResult:
        """Run one cycle, unless another worker is running one already.

        The lock is a session-level advisory lock on a connection of its own
        (not from the pool, which the cycle itself needs), held in autocommit
        for the length of the cycle. If the connection closes, Postgres frees
        the lock.
        """
        if not self._persist:
            return await self._execute_cycle_locked(trigger)
        import psycopg

        async with await psycopg.AsyncConnection.connect(
                self.manager.store.dsn, autocommit=True) as conn:
            row = await (await conn.execute(
                "SELECT pg_try_advisory_lock(%s)", (_LOCK_KEY,))).fetchone()
            if row[0] and trigger == "scheduled" and await self._ran_recently():
                await conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
                logger.info("Scheduled reflection skipped: another worker ran one recently")
                now = datetime.now(timezone.utc)
                return ReflectionResult(error="skipped: a cycle ran recently in another worker",
                                        started_at=now, finished_at=now)
            if not row[0]:
                logger.info(f"Reflection ({trigger}) skipped: another worker is running a cycle")
                now = datetime.now(timezone.utc)
                return ReflectionResult(
                    error="A reflection cycle is already running in another worker",
                    started_at=now, finished_at=now)
            try:
                return await self._execute_cycle_locked(trigger)
            finally:
                await conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))

    async def _ran_recently(self) -> bool:
        """True if any worker finished a cycle within 90% of the interval.

        Each worker sleeps a full interval after its own attempt, so without
        this the worker that ran wakes later than those that skipped, finds
        the lock free and runs again, and the offsets grow until every worker
        runs its own cycle per interval (Fable review 2026-12-20)."""
        try:
            runs = await self.manager.store.list_reflection_runs(limit=5)
        except Exception:
            return False
        for r in runs:
            if r.get("running") or not r.get("finished_at"):
                continue
            try:
                done = datetime.fromisoformat(r["finished_at"])
            except (TypeError, ValueError):
                continue
            if done.tzinfo is None:
                done = done.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) - done < timedelta(hours=self._interval_hours * 0.9)
        return False

    async def _execute_cycle_locked(self, trigger: str = "scheduled") -> ReflectionResult:
        """Run one reflection cycle and record the result."""
        # Events from a cycle are the system's, not the admin's who pressed
        # "Run now" (the task copies the request's context): no agent.
        from epimneme.activity import set_current_agent
        set_current_agent(None)
        self._running = True
        run_id = await self._record_start(trigger)
        try:
            config = self._build_reflection_config()
            engine = ReflectionEngine(self.manager, config)
            result = await engine.run()

            self._last_result = result
            self._history.append(result.to_dict())
            if len(self._history) > _MAX_HISTORY:
                self._history = self._history[-_MAX_HISTORY:]

            logger.info(
                f"Reflection cycle complete — "
                f"gc={result.gc_obsoleted}, "
                f"consolidated={result.consolidated}, "
                f"conflicts={result.conflicts_resolved}, "
                f"duration={result.duration_seconds:.1f}s"
            )
            await self._record_finish(run_id, result)
            return result
        except Exception as e:
            logger.exception("Reflection cycle failed")
            result = ReflectionResult(
                error=str(e),
                started_at=datetime.now(timezone.utc),
                finished_at=datetime.now(timezone.utc),
            )
            self._last_result = result
            self._history.append(result.to_dict())
            await self._record_finish(run_id, result)
            return result
        except asyncio.CancelledError:
            # Stopped mid-cycle (a deploy or shutdown): close the row so the
            # history does not show a run that will never finish.
            now = datetime.now(timezone.utc)
            await asyncio.shield(self._record_finish(run_id, ReflectionResult(
                error="cancelled (the worker was stopping)", started_at=now, finished_at=now)))
            raise
        finally:
            self._running = False

    async def _loop(self) -> None:
        """Background loop that runs reflection on the configured interval."""
        # Wait a bit on startup to let the system settle
        await asyncio.sleep(60)

        while True:
            try:
                interval_seconds = self._interval_hours * 3600
                self._next_run = datetime.now(timezone.utc) + timedelta(
                    seconds=interval_seconds
                )
                logger.debug(f"Next reflection at {self._next_run.isoformat()}")

                await asyncio.sleep(interval_seconds)

                if self._enabled:
                    await self._execute_cycle("scheduled")
                else:
                    logger.debug("Reflection scheduler disabled — skipping cycle")

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Reflection scheduler error — will retry next cycle")
                await asyncio.sleep(300)  # Back off 5 min on error

    def get_status(self) -> dict:
        """Return current scheduler status for the API/dashboard."""
        cfg = self._build_reflection_config()
        return {
            "running": self._running,
            "scheduler": {
                "enabled": self._enabled,
                "interval_hours": self._interval_hours,
                "next_run": self._next_run.isoformat() if self._next_run else None,
            },
            "config": {
                "gc_threshold": cfg.gc_retrievability_threshold,
                "gc_min_age_days": cfg.gc_min_age_days,
                "gc_exempt_kinds": cfg.gc_exempt_kinds,
                "consolidation_threshold": cfg.consolidation_similarity,
                "min_cluster_size": cfg.min_cluster_size,
                "max_consolidations": cfg.max_consolidations_per_run,
                "conflict_similarity": cfg.conflict_similarity,
                "conflict_age_gap_days": cfg.conflict_age_gap_days,
            },
            "last_run": self._last_result.to_dict() if self._last_result else {},
            "history": list(reversed(self._history[-20:])),
        }

    async def get_status_shared(self) -> dict:
        """get_status(), with "last run" and history read from reflection_runs.

        Falls back to this worker's memory when the table cannot be read.
        ``running`` is true if any worker has a run in progress.
        """
        status = self.get_status()
        status["history_source"] = "memory"
        if not self._persist:
            return status
        try:
            runs = await self.manager.store.list_reflection_runs(limit=21)
        except Exception as e:
            logger.warning(f"Could not read reflection history: {e}")
            return status
        finished = [r for r in runs if not r["running"]]
        status["history_source"] = "database"
        status["running"] = status["running"] or any(r["running"] for r in runs)
        status["last_run"] = finished[0] if finished else {}
        status["history"] = finished[:20]
        status["worker_pid"] = os.getpid()
        return status
