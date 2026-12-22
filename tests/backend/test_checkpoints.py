"""A retried ingest resumes from the steps its failed attempt finished.

Real task queue, plugin, persistence and DB; only YouTube, Groq, ffmpeg and the
summariser are faked, and they count their calls.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import time

import pytest

from merlin.core import checkpoints
from merlin.core.checkpoints import Checkpoints
from merlin.core.task_queue import TaskQueue
from merlin.db.engine import SessionFactory
from merlin.db.models import IngestCheckpoint, KnowledgeItem, YouTubeComment
from merlin.db.repositories.tasks import BackgroundTaskRepository
from merlin.knowledge_sources.plugins.youtube import plugin as plugin_mod
from merlin.knowledge_sources.plugins.youtube.audio_transcriber import AudioTranscriber
from merlin.knowledge_sources.plugins.youtube.extractors import SubtitlesUnavailable
from merlin.services import ingest

VID = "abcdefghijk"
POSTED = datetime(2026, 12, 1, tzinfo=UTC)


class World:
    """The faked outside: what each boundary does, and how often it was hit."""

    def __init__(self):
        self.calls = Counter()
        self.subtitles = True
        self.comments = [{"text": "nice", "like_count": 3, "posted_at": POSTED}]
        self.groq_ok = True
        self.summary_ok = True


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World()
    monkeypatch.setattr(checkpoints.settings, "ingest_audio_dir", str(tmp_path / "a"))

    def watch_page(video_id):
        w.calls["watch_page"] += 1
        info = {"title": "T", "channel": "C", "date": "01/12/2026", "views": "1,000"}
        return {"info": info, "comments": w.comments}

    def subtitles(video_id, languages, hint_text=""):
        w.calls["subtitles"] += 1
        if not w.subtitles:
            raise SubtitlesUnavailable("blocked")
        return {
            "subtitles": [{"start": 0, "duration": 1, "text": "hello there"}],
            "language_code": "en",
            "transcript_language": "en",
            "transcript_source": "manual",
        }

    def download(url, out_dir):
        w.calls["download"] += 1
        path = Path(out_dir) / "source.webm"
        path.write_bytes(b"raw")
        return True, str(path)

    def encode(source, out_dir):
        path = Path(out_dir) / "speech.ogg"
        path.write_bytes(b"speech")
        return str(path)

    def groq(path, report=None):
        w.calls["groq"] += 1
        assert Path(path).read_bytes() == b"speech"
        if not w.groq_ok:
            return False, None, "HTTP 413", None
        return True, [{"start": 0, "duration": 60, "text": "spoken"}], None, "english"

    class Summarizer:
        last_usage: dict = {}

        def summarize(self, **kwargs):
            w.calls["summary"] += 1
            if not w.summary_ok:
                raise RuntimeError("model down")
            w.summarized = kwargs
            return "## Overview\nok", {}, {}

    plugin = plugin_mod.YouTubePlugin()
    plugin._summarizer = Summarizer()
    monkeypatch.setattr(plugin_mod, "fetch_watch_page", watch_page)
    monkeypatch.setattr(plugin._subtitle_extractor, "extract_subtitles", subtitles)
    monkeypatch.setattr(AudioTranscriber, "download_audio", download)
    monkeypatch.setattr(AudioTranscriber, "_to_speech_audio", encode)
    monkeypatch.setattr(AudioTranscriber, "transcribe_audio", groq)
    monkeypatch.setattr(ingest, "_classify", lambda item_id: None)
    monkeypatch.setattr(ingest, "_index_for_search", lambda item_id: None)

    def run(**options) -> str:
        """One attempt; returns the status the task ended in."""
        w.calls.clear()
        q = TaskQueue(max_workers=1)
        task_id = q.submit_ingest(
            plugin,
            f"https://www.youtube.com/watch?v={VID}",
            {"languages": ["en", "fr"], **options},
            ingest.persist_result,
        )
        q._executor.shutdown(wait=True)
        with SessionFactory() as s:
            return BackgroundTaskRepository.get(s, task_id).status

    w.run = run
    return w


def _steps() -> set[str]:
    with SessionFactory() as s:
        return {row.step for row in s.query(IngestCheckpoint)}


def _audio() -> list[Path]:
    folder = checkpoints.audio_dir()
    return list(folder.iterdir()) if folder.is_dir() else []


def test_summary_failure_resumes_without_youtube_or_groq(world):
    world.subtitles = False
    world.summary_ok = False
    assert world.run() == "failed"
    assert _steps() == {"watch_page", "transcript"}
    assert _audio() == []  # the transcript is safe, so the audio is not needed

    world.summary_ok = True
    assert world.run() == "completed"
    assert world.calls == {"summary": 1}
    # The resumed attempt carries everything the first one learned.
    assert world.summarized["subtitles"] == "spoken"
    assert world.summarized["comments"] == world.comments
    with SessionFactory() as s:
        item = s.query(KnowledgeItem).one()
        assert (item.title, item.raw_content) == ("T", "spoken")
        assert item.youtube_metadata.transcript_source == "audio"
        assert s.query(YouTubeComment).one().posted_at == POSTED.replace(tzinfo=None)
    assert _steps() == set()


def test_groq_failure_keeps_the_audio(world):
    world.subtitles = False
    world.groq_ok = False
    assert world.run() == "failed"
    assert _steps() == {"watch_page"}
    assert len(_audio()) == 1

    world.groq_ok = True
    assert world.run() == "completed"
    assert world.calls == {"subtitles": 1, "groq": 1, "summary": 1}
    assert _audio() == [] and _steps() == set()


def test_reused_audio_that_fails_again_is_dropped(world):
    # In case the file itself is the problem, the third attempt gets a new one.
    world.subtitles = False
    world.groq_ok = False
    world.run()
    world.run()
    assert world.calls["download"] == 0
    assert _audio() == []
    world.run()
    assert world.calls["download"] == 1


def test_fresh_ignores_saved_steps(world):
    world.summary_ok = False
    world.run()
    world.run(fresh=True)
    assert world.calls == {"watch_page": 1, "subtitles": 1, "summary": 1}


def test_refetch_asks_for_fresh(make_item, monkeypatch):
    seen = {}
    monkeypatch.setattr(ingest.registry, "get", lambda _t: object())
    monkeypatch.setattr(
        ingest.task_queue, "submit_ingest", lambda **kw: seen.update(kw) or "t"
    )
    ingest.refetch(make_item(source_id=VID))
    assert seen["options"]["fresh"] is True


def test_changed_languages_refetch_only_the_transcript(world):
    world.summary_ok = False
    world.run()
    world.run(languages=["fr"])
    assert world.calls == {"subtitles": 1, "summary": 1}


def test_page_without_comments_is_fetched_again(world, monkeypatch):
    world.comments = None
    world.summary_ok = False
    world.run()
    assert _steps() == {"transcript"}
    world.run()
    assert world.calls["watch_page"] == 1


def test_expired_steps_are_ignored_and_pruned(world):
    world.subtitles = False
    world.groq_ok = False
    world.run()
    old = datetime.now(UTC) - timedelta(days=8)
    with SessionFactory() as s:
        s.query(IngestCheckpoint).update({"created_at": old})
        s.commit()
    [audio] = _audio()
    os.utime(audio, (time.time(), old.timestamp()))
    fresh = Checkpoints("youtube")
    fresh.save("other", "watch_page", {})

    assert fresh.load(VID, "watch_page") is None
    assert checkpoints.prune_expired() == 2
    assert _audio() == []
    assert fresh.load("other", "watch_page") == {}


def test_broken_storage_never_fails_the_ingest(world, monkeypatch, tmp_path):
    def broken(*_a, **_kw):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(checkpoints.IngestCheckpointRepository, "get", broken)
    monkeypatch.setattr(checkpoints.IngestCheckpointRepository, "put", broken)
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(checkpoints.settings, "ingest_audio_dir", str(blocker / "x"))
    world.subtitles = False
    assert world.run() == "completed"


def test_audio_sits_next_to_the_database_by_default(monkeypatch):
    monkeypatch.setattr(checkpoints.settings, "ingest_audio_dir", "")
    monkeypatch.setattr(
        checkpoints.settings, "database_url", "sqlite:////app/data/merlin.db"
    )
    assert checkpoints.audio_dir() == Path("/app/data/ingest_audio")
