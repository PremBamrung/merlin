"""Task-progress SSE endpoint — progress* → terminal, by polling get_task."""

from __future__ import annotations

import json


def _frames(text: str) -> list[dict]:
    out = []
    for block in text.strip().split("\n\n"):
        block = block.strip()
        if block.startswith("data:"):
            out.append(json.loads(block[len("data:") :].strip()))
    return out


def _task(**kw):
    base = {
        "id": "t1",
        "task_type": "ingest_youtube",
        "status": "processing",
        "progress": 10,
        "message": "Starting…",
        "error": None,
        "knowledge_item_id": None,
        "created_at": None,
        "result_data": None,
    }
    base.update(kw)
    return base


def test_stream_progress_then_complete(client, monkeypatch):
    # No real sleeping between polls.
    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0)

    states = iter(
        [
            _task(status="processing", progress=10),  # pre-check
            _task(status="processing", progress=10),  # poll 1 → progress
            _task(status="processing", progress=60, message="Half"),  # poll 2
            _task(
                status="completed",
                progress=100,
                knowledge_item_id="item-9",
            ),  # poll 3 → complete
        ]
    )
    completed = _task(status="completed", progress=100, knowledge_item_id="item-9")
    monkeypatch.setattr(
        "merlin.services.ingest.get_task",
        lambda task_id: next(states, completed),
    )

    frames = _frames(client.get("/api/tasks/t1/stream").text)
    types = [f["type"] for f in frames]
    assert types[-1] == "complete"
    assert "progress" in types
    assert frames[-1]["task"]["knowledge_item_id"] == "item-9"
    # Progress only emitted when the signature changes (10 then 60 → 2 ticks).
    progress_frames = [f for f in frames if f["type"] == "progress"]
    assert [f["task"]["progress"] for f in progress_frames] == [10, 60]


def test_stream_failed(client, monkeypatch):
    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0)
    states = iter(
        [
            _task(status="processing"),  # pre-check
            _task(status="failed", error="yt-dlp: video unavailable"),  # poll 1
        ]
    )
    fail = _task(status="failed", error="yt-dlp: video unavailable")
    monkeypatch.setattr(
        "merlin.services.ingest.get_task",
        lambda task_id: next(states, fail),
    )

    frames = _frames(client.get("/api/tasks/t1/stream").text)
    assert frames[-1]["type"] == "failed"
    assert frames[-1]["task"]["error"] == "yt-dlp: video unavailable"


def test_stream_cancelled(client, monkeypatch):
    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0)
    states = iter(
        [
            _task(status="processing"),  # pre-check
            _task(status="cancelled"),  # poll 1 → terminal
        ]
    )
    cancelled = _task(status="cancelled")
    monkeypatch.setattr(
        "merlin.services.ingest.get_task",
        lambda task_id: next(states, cancelled),
    )

    frames = _frames(client.get("/api/tasks/t1/stream").text)
    assert frames[-1]["type"] == "cancelled"


def test_stream_unknown_task_emits_error(client, monkeypatch):
    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0)
    monkeypatch.setattr("merlin.services.ingest.get_task", lambda task_id: None)

    frames = _frames(client.get("/api/tasks/nope/stream").text)
    assert frames == [
        {
            "type": "error",
            "error": {
                "code": "not_found",
                "message": "Task not found.",
                "detail": None,
            },
        }
    ]


def test_idle_polls_send_heartbeats(client, monkeypatch):
    # A task that never changes must still yield on every poll — otherwise the
    # generator holds a thread-pool thread until the stream's time cap, even
    # after the client has gone.
    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0.01)
    monkeypatch.setattr("api.sse.TASK_STREAM_MAX_SECONDS", 0.1)
    monkeypatch.setattr(
        "merlin.services.ingest.get_task",
        lambda task_id: _task(status="queued", progress=0),
    )

    text = client.get("/api/tasks/t1/stream").text
    assert text.count(": keep-alive\n\n") >= 2
    # Comments aren't frames: still exactly one progress frame for the one state.
    assert [f["type"] for f in _frames(text)] == ["progress"]


