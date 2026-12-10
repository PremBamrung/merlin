"""Top YouTube comments: the yt-dlp fetcher, storage, the API, the summary
grounding and the chat surfaces — real router → service → temp-SQLite path,
with yt-dlp / the LLM stubbed (conftest turns fetching off; tests here turn it
back on where they need it).
"""

from __future__ import annotations

from datetime import UTC, datetime
import time

import pytest

RAW = [
    {"id": "a", "text": "Decent video", "author": "@a", "like_count": 10,
     "parent": "root", "timestamp": 1_700_000_000},
    {"id": "b", "text": "Great point at 3:00", "author": "@b", "like_count": 900,
     "parent": "root"},
    {"id": "b.r", "text": "a reply", "author": "@r", "like_count": 5000,
     "parent": "b"},
    {"id": "c", "text": "Thanks for watching!", "author": "@creator",
     "like_count": 3, "parent": "root", "is_pinned": True,
     "author_is_uploader": True},
    {"id": "d", "text": "   ", "author": "@blank", "like_count": 99_999,
     "parent": "root"},
]  # fmt: skip


def _page(comments=None, **info) -> dict:
    """A yt-dlp `process=False` result: metadata + the deferred comment pages
    (whose own comment_count — the fetched count — must not win)."""
    raw = {"title": "T", "channel": "C", "comment_count": 1234, **info}
    if isinstance(comments, Exception):

        def post():
            raise comments

        raw["__post_extractor"] = post
    elif comments is not None:
        raw["__post_extractor"] = lambda: {
            "comments": comments,
            "comment_count": len(comments),
        }
    return raw


def _fake_ytdl(info: dict | Exception, seen: dict | None = None):
    class FakeYDL:
        def __init__(self, opts):
            if seen is not None:
                seen["opts"] = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False, process=True):
            if seen is not None:
                seen["process"] = process
            if isinstance(info, Exception):
                raise info
            return dict(info)

    return FakeYDL


@pytest.fixture
def comments_on(monkeypatch):
    from merlin.config import settings

    monkeypatch.setattr(settings, "youtube_comments_limit", 20)


@pytest.fixture
def no_cooldown(monkeypatch):
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    monkeypatch.setattr(mod._comments_rate_limiter, "in_cooldown", lambda: False)
    monkeypatch.setattr(mod._comments_rate_limiter, "wait", lambda: None)
    monkeypatch.setattr(mod._comments_rate_limiter, "clear_cooldown", lambda: None)


def _store(item_id: str, comments: list[dict]) -> None:
    from merlin.db.engine import SessionFactory
    from merlin.db.repositories.knowledge import YouTubeCommentRepository

    with SessionFactory() as session:
        YouTubeCommentRepository.replace(session, item_id, comments)
        session.commit()


def _comment(text: str, likes: int = 1, **kw) -> dict:
    return {"comment_id": text[:8], "author": "@v", "text": text,
            "like_count": likes, **kw}  # fmt: skip


# --------------------------------------------------------------------------- #
# Fetcher (one yt-dlp watch-page call)
# --------------------------------------------------------------------------- #


def test_fetch_sorts_pinned_then_likes_and_drops_replies(
    comments_on, no_cooldown, monkeypatch
):
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    seen: dict = {}
    raw = RAW + [{"id": "h", "text": "Hearted", "like_count": 1, "is_favorited": True}]
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(_page(raw), seen))
    out = mod.fetch_top_comments("vid12345678")

    assert [c["comment_id"] for c in out] == ["c", "b", "a", "h"]  # no reply/blank
    assert out[0]["is_pinned"] and out[0]["is_uploader"]
    assert out[2]["posted_at"] == datetime.fromtimestamp(1_700_000_000, UTC)
    assert out[3]["is_hearted"] and not out[0]["is_hearted"]
    yt = seen["opts"]["extractor_args"]["youtube"]
    assert yt["comment_sort"] == ["top"]
    assert yt["max_comments"] == ["20", "20", "0"]  # top-level only
    assert seen["opts"]["skip_download"] and seen["opts"]["getcomments"]
    assert seen["process"] is False  # no format selection; comments deferred


