"""Server-Sent Events — the part of the contract OpenAPI can't express.

The **chat** stream is no longer here: `POST /api/chat` now speaks the Vercel AI
SDK data-stream protocol, emitted by `VercelAIAdapter` in `routers/chat.py`.
This module owns the remaining hand-rolled streams:

  * all ingest tasks — `GET /api/tasks/stream?ids=…` — **what the SPA uses**:
                       one connection for every ingest in flight
  * one task         — `GET /api/tasks/{id}/stream`
                       (progress* → complete|failed|cancelled)

Why one stream for all tasks: over plain http (HTTP/1.1) a browser opens at
most 6 connections per host. One stream per task meant six ingests in flight
held every slot, and anything else — a new submit, a page of items — queued in
the browser until a task finished.

Each frame is one JSON object on a `data:` line, frames separated by a blank
line. The task generator polls `merlin.services.ingest.get_task` server-side —
the simplest cadence with zero changes to the core task queue (§7).
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import time

from merlin.services import ingest as ingest_service

from .errors import error_body

# Server-side poll cadence + safety cap for the task-progress stream. Module
# constants so tests can shrink them (poll interval → 0) without real waits.
TASK_STREAM_POLL_INTERVAL = 0.7  # seconds between get_task() polls
TASK_STREAM_MAX_SECONDS = 600  # close the stream after this long regardless

# Sent on every poll that has nothing new. An SSE comment — clients ignore it.
# It exists for the server: this generator runs in Starlette's thread pool, and
# a `next()` that only sleeps and re-polls never returns, so a task that sits
# unchanged (queued behind the workers, or a long LLM call) held a pool thread
# for the full TASK_STREAM_MAX_SECONDS — even after the browser had gone (a
# reload re-opens a stream per in-flight ingest). Forty of those and every sync
# endpoint hangs. Yielding hands the thread back each poll and lets Starlette
# notice the disconnect and stop iterating.
HEARTBEAT = ": keep-alive\n\n"


def format_sse(obj: dict) -> str:
    """Serialise one event object to an SSE `data:` frame."""
    return f"data: {json.dumps(obj)}\n\n"


def task_progress_events(task_id: str) -> Iterator[str]:
    """Yield SSE frames for `GET /api/tasks/{id}/stream` by polling get_task.

    Emits a `progress` frame whenever status/progress/message changes, then a
    terminal `complete` or `failed` frame carrying the full Task object (so the
    client can navigate without a second fetch). Closes on the terminal frame,
    on an unknown id, or after TASK_STREAM_MAX_SECONDS.
    """
    if ingest_service.get_task(task_id) is None:
        yield format_sse(
            {"type": "error", **error_body("not_found", "Task not found.")}
        )
        return

    last_sig = None
    deadline = time.monotonic() + TASK_STREAM_MAX_SECONDS
    while True:
        task = ingest_service.get_task(task_id)
        if task is None:
            yield format_sse(
                {"type": "error", **error_body("not_found", "Task not found.")}
            )
            return

        status = task.get("status")
        if status == "completed":
            yield format_sse({"type": "complete", "task": task})
            return
        if status == "failed":
            yield format_sse({"type": "failed", "task": task})
            return
        if status == "cancelled":
            yield format_sse({"type": "cancelled", "task": task})
            return

        sig = (status, task.get("progress"), task.get("message"))
        if sig != last_sig:
            yield format_sse({"type": "progress", "task": task})
            last_sig = sig
        else:
            yield HEARTBEAT

        if time.monotonic() > deadline:
            return
        time.sleep(TASK_STREAM_POLL_INTERVAL)


_TERMINAL_FRAME = {
    "completed": "complete",
    "failed": "failed",
    "cancelled": "cancelled",
}


def tasks_progress_events(watch: list[str] | tuple[str, ...] = ()) -> Iterator[str]:
    """Yield SSE frames for every ingest-family task (`GET /api/tasks/stream`).

    The same frames as `task_progress_events`, each carrying its Task, so one
    connection serves any number of tasks; clients route frames by `task.id`.
    `watch` is the ids the client is tracking.

    * A `progress` frame whenever a task's status/progress/message/title moves.
    * One terminal frame (`complete`/`failed`/`cancelled`) when a task settles.
      Tasks already settled when the stream opens are history and stay silent
      — unless watched, in which case the client missed the end and gets it now.
    * A watched id the server doesn't know gets an `error` frame (with
      `task_id`) on the first poll, so the client can stop waiting on it.
    * A heartbeat on any poll with nothing to send (see HEARTBEAT).

    Unlike the per-task stream it doesn't close when the work does: it runs
    until the client leaves or TASK_STREAM_MAX_SECONDS, then the client
    reconnects if it still has tasks in flight.
    """
    watched = set(watch)
    settled: set[str] = set()
    last_sig: dict[str, tuple] = {}
    first = True
    deadline = time.monotonic() + TASK_STREAM_MAX_SECONDS
    while True:
        sent = False
        tasks = ingest_service.ingest_task_snapshot(sorted(watched) if first else ())
        if first:
            known = {t["id"] for t in tasks}
            for task_id in sorted(watched - known):
                yield format_sse(
                    {
                        "type": "error",
                        "task_id": task_id,
                        **error_body("not_found", "Task not found."),
                    }
                )
                sent = True
        for task in tasks:
            task_id = task["id"]
            if task_id in settled:
                continue
            status = task.get("status")
            if status in _TERMINAL_FRAME:
                settled.add(task_id)
                if first and task_id not in watched:
                    continue
                yield format_sse({"type": _TERMINAL_FRAME[status], "task": task})
                sent = True
                continue
            sig = (status, task.get("progress"), task.get("message"), task.get("title"))
            if last_sig.get(task_id) != sig:
                yield format_sse({"type": "progress", "task": task})
                last_sig[task_id] = sig
                sent = True
        first = False
        if not sent:
            yield HEARTBEAT

        if time.monotonic() > deadline:
            return
        time.sleep(TASK_STREAM_POLL_INTERVAL)
