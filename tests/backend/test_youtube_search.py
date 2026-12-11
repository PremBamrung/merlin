"""YouTube topic search — real router → services.youtube_search → the plugin's
`search_videos` → temp SQLite, with only yt-dlp faked (the `YoutubeDL` class
the plugin imports)."""

from __future__ import annotations

import uuid

import pytest

from merlin.knowledge_sources.plugins.youtube import search as yt_plugin_search


def _entry(video_id, **over):
    entry = {
        "_type": "url",
        "ie_key": "Youtube",
        "id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": f"Video {video_id}",
        "channel": "Some Channel",
        "duration": 600,
        "view_count": 1234,
        "live_status": None,
    }
    entry.update(over)
    return entry


class _FakeYDL:
    """Stands in for yt_dlp.YoutubeDL; records the search string it got."""

    entries: list = []
    error: Exception | None = None
    calls: list[str] = []

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        type(self).calls.append(url)
        if type(self).error:
            raise type(self).error
        return {"_type": "playlist", "entries": list(type(self).entries)}


@pytest.fixture
def fake_ydl(monkeypatch):
    _FakeYDL.entries = []
    _FakeYDL.error = None
    _FakeYDL.calls = []
    monkeypatch.setattr(yt_plugin_search.yt_dlp, "YoutubeDL", _FakeYDL)
    return _FakeYDL


def test_empty_query_skips_youtube(client, fake_ydl):
    body = client.get("/api/youtube/search", params={"q": "  "}).json()
    assert body == {"query": "", "results": []}
    assert fake_ydl.calls == []


def test_results_keep_youtube_order_and_shape(client, fake_ydl):
    fake_ydl.entries = [
        _entry("aaaaaaaaaaa"),
        _entry("bbbbbbbbbbb", channel=None, uploader="Uploader"),
    ]
    body = client.get("/api/youtube/search", params={"q": "espresso"}).json()

    assert body["query"] == "espresso"
    first, second = body["results"]
    assert first == {
        "video_id": "aaaaaaaaaaa",
        "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
        "title": "Video aaaaaaaaaaa",
        "channel": "Some Channel",
        "duration": 600,
        "view_count": 1234,
        "thumbnail_url": "https://i.ytimg.com/vi/aaaaaaaaaaa/mqdefault.jpg",
        "item_id": None,
        "task_id": None,
    }
    assert second["channel"] == "Uploader"
    # Over-fetches so filtering still fills a page of 10.
    assert fake_ydl.calls == ["ytsearch15:espresso"]


def test_live_shorts_and_non_videos_are_dropped(client, fake_ydl):
    fake_ydl.entries = [
        _entry("live0000000", live_status="is_live"),
        _entry("upcoming000", live_status="is_upcoming", duration=None),
        _entry("short000000", duration=45),
        _entry("shorturl000", url="https://www.youtube.com/shorts/shorturl000"),
        _entry("UCchannelid0000000000000"),  # a channel row, not a video
        _entry("nodurationx", duration=None),  # unknown length: kept
        _entry("keepme00000"),
    ]
    body = client.get("/api/youtube/search", params={"q": "x"}).json()
    assert [r["video_id"] for r in body["results"]] == ["nodurationx", "keepme00000"]
    assert body["results"][0]["duration"] is None


def test_limit_cuts_after_filtering(client, fake_ydl):
    fake_ydl.entries = [_entry("short000000", duration=10)] + [
        _entry(f"vid{i:08d}") for i in range(6)
    ]
    body = client.get("/api/youtube/search", params={"q": "x", "limit": 3}).json()
    assert [r["video_id"] for r in body["results"]] == [
        "vid00000000",
        "vid00000001",
        "vid00000002",
    ]
    assert fake_ydl.calls == ["ytsearch8:x"]
    assert (
        client.get("/api/youtube/search", params={"q": "x", "limit": 50}).status_code
        == 422
    )


def test_results_are_marked_against_the_library(client, fake_ydl, make_item):
    from merlin.db.engine import SessionFactory
    from merlin.db.repositories.tasks import BackgroundTaskRepository

    have = make_item(source_id="inlibrary00")
    # A row without a transcript (a failed ingest) doesn't count as "have".
    make_item(source_id="failedrow00", raw_content=None)
    task_id = str(uuid.uuid4())
    with SessionFactory() as s:
        BackgroundTaskRepository.create(
            s,
            task_id=task_id,
            task_type="ingest_youtube",
            input_data={"raw_input": "https://youtu.be/ingesting00?t=3"},
        )
        s.commit()
    fake_ydl.entries = [
        _entry("inlibrary00"),
        _entry("failedrow00"),
        _entry("ingesting00"),
        _entry("brandnew000"),
    ]

    results = client.get("/api/youtube/search", params={"q": "x"}).json()["results"]
    flags = {r["video_id"]: (r["item_id"], r["task_id"]) for r in results}
    assert flags == {
        "inlibrary00": (have, None),
        "failedrow00": (None, None),
        "ingesting00": (None, task_id),
        "brandnew000": (None, None),
    }