def test_watch_page_maps_metadata_and_keeps_total_comment_count(
    comments_on, no_cooldown, monkeypatch
):
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    raw = _page(
        RAW,
        title="Espresso myths",
        channel="Lance",
        upload_date="20260214",
        view_count=1234567,
        duration=3725,
        channel_follower_count=803000,
        description="desc",
        comment_count=4321,
    )
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(raw))
    page = mod.fetch_watch_page("v")
    assert page["info"] == {
        "title": "Espresso myths",
        "channel": "Lance",
        "date": "14/02/2026",
        "views": "1,234,567",
        "duration": "01:02:05",
        "subscribers": "803,000",
        "videos": None,
        "description": "desc",
        "comment_count": 4321,  # the page's total, not the 3 fetched
    }
    assert len(page["comments"]) == 3


def test_watch_page_without_comments_when_off(no_cooldown, monkeypatch):
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    seen: dict = {}
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(_page(), seen))
    page = mod.fetch_watch_page("v")  # conftest: YOUTUBE_COMMENTS_LIMIT=0
    assert page["comments"] is None and page["info"]["title"] == "T"
    assert seen["opts"]["getcomments"] is False


def test_comment_pages_failing_keeps_metadata(comments_on, no_cooldown, monkeypatch):
    """Metadata came back, the comment pages didn't: info kept, comments None
    ("not fetched"), and a block there trips the watch-page cooldown."""
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    tripped = []
    monkeypatch.setattr(
        mod._comments_rate_limiter, "trip_cooldown", lambda: tripped.append(1) or 60
    )
    page_429 = _page(Exception("HTTP Error 429: Too Many Requests"))
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(page_429))
    page = mod.fetch_watch_page("v")
    assert page["info"]["title"] == "T" and page["comments"] is None
    assert tripped == [1]
    with pytest.raises(mod.CommentsUnavailable):
        mod.fetch_top_comments("v")


def test_subtitle_cooldown_does_not_block_comments(
    comments_on, no_cooldown, monkeypatch
):
    """The bug this fixes: a transcript-endpoint block used to skip comments
    for every ingest for 30 min–2 h."""
    from merlin.knowledge_sources.plugins.youtube import comments as mod, extractors

    monkeypatch.setattr(extractors._subtitle_rate_limiter, "in_cooldown", lambda: True)
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(_page(RAW)))
    assert len(mod.fetch_top_comments("v")) == 3


def test_fetch_is_spaced_by_its_own_limiter(comments_on, no_cooldown, monkeypatch):
    """Every fetch takes a watch-page limiter slot (not the subtitle one) and
    asks yt-dlp to pause between the calls inside the fetch."""
    from merlin.knowledge_sources.plugins.youtube import comments as mod, extractors

    waits = []
    monkeypatch.setattr(mod._comments_rate_limiter, "wait", lambda: waits.append(1))
    monkeypatch.setattr(
        extractors._subtitle_rate_limiter,
        "wait",
        lambda: (_ for _ in ()).throw(AssertionError("subtitle slot used")),
    )
    seen: dict = {}
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(_page(RAW), seen))
    mod.fetch_top_comments("v", limit=5)
    mod.fetch_top_comments("v", limit=5)
    assert waits == [1, 1]
    assert seen["opts"]["sleep_interval_requests"] > 0


def test_fetch_rechecks_cooldown_after_waiting(monkeypatch):
    """A block tripped by another worker while we waited cancels our fetch."""
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    states = iter([False, True])
    monkeypatch.setattr(mod._comments_rate_limiter, "in_cooldown", lambda: next(states))
    monkeypatch.setattr(mod._comments_rate_limiter, "wait", lambda: None)
    monkeypatch.setattr(mod, "_cooldown_skip_message", lambda: "blocked meanwhile")
    monkeypatch.setattr(
        mod.yt_dlp, "YoutubeDL", _fake_ytdl(AssertionError("must not fetch"))
    )
    with pytest.raises(mod.CommentsUnavailable, match="blocked meanwhile"):
        mod.fetch_top_comments("v", limit=5)


def test_fetch_respects_limit(no_cooldown, monkeypatch):
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(_page(RAW)))
    assert [c["comment_id"] for c in mod.fetch_top_comments("v", limit=2)] == [
        "c",
        "b",
    ]


