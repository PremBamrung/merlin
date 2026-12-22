"""
In-process background task queue.

Uses asyncio + ThreadPoolExecutor so heavy blocking work (video processing,
LLM calls, ffmpeg) runs off the event loop without extra infrastructure.

Task status is persisted to the SQLite background_tasks table — survives
server restarts and is queryable via GET /api/tasks/{task_id}.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
from typing import Callable
import uuid

from merlin.core import telemetry
from merlin.core.checkpoints import Checkpoints
from merlin.core.logging import logger
from merlin.db.engine import SessionFactory
from merlin.db.repositories.tasks import BackgroundTaskRepository
from merlin.knowledge_sources.base import IngestRequest, IngestResult


class TaskCancelled(Exception):
    """Raised inside a worker when the task has been cancelled by the user.

    Surfaced at a progress checkpoint (cooperative cancellation) so the worker
    unwinds cleanly and records the task as ``cancelled`` rather than ``failed``.
    """


class TaskQueue:
    def __init__(self, max_workers: int = 3):
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="merlin"
        )
        # task_ids the user has asked to cancel; checked when a worker picks the
        # task up and at progress checkpoints.
        self._cancelled: set[str] = set()
        # task_ids a worker is running right now. The lock makes "cancelled
        # before it started?" and "started?" one decision (see cancel/_claim).
        self._running: set[str] = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def enqueue_ingest(
        self,
        plugin,
        raw_input: str,
        options: dict,
        on_complete: Callable[[str, IngestResult], None],
    ) -> str:
        """
        Schedule an ingestion job.

        1. Creates a background_tasks row (queued)
        2. Submits the work to the thread pool (non-blocking)
        3. Returns task_id immediately

        on_complete(task_id, result) is called from the worker thread
        after successful ingestion — use it to persist the IngestResult.
        """
        task_id = str(uuid.uuid4())

        # Persist queued task
        with SessionFactory() as session:
            BackgroundTaskRepository.create(
                session,
                task_id=task_id,
                task_type=f"ingest_{plugin.source_type}",
                input_data={"raw_input": raw_input, **options},
            )
            session.commit()

        loop = asyncio.get_event_loop()
        loop.run_in_executor(
            self._executor,
            self._run_ingest,
            task_id,
            plugin,
            raw_input,
            options,
            on_complete,
        )
        return task_id

    def submit_ingest(
        self,
        plugin,
        raw_input: str,
        options: dict,
        on_complete: Callable[[str, IngestResult], None],
    ) -> str:
        """
        Synchronous variant of enqueue_ingest for non-async callers.

        Same semantics — persists a queued task row and submits the blocking work
        to the thread pool — but without requiring a running asyncio event loop in
        the calling thread.
        """
        task_id = str(uuid.uuid4())

        with SessionFactory() as session:
            BackgroundTaskRepository.create(
                session,
                task_id=task_id,
                task_type=f"ingest_{plugin.source_type}",
                input_data={"raw_input": raw_input, **options},
            )
            session.commit()

        self._executor.submit(
            self._run_ingest,
            task_id,
            plugin,
            raw_input,
            options,
            on_complete,
        )
        return task_id

    def submit_callable(
        self,
        work: Callable[[str, Callable[[int, str], None]], None],
        task_type: str,
        input_data: dict,
    ) -> str:
        """Run an arbitrary blocking job as a tracked background task.

        Persists a queued `background_tasks` row, then runs `work(task_id,
        report)` off-thread — `report(percent, message)` updates progress. The
        `work` callable owns its own persistence and must mark the task
        completed (e.g. via `BackgroundTaskRepository.set_completed`); failures
        are caught here and recorded as `failed`.
        """
        task_id = str(uuid.uuid4())

        with SessionFactory() as session:
            BackgroundTaskRepository.create(
                session,
                task_id=task_id,
                task_type=task_type,
                input_data=input_data,
            )
            session.commit()

        self._executor.submit(self._run_callable, task_id, work, task_type)
        return task_id

    def cancel(self, task_id: str) -> bool:
        """Cancel a queued/running task.

        A task no worker is running — still waiting for one, or orphaned (its
        row says queued/processing but nothing here holds it) — is recorded as
        `cancelled` right away, and skipped if a worker reaches it later. A
        running one is cooperative: it stops at its next `report()` checkpoint,
        so work already in flight (e.g. an LLM call) finishes first. Returns
        False if the task is unknown or already terminal.
        """
        with SessionFactory() as s:
            task = BackgroundTaskRepository.get(s, task_id)
            if task is None or task.status in ("completed", "failed", "cancelled"):
                return False
        with self._lock:
            self._cancelled.add(task_id)
            running = task_id in self._running
        if not running:
            self._mark_cancelled(task_id)
        return True

    def _claim(self, task_id: str) -> bool:
        """Take a task for this worker; False if it was cancelled while queued."""
        with self._lock:
            if task_id not in self._cancelled:
                self._running.add(task_id)
                return True
            self._cancelled.discard(task_id)
        # Normally already recorded by cancel(); repeated in case that failed.
        self._mark_cancelled(task_id)
        return False

    def _release(self, task_id: str) -> None:
        with self._lock:
            self._running.discard(task_id)
            self._cancelled.discard(task_id)

    def _check_cancelled(self, task_id: str) -> None:
        """Raise TaskCancelled if the user has cancelled this task."""
        if task_id in self._cancelled:
            raise TaskCancelled()

    def _mark_cancelled(self, task_id: str) -> None:
        logger.info(f"Task {task_id} cancelled")
        with SessionFactory() as s:
            BackgroundTaskRepository.set_cancelled(s, task_id)
            s.commit()

    def _mark_failed(self, task_id: str, exc: Exception) -> None:
        try:
            with SessionFactory() as s:
                BackgroundTaskRepository.set_failed(s, task_id, str(exc))
                s.commit()
        except Exception:
            # Nobody reads the worker's future, so log it or it is lost.
            logger.exception(f"Could not record the failure of task {task_id}")

    # ------------------------------------------------------------------
    # Worker (runs in thread pool)
    # ------------------------------------------------------------------

    def _run_callable(
        self,
        task_id: str,
        work: Callable[[str, Callable[[int, str], None]], None],
        task_type: str = "",
    ) -> None:
        if not self._claim(task_id):
            return
        try:
            # The root span opens here, in the worker: tracing context does not
            # cross into pool threads, and the job outlives the request anyway.
            with telemetry.root_span(
                "ingest.task", {"task_id": task_id, "task_type": task_type}
            ) as span:
                self._callable_body(span, task_id, work)
        finally:
            self._release(task_id)

    def _callable_body(
        self,
        span,
        task_id: str,
        work: Callable[[str, Callable[[int, str], None]], None],
    ) -> None:
        logger.info(f"Task {task_id} started — callable job")

        def report(percent: int, message: str):
            self._check_cancelled(task_id)
            try:
                with SessionFactory() as s:
                    BackgroundTaskRepository.update_progress(
                        s, task_id, percent, message
                    )
                    s.commit()
            except Exception as e:
                logger.warning(f"Progress update failed for {task_id}: {e}")

        try:
            with SessionFactory() as s:
                BackgroundTaskRepository.set_processing(s, task_id)
                s.commit()
            self._check_cancelled(task_id)
            work(task_id, report)
            logger.info(f"Task {task_id} completed successfully")
            telemetry.set_outcome(span, "completed")
        except TaskCancelled:
            self._mark_cancelled(task_id)
            telemetry.set_outcome(span, "cancelled")
        except Exception as exc:
            logger.exception(f"Task {task_id} failed: {exc}")
            telemetry.set_outcome(span, "failed", exc)
            self._mark_failed(task_id, exc)

    def _run_ingest(
        self,
        task_id: str,
        plugin,
        raw_input: str,
        options: dict,
        on_complete: Callable,
    ) -> None:
        if not self._claim(task_id):
            return
        try:
            # Root span opened in the worker thread (see _run_callable).
            with telemetry.root_span(
                "ingest.task",
                {
                    "task_id": task_id,
                    "task_type": f"ingest_{plugin.source_type}",
                    "source_type": plugin.source_type,
                    "raw_input": raw_input,
                },
            ) as span:
                self._ingest_body(
                    span, task_id, plugin, raw_input, options, on_complete
                )
        finally:
            self._release(task_id)

    def _ingest_body(
        self,
        span,
        task_id: str,
        plugin,
        raw_input: str,
        options: dict,
        on_complete: Callable,
    ) -> None:
        logger.info(f"Task {task_id} started — {plugin.source_type}: {raw_input[:80]}")

        def progress_callback(percent: int, message: str):
            self._check_cancelled(task_id)
            try:
                with SessionFactory() as s:
                    BackgroundTaskRepository.update_progress(
                        s, task_id, percent, message
                    )
                    s.commit()
            except Exception as e:
                logger.warning(f"Progress update failed for {task_id}: {e}")

        def title_callback(title: str):
            try:
                with SessionFactory() as s:
                    BackgroundTaskRepository.set_title(s, task_id, title)
                    s.commit()
            except Exception as e:
                logger.warning(f"Title update failed for {task_id}: {e}")

        try:
            # Inside the try: a locked database here must fail the task, not
            # leave its row queued forever.
            with SessionFactory() as s:
                BackgroundTaskRepository.set_processing(s, task_id)
                s.commit()
            self._check_cancelled(task_id)
            request = IngestRequest(
                raw_input=raw_input,
                options=options,
                task_id=task_id,
                progress_callback=progress_callback,
                title_callback=title_callback,
                checkpoints=Checkpoints(plugin.source_type),
            )
            result: IngestResult = plugin.ingest(request)

            # Call the on_complete hook (persists result to DB)
            on_complete(task_id, result)
            logger.info(f"Task {task_id} completed successfully")
            telemetry.set_outcome(span, "completed")

        except TaskCancelled:
            self._mark_cancelled(task_id)
            telemetry.set_outcome(span, "cancelled")
        except Exception as exc:
            logger.exception(f"Task {task_id} failed: {exc}")
            telemetry.set_outcome(span, "failed", exc)
            self._mark_failed(task_id, exc)


# Module-level singleton — imported by the API routers
task_queue = TaskQueue(max_workers=3)
