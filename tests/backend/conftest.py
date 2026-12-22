"""Fixtures for the FastAPI backend tests.

These tests exercise the real router → `merlin.services` → SQLite path against
an **isolated temp database** built by the **real Alembic migrations** (so the
FTS5 virtual table + triggers exist exactly as in prod). Only the network/LLM
boundaries are monkeypatched per-test — the DB path is genuine.

`DATABASE_URL` must point at the temp file *before* `merlin.config` is first
imported (it builds a module-level `settings` singleton and a bound engine), so
it is set here at import time, before any `api`/`merlin` import.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import uuid

import pytest

# --- point the core library at a throwaway DB BEFORE importing it ----------- #
_TMP_DIR = Path(tempfile.mkdtemp(prefix="merlin-test-"))
_DB_PATH = _TMP_DIR / "test.db"
import os  # noqa: E402

os.environ["DATABASE_URL"] = f"sqlite:///{_DB_PATH}"
# Plain rollback journal — no WAL sidecar files for a short-lived test DB.
os.environ["SQLITE_JOURNAL_MODE"] = "DELETE"
# Force the no-op embedder so the retriever's vector arm stays inert and tests
# never hit the live Jina API (the project .env may set EMBEDDING_PROVIDER=jina).
# Tests that exercise the Jina path monkeypatch the embedder explicitly.
os.environ["EMBEDDING_PROVIDER"] = "none"
# Comment fetching off, so ingest / re-summarise paths never reach YouTube.
# Tests that exercise comments turn it back on via monkeypatch.
os.environ["YOUTUBE_COMMENTS_LIMIT"] = "0"
os.environ["YOUTUBE_COMMENTS_MIN_INTERVAL"] = "0"
os.environ["COMMENTS_HEAL_ENABLED"] = "false"
# No spacing between YouTube topic searches (the yt-dlp call is faked anyway).
os.environ["YOUTUBE_SEARCH_MIN_INTERVAL"] = "0"
# Tests assume the code default provider, whatever the local .env picks (the
# daily driver runs LiteLLM). LiteLLM tests opt in via monkeypatch.
os.environ["LLM_PROVIDER"] = "openrouter"
# No local LLM unless a test configures one (the .env may point at a real one).
os.environ["LOCAL_LLM_BASE_URL"] = ""
os.environ["LOCAL_LLM_MODEL"] = ""

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session", autouse=True)
def _migrate_temp_db():
    """Create the full schema (tables + FTS triggers) via Alembic, once."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(cfg, "head")
    yield


@pytest.fixture
def client(_migrate_temp_db):
    from fastapi.testclient import TestClient

    from api.main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_tables(_migrate_temp_db):
    """Truncate item/task tables between tests for isolation."""
    yield
    from sqlalchemy import text

    from merlin.db.engine import engine

    with engine.begin() as conn:
        # Children/related first; the FTS triggers keep knowledge_fts in sync.
        for table in (
            "background_tasks",
            "youtube_comments",
            "youtube_metadata",
            "embeddings",
            "llm_usage",
            "item_topics",
            "topic_proposals",
            "topics",
            "knowledge_items",
            "chat_messages",
            "chat_threads",
            "app_state",
            "ingest_checkpoints",
        ):
            conn.execute(text(f"DELETE FROM {table}"))