def test_fetch_off_or_cooled_down_raises(monkeypatch):
    from merlin.knowledge_sources.plugins.youtube import comments as mod

    with pytest.raises(mod.CommentsUnavailable, match="off"):
        mod.fetch_top_comments("v")  # conftest: YOUTUBE_COMMENTS_LIMIT=0

    monkeypatch.setattr(mod._comments_rate_limiter, "in_cooldown", lambda: True)
    monkeypatch.setattr(mod, "_cooldown_skip_message", lambda: "cooling down")
    with pytest.raises(mod.CommentsUnavailable, match="cooling down"):
        mod.fetch_top_comments("v", limit=5)


def test_fetch_ip_block_trips_its_own_cooldown(no_cooldown, monkeypatch):
    from merlin.knowledge_sources.plugins.youtube import comments as mod, extractors

    tripped = []
    monkeypatch.setattr(
        mod._comments_rate_limiter, "trip_cooldown", lambda: tripped.append(1) or 60
    )
    monkeypatch.setattr(
        extractors._subtitle_rate_limiter,
        "trip_cooldown",
        lambda: (_ for _ in ()).throw(AssertionError("subtitle cooldown tripped")),
    )
    monkeypatch.setattr(
        mod.yt_dlp, "YoutubeDL", _fake_ytdl(Exception("HTTP Error 429: Too Many"))
    )
    with pytest.raises(mod.CommentsUnavailable):
        mod.fetch_top_comments("v", limit=5)
    assert tripped == [1]

    # Best-effort wrapper swallows it: None = "not fetched".
    monkeypatch.setattr(mod.yt_dlp, "YoutubeDL", _fake_ytdl(Exception("boom")))
    monkeypatch.setattr(mod.settings, "youtube_comments_limit", 5)
    assert mod.try_fetch_top_comments("v") is None


# --------------------------------------------------------------------------- #
# Storage + API
# --------------------------------------------------------------------------- #


def test_list_comments_never_fetched(client, make_item):
    item_id = make_item()
    body = client.get(f"/api/items/{item_id}/comments").json()
    assert body == {
        "item_id": item_id,
        "enabled": False,
        "fetched_at": None,
        "comments": [],
    }
    assert client.get("/api/items/nope/comments").status_code == 404


def test_replace_ranks_and_stamps(client, make_item, comments_on):
    item_id = make_item()
    _store(item_id, [_comment("first", 5), _comment("second", 2)])
    _store(item_id, [_comment("new top", 9, is_pinned=True), _comment("next", 1)])

    body = client.get(f"/api/items/{item_id}/comments").json()
    assert body["enabled"] is True
    assert body["fetched_at"] is not None
    assert [c["text"] for c in body["comments"]] == ["new top", "next"]
    assert body["comments"][0]["is_pinned"] is True


def _meta(item_id: str):
    from merlin.db.engine import SessionFactory
    from merlin.db.models import YouTubeMetadata

    with SessionFactory() as session:
        meta = session.get(YouTubeMetadata, item_id)
        session.expunge(meta)
        return meta


def test_refresh_replaces_stored_set(client, make_item, comments_on, monkeypatch):
    from merlin.services import comments as svc

    item_id = make_item(source_id="vidREFRESH1")
    _store(item_id, [_comment("stale")])
    calls = []

    def fake_fetch(video_id, comments_limit=None):
        calls.append(video_id)
        return {
            "info": {"comment_count": 777},
            "comments": [_comment("fresh", 42, is_uploader=True)],
        }

    monkeypatch.setattr(svc, "fetch_watch_page", fake_fetch)
    res = client.post(f"/api/items/{item_id}/comments/refresh")
    assert res.status_code == 200
    assert calls == ["vidREFRESH1"]
    assert [c["text"] for c in res.json()["comments"]] == ["fresh"]
    assert res.json()["comments"][0]["is_uploader"] is True
    assert _meta(item_id).comment_count == 777


def test_refresh_failure_is_400_and_keeps_stored(
    client, make_item, comments_on, monkeypatch
):
    from merlin.knowledge_sources.plugins.youtube.comments import (
        CommentsUnavailable,
    )
    from merlin.services import comments as svc

    item_id = make_item()
    _store(item_id, [_comment("kept")])

    def boom(video_id, comments_limit=None):
        raise CommentsUnavailable("YouTube said no")

    monkeypatch.setattr(svc, "fetch_watch_page", boom)
    res = client.post(f"/api/items/{item_id}/comments/refresh")
    assert res.status_code == 400
    assert "YouTube said no" in res.json()["error"]["message"]
    kept = client.get(f"/api/items/{item_id}/comments").json()["comments"]
    assert [c["text"] for c in kept] == ["kept"]
    assert client.post("/api/items/nope/comments/refresh").status_code == 404