# --------------------------------------------------------------------------- #
# Shared stream — GET /api/tasks/stream: every ingest on one connection.
# --------------------------------------------------------------------------- #


def _snapshots(monkeypatch, *polls, watched_log=None):
    """Feed `ingest_task_snapshot` one list per poll, repeating the last."""
    polls = list(polls)

    def fake(ids=(), recent=50):
        if watched_log is not None:
            watched_log.append(list(ids))
        return polls.pop(0) if len(polls) > 1 else polls[0]

    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0)
    monkeypatch.setattr("api.sse.TASK_STREAM_MAX_SECONDS", 0.05)
    monkeypatch.setattr("merlin.services.ingest.ingest_task_snapshot", fake)


def test_shared_stream_routes_every_task_on_one_connection(client, monkeypatch):
    _snapshots(
        monkeypatch,
        [_task(id="t1", progress=10), _task(id="t2", status="queued", progress=0)],
        [_task(id="t1", progress=50), _task(id="t2", status="queued", progress=0)],
        [
            _task(id="t1", status="completed", progress=100, knowledge_item_id="i1"),
            _task(id="t2", progress=5),
        ],
    )

    frames = _frames(client.get("/api/tasks/stream").text)
    assert [(f["type"], f["task"]["id"], f["task"]["progress"]) for f in frames] == [
        ("progress", "t1", 10),
        ("progress", "t2", 0),
        ("progress", "t1", 50),
        # Settles once, although t1 stays in every later snapshot.
        ("complete", "t1", 100),
        ("progress", "t2", 5),
    ]


def test_shared_stream_skips_history_but_settles_watched(client, monkeypatch):
    # Both were already over when the stream opened. Only the one the client
    # is tracking matters — it missed the end while disconnected.
    log = []
    _snapshots(
        monkeypatch,
        [
            _task(id="old", status="completed"),
            _task(id="mine", status="failed", error="boom"),
        ],
        watched_log=log,
    )

    frames = _frames(client.get("/api/tasks/stream?ids=mine").text)
    assert [(f["type"], f["task"]["id"]) for f in frames] == [("failed", "mine")]
    assert log[0] == ["mine"]  # watched ids are looked up on the first poll


def test_shared_stream_settles_task_that_ran_between_polls(client, monkeypatch):
    # Created and finished inside one poll interval: never seen running, still
    # must settle (the client is waiting on it).
    _snapshots(monkeypatch, [], [_task(id="fast", status="completed")])

    frames = _frames(client.get("/api/tasks/stream").text)
    assert [(f["type"], f["task"]["id"]) for f in frames] == [("complete", "fast")]


def test_shared_stream_unknown_watched_id_errors(client, monkeypatch):
    _snapshots(monkeypatch, [])

    frames = _frames(client.get("/api/tasks/stream?ids=gone").text)
    assert frames == [
        {
            "type": "error",
            "task_id": "gone",
            "error": {
                "code": "not_found",
                "message": "Task not found.",
                "detail": None,
            },
        }
    ]


def test_shared_stream_idle_sends_heartbeats(client, monkeypatch):
    _snapshots(monkeypatch, [])
    monkeypatch.setattr("api.sse.TASK_STREAM_POLL_INTERVAL", 0.01)
    monkeypatch.setattr("api.sse.TASK_STREAM_MAX_SECONDS", 0.1)

    text = client.get("/api/tasks/stream").text
    assert text.count(": keep-alive\n\n") >= 2
    assert _frames(text) == []


def test_ingest_task_snapshot_reads_the_db(make_task):
    from merlin.services import ingest

    running = make_task(status="processing")
    done = make_task(status="completed")
    resum = make_task(task_type="resummarize_youtube", status="queued")
    make_task(task_type="topic_rescan", status="processing")  # not an ingest

    ids = {t["id"] for t in ingest.ingest_task_snapshot()}
    assert ids == {running, done, resum}
    # A tracked id outside the recent window is still included.
    assert {t["id"] for t in ingest.ingest_task_snapshot([done], recent=0)} == {
        running,
        resum,
        done,
    }