@pytest.fixture
def make_item():
    """Factory inserting a completed KnowledgeItem (+ YouTube metadata).

    Returns the new item id; accepts overrides for the columns tests assert on.
    """

    def _make(**overrides) -> str:
        from merlin.db.engine import SessionFactory
        from merlin.db.models import KnowledgeItem, YouTubeMetadata

        item_id = overrides.pop("id", str(uuid.uuid4()))
        video_id = overrides.pop("source_id", f"vid_{item_id[:8]}")
        tags = overrides.pop("tags", ["ai", "python"])
        sections = overrides.pop("sections", {"Overview": "00:00:00"})
        timestamps = overrides.pop("timestamps", {"Overview": 0})
        channel = overrides.pop("channel", "Test Channel")
        description = overrides.pop("description", None)

        item = KnowledgeItem(
            id=item_id,
            source_type=overrides.pop("source_type", "youtube"),
            source_id=video_id,
            title=overrides.pop("title", "Test Video"),
            author=overrides.pop("author", channel),
            summary=overrides.pop("summary", "A test summary about transformers."),
            summary_length=overrides.pop("summary_length", "short"),
            raw_content=overrides.pop("raw_content", "Full transcript text here."),
            tags=json.dumps(tags),
            sections=json.dumps(sections),
            word_count=overrides.pop("word_count", 1944),
            llm_model=overrides.pop("llm_model", "deepseek/test"),
            status=overrides.pop("status", "completed"),
            error_message=overrides.pop("error_message", None),
        )
        # Like migration 016's backfill: an item starts surfaced when ingested.
        if "ingested_at" in overrides:
            overrides.setdefault("surfaced_at", overrides["ingested_at"])
        for key, value in overrides.items():
            setattr(item, key, value)

        with SessionFactory() as session:
            session.add(item)
            session.flush()
            session.add(
                YouTubeMetadata(
                    knowledge_item_id=item.id,
                    video_id=video_id,
                    channel=channel,
                    views=12345,
                    duration="00:16:59",
                    subscribers="1.2M",
                    videos_count="803",
                    thumbnail_url="https://img.example/thumb.jpg",
                    detected_language="en",
                    description=description,
                    timestamps=json.dumps(timestamps),
                )
            )
            session.commit()
        return item_id

    return _make


@pytest.fixture
def make_task():
    """Factory inserting a background_tasks row; returns the task id."""

    def _make(**overrides) -> str:
        from merlin.db.engine import SessionFactory
        from merlin.db.models import BackgroundTask

        task_id = overrides.pop("id", str(uuid.uuid4()))
        task = BackgroundTask(
            id=task_id,
            task_type=overrides.pop("task_type", "ingest_youtube"),
            status=overrides.pop("status", "processing"),
            progress=overrides.pop("progress", 62),
            message=overrides.pop("message", "Downloading audio…"),
            input_data=json.dumps(overrides.pop("input_data", {"raw_input": "url"})),
            result_data=overrides.pop("result_data", None),
            error=overrides.pop("error", None),
            knowledge_item_id=overrides.pop("knowledge_item_id", None),
        )
        for key, value in overrides.items():
            setattr(task, key, value)

        with SessionFactory() as session:
            session.add(task)
            session.commit()
        return task_id

    return _make


@pytest.fixture(autouse=True)
def _offline_titles(monkeypatch):
    """Every library-chat turn generates a thread title in the background; keep
    that LLM call offline (`generate_title` swallows the error → no title).
    Tests that want a title patch `chat_history.generate_title`."""
    from merlin.rag.agent import title_agent

    def _offline(*_a, **_kw):
        raise RuntimeError("no title model in tests")

    monkeypatch.setattr(title_agent, "run_sync", _offline)


@pytest.fixture(autouse=True)
def _fresh_turn_registry(monkeypatch):
    """A clean background-chat-turn registry per test (it's process-global)."""
    from merlin.services import chat_turns

    monkeypatch.setattr(chat_turns, "registry", chat_turns.TurnRegistry())


@pytest.fixture
def wait_for_turns():
    """Block until every background chat turn has finished, including its
    after-work (usage capture), which runs once the stream has closed."""
    import time

    from merlin.services import chat_turns

    def _wait(timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while any(
            t.task is not None and not t.task.done()
            for t in list(chat_turns.registry._turns.values())
        ):
            if time.monotonic() > deadline:
                raise AssertionError("chat turn still running")
            time.sleep(0.01)

    return _wait