def test_deleting_item_deletes_comments(client, make_item):
    from sqlalchemy import text

    from merlin.db.engine import engine

    item_id = make_item()
    _store(item_id, [_comment("bye")])
    assert client.delete(f"/api/items/{item_id}").status_code == 204
    with engine.connect() as conn:
        left = conn.execute(text("SELECT COUNT(*) FROM youtube_comments")).scalar()
    assert left == 0


# --------------------------------------------------------------------------- #
# Ingest + re-summarise
# --------------------------------------------------------------------------- #


def _wait_for_task(task_id: str, timeout: float = 10.0) -> dict:
    from merlin.services import ingest

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = ingest.get_task(task_id)
        if task and task["status"] in ("completed", "failed"):
            return task
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish within {timeout}s")


def test_persist_result_stores_comments(client, make_task, monkeypatch):
    from merlin.knowledge_sources.base import IngestResult
    from merlin.services import comments as svc, ingest

    monkeypatch.setattr(ingest, "_classify", lambda item_id: None)
    task_id = make_task(task_type="ingest_youtube")
    result = IngestResult(
        source_type="youtube",
        source_id="vidPERSIST1",
        title="T",
        raw_content="words",
        source_metadata={"video_id": "vidPERSIST1"},
        comments=[_comment("top one", 7), _comment("second", 3)],
    )
    ingest.persist_result(task_id, result)

    item_id = ingest.get_task(task_id)["knowledge_item_id"]
    stored = svc.list_comments(item_id)
    assert [c["text"] for c in stored["comments"]] == ["top one", "second"]
    assert stored["fetched_at"] is not None


def test_resummarize_self_heals_comments(client, make_item, comments_on, monkeypatch):
    from merlin.knowledge_sources.registry import registry
    from merlin.services import comments as svc, ingest

    item_id = make_item(description="has one", source_id="vidHEAL0001")
    fetched = []

    def fake_try(video_id):
        fetched.append(video_id)
        return [_comment("viewers loved it", 120)]

    monkeypatch.setattr(ingest, "try_fetch_top_comments", fake_try)
    captured: dict = {}

    def fake_resummarize(*, comments=None, **kwargs):
        captured["comments"] = comments
        return ("## Overview\nnew", {}, {})

    monkeypatch.setattr(registry.get("youtube"), "resummarize", fake_resummarize)

    assert _wait_for_task(ingest.resummarize(item_id))["status"] == "completed"
    assert fetched == ["vidHEAL0001"]
    assert [c["text"] for c in captured["comments"]] == ["viewers loved it"]
    assert svc.list_comments(item_id)["fetched_at"] is not None

    # Healed: the next redo reuses the stored set without fetching again.
    assert _wait_for_task(ingest.resummarize(item_id))["status"] == "completed"
    assert fetched == ["vidHEAL0001"]
    assert [c["text"] for c in captured["comments"]] == ["viewers loved it"]


def test_resummarize_no_fetch_when_off(client, make_item, monkeypatch):
    from merlin.knowledge_sources.registry import registry
    from merlin.services import ingest

    item_id = make_item(description="has one")

    def boom(video_id):
        raise AssertionError("must not fetch comments when they're off")

    monkeypatch.setattr(ingest, "try_fetch_top_comments", boom)
    monkeypatch.setattr(
        registry.get("youtube"),
        "resummarize",
        lambda **kw: ("## Overview\nnew", {}, {}),
    )
    assert _wait_for_task(ingest.resummarize(item_id))["status"] == "completed"


# --------------------------------------------------------------------------- #
# Summariser
# --------------------------------------------------------------------------- #


