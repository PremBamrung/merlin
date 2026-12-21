"""Cooperative cancellation in the in-process task queue.

The worker runs in a thread pool, so cancellation can't kill it outright — it
flags the task and the worker unwinds at its next `report()` checkpoint, landing
in the `cancelled` (not `failed`) state.
"""

from __future__ import annotations

import threading
import time

from merlin.core.task_queue import TaskQueue
from merlin.db.engine import SessionFactory
from merlin.db.repositories.tasks import BackgroundTaskRepository


def _status(task_id: str) -> str | None:
    with SessionFactory() as s:
        task = BackgroundTaskRepository.get(s, task_id)
        return task.status if task else None


def _wait_for_status(task_id: str, want: str, timeout: float = 3.0) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = _status(task_id)
        if status == want:
            return status
        time.sleep(0.02)
    return _status(task_id)


def test_cancel_stops_at_next_checkpoint(_migrate_temp_db):
    q = TaskQueue(max_workers=1)
    started = threading.Event()
    release = threading.Event()

    def work(task_id, report):
        report(10, "step 1")
        started.set()
        release.wait(3)  # hold here until the test cancels
        report(50, "step 2")  # the checkpoint that should raise once cancelled
        report(90, "step 3")  # never reached

    task_id = q.submit_callable(work, task_type="test_job", input_data={})
    assert started.wait(3), "worker never started"

    assert q.cancel(task_id) is True
    release.set()

    assert _wait_for_status(task_id, "cancelled") == "cancelled"


def test_cancel_unknown_task_returns_false(_migrate_temp_db):
    q = TaskQueue(max_workers=1)
    assert q.cancel("does-not-exist") is False


def test_cancel_completed_task_returns_false(_migrate_temp_db):
    q = TaskQueue(max_workers=1)

    def work(task_id, report):
        report(100, "done")
        # submit_callable's contract: the job marks itself completed.
        with SessionFactory() as s:
            BackgroundTaskRepository.set_completed(s, task_id, {})
            s.commit()

    task_id = q.submit_callable(work, task_type="test_job", input_data={})
    assert _wait_for_status(task_id, "completed") == "completed"
    # Nothing to cancel once it's terminal.
    assert q.cancel(task_id) is False


def test_cancel_queued_task_is_immediate_and_never_runs(_migrate_temp_db):
    q = TaskQueue(max_workers=1)
    started = threading.Event()
    release = threading.Event()
    ran = threading.Event()

    def blocker(task_id, report):
        started.set()
        release.wait(5)

    q.submit_callable(blocker, task_type="test_job", input_data={})
    assert started.wait(3)
    waiting = q.submit_callable(
        lambda task_id, report: ran.set(), task_type="test_job", input_data={}
    )

    try:
        assert q.cancel(waiting) is True
        # The only worker is still busy: no checkpoint was needed.
        assert _status(waiting) == "cancelled"
    finally:
        release.set()
    q._executor.shutdown(wait=True)
    assert not ran.is_set()
    assert _status(waiting) == "cancelled"
    assert not q._running and not q._cancelled


def test_cancel_task_no_worker_holds(_migrate_temp_db, make_task):
    q = TaskQueue(max_workers=1)
    for status in ("queued", "processing"):
        task_id = make_task(status=status)
        assert q.cancel(task_id) is True
        assert _status(task_id) == "cancelled"


def test_error_marking_task_processing_fails_it(_migrate_temp_db, monkeypatch):
    # e.g. "database is locked" — used to leave the row queued forever.
    def locked(session, task_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(BackgroundTaskRepository, "set_processing", locked)
    q = TaskQueue(max_workers=1)

    class Plugin:
        source_type = "youtube"

    ids = [
        q.submit_callable(lambda *_: None, task_type="test_job", input_data={}),
        q.submit_ingest(Plugin(), "url", {}, lambda *_: None),
    ]
    q._executor.shutdown(wait=True)
    assert [_status(i) for i in ids] == ["failed", "failed"]