def test_youtube_failure_is_a_502(client, fake_ydl):
    fake_ydl.error = RuntimeError("HTTP Error 429")
    resp = client.get("/api/youtube/search", params={"q": "x"})
    assert resp.status_code == 502
    err = resp.json()["error"]
    assert err["code"] == "upstream_error"
    assert "429" in err["message"]


# --------------------------------------------------------------------------- #
# Chat agent tool: search_youtube
# --------------------------------------------------------------------------- #


class _Ctx:
    """Minimal RunContext stand-in: the tool only touches ctx.deps."""

    def __init__(self):
        from merlin.rag.agent import ChatDeps

        self.deps = ChatDeps()


def test_search_youtube_tool_returns_compact_results(fake_ydl, make_item):
    from merlin.rag.agent import search_youtube

    have = make_item(source_id="inlibrary00")
    fake_ydl.entries = [_entry("inlibrary00"), _entry("brandnew000")]

    ctx = _Ctx()
    out = search_youtube(ctx, "espresso")  # type: ignore[arg-type]

    assert out == {
        "query": "espresso",
        "results": [
            {
                "video_id": "inlibrary00",
                "title": "Video inlibrary00",
                "channel": "Some Channel",
                "duration": 600,
                "view_count": 1234,
                "item_id": have,
                "task_id": None,
            },
            {
                "video_id": "brandnew000",
                "title": "Video brandnew000",
                "channel": "Some Channel",
                "duration": 600,
                "view_count": 1234,
                "item_id": None,
                "task_id": None,
            },
        ],
    }
    # Nothing is cited: YouTube results aren't library sources.
    assert ctx.deps.cited == {}
    assert fake_ydl.calls == ["ytsearch15:espresso"]


def test_search_youtube_tool_never_raises(fake_ydl):
    from merlin.rag.agent import search_youtube

    assert "No YouTube videos found" in search_youtube(_Ctx(), "nothing")  # type: ignore[arg-type]
    fake_ydl.error = RuntimeError("HTTP Error 429")
    out = search_youtube(_Ctx(), "x")  # type: ignore[arg-type]
    assert out.startswith("search_youtube failed")
    assert "429" in out


def test_chat_streams_youtube_results_as_tool_output(client, monkeypatch, fake_ydl):
    """The library agent's search_youtube result reaches the browser as a
    structured tool output (the picker's data), and the prompt tells the model
    it can't ingest."""
    import json

    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    from tests.backend.test_chat import (
        _chat_body,
        _has_tool_return,
        _patch_model,
        _sse_objects,
    )

    fake_ydl.entries = [_entry("brandnew000")]
    captured: dict = {}

    async def stream_fn(messages, info):
        captured["tools"] = [t.name for t in info.function_tools]
        captured["instructions"] = info.instructions or ""
        if _has_tool_return(messages):
            yield "Pick the ones you want below."
        else:
            yield {
                0: DeltaToolCall(
                    name="search_youtube",
                    json_args=json.dumps({"query": "espresso"}),
                    tool_call_id="call-yt",
                )
            }

    _patch_model(monkeypatch, FunctionModel(stream_function=stream_fn))
    resp = client.post("/api/chat", json=_chat_body("find me espresso videos"))
    assert resp.status_code == 200

    outputs = [
        o["output"]
        for o in _sse_objects(resp.text)
        if o.get("type") == "tool-output-available"
    ]
    assert outputs == [
        {
            "query": "espresso",
            "results": [
                {
                    "video_id": "brandnew000",
                    "title": "Video brandnew000",
                    "channel": "Some Channel",
                    "duration": 600,
                    "view_count": 1234,
                    "item_id": None,
                    "task_id": None,
                }
            ],
        }
    ]
    assert "search_youtube" in captured["tools"]
    assert "You cannot ingest anything" in captured["instructions"]


def test_item_chat_never_gets_search_youtube(client, monkeypatch):
    from pydantic_ai.models.function import FunctionModel

    from tests.backend.test_chat import _chat_body, _patch_model

    monkeypatch.setattr(
        "merlin.services.library.get_item",
        lambda _id: {"id": "item-1", "title": "T", "raw_content": "words"},
    )
    captured: dict = {}

    async def stream_fn(messages, info):
        captured["tools"] = [t.name for t in info.function_tools]
        captured["instructions"] = info.instructions or ""
        yield "ok"

    _patch_model(monkeypatch, FunctionModel(stream_function=stream_fn))
    client.post("/api/chat", json=_chat_body("hi", {"item_id": "item-1"}))
    assert "search_youtube" not in captured["tools"]
    assert "search_youtube" not in captured["instructions"]