def test_comments_block_and_prompt():
    from merlin.knowledge_sources.plugins.youtube.summarizer import VideoSummarizer

    s = VideoSummarizer(model=object())
    assert s._build_comments_block(None) == ""
    assert s._build_comments_block([{"text": "  "}]) == ""

    block = s._build_comments_block(
        [
            _comment("x" * 2000, 50, is_uploader=True),
            _comment("nice {braces}", 2, is_hearted=True),
        ],
        comment_count=1500,
    )
    assert "## What Viewers Say" in block
    assert "#1 (50 likes, creator) " in block
    assert "#2 (2 likes, hearted by creator) nice {braces}" in block
    assert "Top 2 viewer comments of the 1,500 on the video" in block
    assert "[#2 #5 #11]" in block  # the model cites, code counts
    assert "x" * 500 + "…" in block and "x" * 501 not in block

    prompt = s.template.format(
        subtitles="SUBS",
        lang="english",
        title="T",
        channel="C",
        description_block="",
        comments_block=block,
    )
    assert prompt.index("SUBS") < prompt.index("viewer comments of the")
    assert "nice {braces}" in prompt


def test_key_points_parser_stops_at_next_section():
    from merlin.knowledge_sources.plugins.youtube.summarizer import VideoSummarizer

    summary = (
        "## Overview\nIntro.\n\n## Main Key Points\n"
        "1. **Point one** - detail [00:01:00]\n"
        "2. **Point two** - detail [00:02:00]\n\n"
        "## What Viewers Say\n- Viewers - pushed back [00:09:00]\n"
    )
    topics, timestamps = VideoSummarizer(model=object()).extract_topics_and_timestamps(
        summary
    )
    assert set(timestamps) == {"00:01:00", "00:02:00"}


# --------------------------------------------------------------------------- #
# Chat
# --------------------------------------------------------------------------- #


class _Ctx:
    def __init__(self, deps):
        self.deps = deps


def test_get_comments_tool(make_item):
    from merlin.rag.agent import ChatDeps, get_comments

    item_id = make_item(title="Espresso myths")
    deps = ChatDeps()
    out = get_comments(_Ctx(deps), item_id)  # type: ignore[arg-type]
    assert "never fetched" in out

    _store(item_id, [_comment("Myth 3 is wrong", 300, is_uploader=True)])
    out = get_comments(_Ctx(deps), item_id, limit=5)  # type: ignore[arg-type]
    assert "Myth 3 is wrong" in out
    assert "300 likes [creator]" in out
    assert item_id in deps.cited

    _store(item_id, [])
    assert "has no comments" in get_comments(_Ctx(deps), item_id)  # type: ignore[arg-type]
    assert "No item found" in get_comments(_Ctx(deps), "nope")  # type: ignore[arg-type]


def test_item_chat_context_includes_comments(make_item):
    from merlin.services.chat import item_instructions

    item_id = make_item()
    assert "TOP VIEWER COMMENTS" not in item_instructions(item_id)
    _store(item_id, [_comment("Loved the ending", 12)])
    text = item_instructions(item_id)
    assert "TOP VIEWER COMMENTS" in text
    assert "Loved the ending" in text


# --------------------------------------------------------------------------- #
# "What Viewers Say": [#n] tags → exact figures
# --------------------------------------------------------------------------- #

VIEWERS = [
    _comment("Thanks for watching", 3, is_pinned=True, is_uploader=True),
    _comment("Myth 3 is wrong, it's 9 bars", 4300, is_hearted=True),
    _comment("Agree on grinders", 900),
    _comment("Also wrong about beans", 120),
]


def test_viewer_refs_become_exact_counts():
    from merlin.knowledge_sources.plugins.youtube.summarizer import VideoSummarizer

    summary = (
        "## Overview\nIntro [#1].\n\n"
        "## What Viewers Say\n"
        "- **Pushback on pressure** - myth 3 is off [#2, #4]\n"
        "- **Grinder agreement** - agree [#3 #99] [#3]\n"
        "- **Made up** - nothing [#42]\n"
    )
    out = VideoSummarizer(model=object()).resolve_viewer_refs(
        summary, VIEWERS, comment_count=1234
    )
    lines = out.split("\n")
    assert "Intro [#1]." in out  # outside the section: untouched
    assert lines[4] == (
        "- **Pushback on pressure** - myth 3 is off _(2 comments · 4.4k likes · "
        "83% of likes · hearted by creator)_"
    )
    # Unknown #99 dropped, duplicate #3 counted once.
    assert (
        lines[5]
        == "- **Grinder agreement** - agree _(1 comment · 900 likes · 17% of likes)_"
    )
    assert lines[6] == "- **Made up** - nothing"  # no valid refs → no figures
    assert out.rstrip().endswith("_Based on the top 4 of 1.2k comments._")
    assert "[#" not in out.split("## What Viewers Say")[1]


def test_viewer_refs_footer_before_next_section_and_no_ops():
    from merlin.knowledge_sources.plugins.youtube.summarizer import VideoSummarizer

    s = VideoSummarizer(model=object())
    summary = "## What Viewers Say\n- **A** - b [#1]\n\n## Extra\nmore\n"
    out = s.resolve_viewer_refs(summary, VIEWERS[:1], comment_count=None)
    assert out.split("\n")[:5] == [
        "## What Viewers Say",
        "- **A** - b _(1 comment · 3 likes · 100% of likes · incl. the creator"
        " · pinned)_",
        "",
        "_Based on the top 1 comment._",
        "",
    ]
    assert "## Extra\nmore" in out
    assert (
        s.resolve_viewer_refs("## Overview\nx [#1]", VIEWERS) == "## Overview\nx [#1]"
    )
    assert s.resolve_viewer_refs(summary, None) == summary


# --------------------------------------------------------------------------- #
# Plugin: one watch-page call, pytube only as the fallback
# --------------------------------------------------------------------------- #


def _ingest_with(monkeypatch, watch_page):
    from merlin.knowledge_sources.base import IngestRequest
    from merlin.knowledge_sources.plugins.youtube import plugin as plugin_mod

    seen: dict = {}

    class Summ:
        last_usage: dict = {}

        def summarize(self, **kw):
            seen["summarize"] = kw
            return "## Overview\nok", {}, {}

    plugin = plugin_mod.YouTubePlugin()
    plugin._summarizer = Summ()
    monkeypatch.setattr(plugin_mod, "fetch_watch_page", watch_page)
    monkeypatch.setattr(
        plugin._video_extractor,
        "extract_video_info",
        lambda url: seen.setdefault("pytube", True)
        and {"title": "PT", "channel": "C", "date": "", "views": "", "description": ""},
    )
    monkeypatch.setattr(
        plugin._subtitle_extractor,
        "extract_subtitles",
        lambda *a, **k: {
            "subtitles": [{"start": 0, "duration": 1, "text": "hi"}],
            "language_code": "en",
            "transcript_language": "en",
            "transcript_source": "manual",
        },
    )
    req = IngestRequest(raw_input="https://www.youtube.com/watch?v=abcdefghijk")
    return plugin.ingest(req), seen


def test_ingest_uses_one_watch_page_call(monkeypatch):
    page = {
        "info": {"title": "YT", "channel": "C", "date": "14/02/2026",
                 "views": "1,234", "description": "d", "comment_count": 999},
        "comments": [_comment("great", 5)],
    }  # fmt: skip
    result, seen = _ingest_with(monkeypatch, lambda vid: page)
    assert "pytube" not in seen
    assert result.title == "YT" and result.comments == page["comments"]
    assert result.source_metadata["comment_count"] == 999
    assert result.source_metadata["views"] == 1234
    assert seen["summarize"]["comment_count"] == 999


def test_ingest_falls_back_to_pytube_without_comments(monkeypatch):
    from merlin.knowledge_sources.plugins.youtube.comments import CommentsUnavailable

    def blocked(vid):
        raise CommentsUnavailable("cooling down")

    result, seen = _ingest_with(monkeypatch, blocked)
    assert seen["pytube"] and result.title == "PT"
    assert result.comments is None  # "not fetched" → the heal picks it up


# --------------------------------------------------------------------------- #
# Quiet re-summarise + background heal
# --------------------------------------------------------------------------- #


def _set_meta(item_id: str, **fields) -> None:
    from merlin.db.engine import SessionFactory
    from merlin.db.models import KnowledgeItem, YouTubeMetadata

    with SessionFactory() as session:
        meta = session.get(YouTubeMetadata, item_id)
        item = session.get(KnowledgeItem, item_id)
        for k, v in fields.items():
            setattr(item if hasattr(KnowledgeItem, k) else meta, k, v)
        session.commit()


def test_quiet_resummarize_keeps_place_and_read_state(client, make_item, monkeypatch):
    from merlin.db.engine import SessionFactory
    from merlin.db.models import KnowledgeItem
    from merlin.knowledge_sources.registry import registry
    from merlin.services import ingest

    then = datetime(2026, 1, 1)
    item_id = make_item(ingested_at=then, read_at=then)
    _set_meta(item_id, comment_count=4321)
    captured: dict = {}

    def fake_resummarize(**kw):
        captured.update(kw)
        return ("## Overview\nnew", {}, {})

    monkeypatch.setattr(registry.get("youtube"), "resummarize", fake_resummarize)
    task_id = ingest.resummarize(item_id, quiet=True)
    assert _wait_for_task(task_id)["status"] == "completed"
    assert captured["comment_count"] == 4321
    with SessionFactory() as session:
        item = session.get(KnowledgeItem, item_id)
        assert item.summary == "## Overview\nnew"
        assert item.surfaced_at == then and item.read_at == then


def test_heal_candidates_skip_items_that_predate_comments(make_item):
    from merlin.services import comments as svc

    assert svc.heal_candidates() == []  # nothing ever fetched → no cutoff

    old = make_item(ingested_at=datetime(2025, 1, 1))
    first = make_item(ingested_at=datetime(2026, 6, 1))
    _set_meta(first, comments_fetched_at=datetime(2026, 6, 1))
    missed = make_item(ingested_at=datetime(2026, 7, 1), source_id="vidMISSED01")
    make_item(ingested_at=datetime(2026, 7, 2), status="failed")

    assert svc.heal_candidates() == [{"item_id": missed, "video_id": "vidMISSED01"}]
    assert old not in [c["item_id"] for c in svc.heal_candidates()]


def test_heal_pass(make_item, comments_on, monkeypatch):
    """Comments found → stored + quiet re-summarise in the stored summary
    language; none → stamped only; failures counted, given up after 3."""
    from merlin.knowledge_sources.plugins.youtube.comments import CommentsUnavailable
    from merlin.services import comments as svc, ingest

    first = make_item(ingested_at=datetime(2026, 6, 1))
    _set_meta(first, comments_fetched_at=datetime(2026, 6, 1))
    has = make_item(ingested_at=datetime(2026, 7, 3), source_id="vidHAS00001")
    _set_meta(has, summary_language="french")
    none = make_item(ingested_at=datetime(2026, 7, 2), source_id="vidNONE0001")
    bad = make_item(ingested_at=datetime(2026, 7, 1), source_id="vidBAD00001")

    def fetch(video_id, comments_limit=None):
        if video_id == "vidBAD00001":
            raise CommentsUnavailable("video unavailable")
        found = [_comment("loved it", 9)] if video_id == "vidHAS00001" else []
        return {"info": {"comment_count": 50}, "comments": found}

    resummarized = []
    monkeypatch.setattr(svc, "fetch_watch_page", fetch)
    monkeypatch.setattr(svc, "comments_cooling_down", lambda: False)
    monkeypatch.setattr(
        ingest,
        "resummarize",
        lambda item_id, languages=None, quiet=False: resummarized.append(
            (item_id, languages, quiet)
        ),
    )

    out = svc.heal_missing_comments()
    assert out == {"checked": 3, "fetched": 2, "resummarized": 1, "failed": 1,
                   "cooling_down": False}  # fmt: skip
    assert resummarized == [(has, ["fr"], True)]
    assert [c["text"] for c in svc.list_comments(has)["comments"]] == ["loved it"]
    assert _meta(has).comment_count == 50
    assert svc.list_comments(none)["fetched_at"] is not None  # stamped, no redo
    assert svc.heal_candidates() == [{"item_id": bad, "video_id": "vidBAD00001"}]

    svc.heal_missing_comments()
    svc.heal_missing_comments()
    assert svc.heal_missing_comments()["checked"] == 0  # gave up after 3


def test_heal_stops_while_cooling_down(make_item, comments_on, monkeypatch):
    from merlin.services import comments as svc

    first = make_item(ingested_at=datetime(2026, 6, 1))
    _set_meta(first, comments_fetched_at=datetime(2026, 6, 1))
    make_item(ingested_at=datetime(2026, 7, 1))
    monkeypatch.setattr(svc, "comments_cooling_down", lambda: True)
    monkeypatch.setattr(
        svc, "fetch_watch_page", lambda *a, **k: pytest.fail("must not fetch")
    )
    out = svc.heal_missing_comments()
    assert out["cooling_down"] is True and out["checked"] == 0


def test_heal_off_when_comments_off(make_item):
    from merlin.services import comments as svc

    assert svc.heal_missing_comments()["checked"] == 0  # conftest: limit 0
