"""
Ingestion service — submit YouTube URLs for background processing and inspect
task progress. Wraps the plugin registry + task queue so the UI stays thin.

`persist_result` is the `on_complete` callback (moved verbatim from the old
FastAPI `sources/youtube.py` router); it upserts the knowledge item + YouTube
metadata and marks the task completed.
"""

from datetime import UTC, datetime
import json
import threading
import uuid

from merlin.config import settings
from merlin.core import tunables
from merlin.core.checkpoints import Checkpoints
from merlin.core.logging import logger
from merlin.core.task_queue import task_queue
from merlin.db.engine import SessionFactory
from merlin.db.models import KnowledgeItem
from merlin.db.repositories.checkpoints import IngestCheckpointRepository
from merlin.db.repositories.knowledge import (
    KnowledgeItemRepository,
    YouTubeCommentRepository,
    YouTubeMetadataRepository,
)
from merlin.db.repositories.tasks import BackgroundTaskRepository
from merlin.knowledge_sources.plugins.youtube.comments import try_fetch_top_comments
from merlin.knowledge_sources.plugins.youtube.extractors import VideoExtractor
from merlin.knowledge_sources.registry import registry
from merlin.services.comments import comment_dict

# Summaries come in one length. "medium" and "long" were retired; legacy
# items may still have them stored until they're re-summarised.
_SUMMARY_LENGTH = "short"

# Serialises submit_youtube's "is this video already queued?" check with the
# task insert that follows it, so two near-simultaneous submits of one URL
# can't both pass the check. The queue is in-process (one server process), so a
# thread lock is the whole story.
_submit_lock = threading.Lock()


def _missing_youtube_fields(meta) -> list[str]:
    """Self-heal gap list: which grounding fields the stored metadata lacks.

    Old items predate fields we add later (e.g. `description`). The redo path
    does a cheap, metadata-only fetch when this is non-empty, so re-summarising
    an old item backfills whatever a newer feature needs. Add new fields here as
    they're introduced — that's all it takes for old items to self-heal.
    """
    if meta is None:
        return ["description"]
    checks = {"description": meta.description}
    if settings.youtube_comments_limit > 0:
        checks["comments"] = meta.comments_fetched_at
    return [k for k, v in checks.items() if v in (None, "")]


# ------------------------------------------------------------------
# on_complete callback — runs in the worker thread after a successful ingest
# ------------------------------------------------------------------


def persist_result(task_id: str, result) -> None:
    """Persist an IngestResult to the DB and mark the task completed."""
    with SessionFactory() as session:
        existing = KnowledgeItemRepository.get_by_source(
            session, result.source_type, result.source_id
        )

        item_data = {
            "source_type": result.source_type,
            "source_id": result.source_id,
            "title": result.title,
            "author": result.author,
            "published_at": result.published_at,
            "raw_content": result.raw_content,
            "summary": result.summary,
            "summary_length": result.summary_length,
            "tags": json.dumps(result.tags),
            "sections": json.dumps(result.sections),
            "llm_model": result.llm_model,
            "word_count": result.word_count,
            "status": "completed",
            "error_message": None,
        }

        if existing:
            # A re-ingest (refetch, or a retry with no stored transcript)
            # refreshes the content in place. The plugin emits tags=[] — keep
            # whatever tags the item already has rather than wiping them, and
            # make it fresh like a re-summarise does (ingested_at stays put).
            if not result.tags:
                item_data.pop("tags")
            item_data["surfaced_at"] = datetime.now(UTC)
            item_data["read_at"] = None
            for k, v in item_data.items():
                setattr(existing, k, v)
            item = existing
        else:
            item = KnowledgeItem(id=str(uuid.uuid4()), **item_data)
            session.add(item)
            session.flush()

        YouTubeMetadataRepository.upsert(session, item.id, result.source_metadata)
        if result.comments is not None:
            YouTubeCommentRepository.replace(session, item.id, result.comments)

        BackgroundTaskRepository.set_completed(
            session, task_id, {"knowledge_item_id": item.id}, knowledge_item_id=item.id
        )
        IngestCheckpointRepository.delete(session, result.source_type, result.source_id)
        item_id = item.id  # capture before commit expires the instance
        session.commit()
    Checkpoints(result.source_type).drop_audio(result.source_id)

    _record_ingest_usage(item_id, result)
    # Classify BEFORE embedding: the classifier is what writes real tags now
    # (the plugin emits tags=[]), and the item vector is built from
    # title+tags+summary. Embedding first would bake in empty tags permanently
    # (heal_missing_embeddings never revisits an item that already has a vector).
    _classify(item_id)
    _index_for_search(item_id)


def _record_ingest_usage(item_id: str, result) -> None:
    """Write the summarize (+ transcribe, if audio was used) llm_usage rows for a
    finished ingest. Visibility only; `usage.record` swallows its own errors."""
    from merlin.services import usage

    if (
        result.summarize_input_tokens is not None
        or result.summarize_output_tokens is not None
        or result.summarize_cost_usd is not None
    ):
        usage.record(
            surface="summarize",
            provider=usage.provider_for(result.llm_model),
            model=result.llm_model,
            input_tokens=result.summarize_input_tokens,
            output_tokens=result.summarize_output_tokens,
            cache_read_tokens=result.summarize_cache_read_tokens,
            cost_usd=result.summarize_cost_usd,
            knowledge_item_id=item_id,
        )
    if result.transcribe_audio_seconds:
        usage.record(
            surface="transcribe",
            provider="groq",
            model=result.transcribe_model,
            audio_seconds=result.transcribe_audio_seconds,
            knowledge_item_id=item_id,
        )


def _classify(item_id: str) -> None:
    """Best-effort topic + tag classification (see services.classify). Swallows
    its own errors so it can never fail an otherwise-successful ingest."""
    from merlin.services import classify

    classify.classify_and_persist(item_id)


def _index_for_search(item_id: str) -> None:
    """Best-effort: embed the item for semantic search after a successful ingest.

    Re-reads title/summary/tags from the DB (not the IngestResult) so it embeds
    with the tags the classifier just wrote — must run AFTER `_classify`.

    Inert under `NullEmbedder` (EMBEDDING_PROVIDER=none). A Jina failure is
    logged and swallowed — it must never fail an otherwise-successful ingest;
    the backfill script can pick the item up later.
    """
    try:
        from merlin.rag.embeddings import get_embedder, store_item_embedding

        if not get_embedder().enabled:
            return
        with SessionFactory() as session:
            item = KnowledgeItemRepository.get_by_id(session, item_id)
            if not item:
                return
            tags = _parse_json(item.tags, []) or []
            if store_item_embedding(
                session,
                item_id=item_id,
                title=item.title,
                summary=item.summary,
                tags=tags,
            ):
                session.commit()
    except Exception:
        logger.warning("Embedding index failed for item %s", item_id, exc_info=True)


# ------------------------------------------------------------------
# Public service API (called by the UI)
# ------------------------------------------------------------------


def submit_youtube(
    url: str,
    languages: list[str],
    force: bool = False,
) -> dict:
    """Validate and enqueue a YouTube ingest.

    Returns one of three dict shapes:

    * ``{"status": "started", "task_id": <id>}`` — a fresh ingest (or, with
      ``force=True``, a re-summarise) was queued; poll the task to track it.
    * ``{"status": "in_progress", "task_id": <id>}`` — the same video is
      already queued or ingesting (and ``force`` is False), so nothing new was
      queued; ``task_id`` is the existing task, to track instead.
    * ``{"status": "exists", "item_id": <id>, "title": <title>}`` — the video
      is already in the library with a stored transcript and ``force`` is False,
      so nothing was queued. The caller should confirm with the user before
      re-summarising (via ``resummarize`` / the resummarize endpoint).

    Pass ``force=True`` to skip the confirmation gate and re-summarise an
    already-ingested video in place (used by retry/digest, which always proceed).

    Raises ValueError if the plugin is unavailable or input is invalid.
    """
    plugin = registry.get("youtube")
    if not plugin:
        raise ValueError("YouTube plugin not registered")

    options = {"languages": languages or ["en", "fr"]}
    errors = plugin.validate_input(url, options)
    if errors:
        raise ValueError("; ".join(errors))

    video_id = VideoExtractor.extract_video_id(url)
    with _submit_lock:
        if video_id:
            with SessionFactory() as session:
                # Already queued or ingesting? A second task would redo the
                # whole ingest (audio transcription included) and then
                # overwrite the first one's item — hand back the running task.
                running_id = (
                    None if force else _inflight_youtube_task(session, video_id)
                )
                existing = KnowledgeItemRepository.get_by_source(
                    session, "youtube", video_id
                )
                existing_id = existing.id if existing and existing.raw_content else None
                existing_title = existing.title if existing else None
            if running_id:
                return {"status": "in_progress", "task_id": running_id}
            # Already ingested? Don't silently re-summarise — surface it so the
            # caller can ask the user first. With force=True (retry/digest, or
            # a confirmed redo) re-summarise from the stored transcript instead
            # of re-extracting.
            if existing_id:
                if not force:
                    return {
                        "status": "exists",
                        "item_id": existing_id,
                        "title": existing_title,
                    }
                return {
                    "status": "started",
                    "task_id": resummarize(existing_id, languages),
                }

        task_id = task_queue.submit_ingest(
            plugin=plugin,
            raw_input=url,
            options=options,
            on_complete=persist_result,
        )
    return {"status": "started", "task_id": task_id}


def _inflight_youtube_task(session, video_id: str) -> str | None:
    """Id of an unfinished YouTube ingest task for `video_id`, if any."""
    return inflight_youtube_tasks(session).get(video_id)


def inflight_youtube_tasks(session) -> dict[str, str]:
    """``{video_id: task_id}`` for every unfinished YouTube ingest.

    Matches on the video id parsed from each task's submitted URL, so
    ``youtu.be/X`` and ``watch?v=X&t=30`` are the same video. The oldest task
    wins when a video somehow has two.
    """
    out: dict[str, str] = {}
    for task in BackgroundTaskRepository.list_unfinished(session):
        if task.task_type != "ingest_youtube":
            continue
        raw = _parse_json(task.input_data, {}).get("raw_input")
        video_id = VideoExtractor.parse_video_id(raw) if raw else None
        if video_id and video_id not in out:
            out[video_id] = task.id
    return out


def resummarize(
    item_id: str,
    languages: list[str] | None = None,
    *,
    quiet: bool = False,
) -> str:
    """Re-summarise an existing item from its stored transcript (no network).

    Reuses the saved `raw_content` + YouTube metadata and only re-runs the
    summariser, then bumps `surfaced_at` and marks it unread so the refreshed
    item comes back at the top of "Newest" and in the Feed (`ingested_at`, the
    real added-on date, is left alone). `quiet=True` (the background comments
    heal) skips that bump: the item keeps its place and read state. Returns a
    task_id to poll, like `submit_youtube`.
    """

    def work(task_id: str, report) -> None:
        report(10, "Loading stored transcript…")
        with SessionFactory() as session:
            item = KnowledgeItemRepository.get_by_id(session, item_id)
            if not item:
                raise ValueError("Item not found")
            raw_text = item.raw_content
            title = item.title
            channel = item.author
            meta = item.youtube_metadata
            detected = (meta.detected_language if meta else "") or ""
            video_id = meta.video_id if meta else None
            description = (meta.description if meta else None) or ""
            comments = [
                comment_dict(c)
                for c in YouTubeCommentRepository.list_for_item(session, item_id)
            ]
            comment_count = meta.comment_count if meta else None
            missing = _missing_youtube_fields(meta)
            # Title is known up front here — surface it on the task row right away.
            BackgroundTaskRepository.set_title(session, task_id, title)
            session.commit()
        if not raw_text:
            raise ValueError("No stored transcript to re-summarise")

        # Self-heal: if the stored metadata is missing grounding fields a newer
        # feature needs (e.g. description), do ONE cheap metadata-only fetch —
        # no subtitle/audio re-download — and fill just the gaps. Degrade
        # gracefully: a failed fetch never blocks the re-summarise.
        healed: dict[str, str] = {}
        if "description" in missing and video_id:
            report(25, "Fetching missing video details…")
            try:
                url = f"https://www.youtube.com/watch?v={video_id}"
                info = VideoExtractor.extract_video_info(url) or {}
            except Exception as exc:  # pragma: no cover - network failure path
                logger.warning(
                    "Self-heal metadata fetch failed for %s: %s", video_id, exc
                )
                info = {}
            field_sources = {"description": info.get("description", "")}
            for field in missing:
                value = field_sources.get(field)
                if value:
                    healed[field] = value
            description = healed.get("description") or description
        # Comments are fetched once per item (stamped even when there are
        # none), so this only runs for items that predate them.
        fetched_comments = None
        if "comments" in missing and video_id:
            report(32, "Fetching top comments…")
            fetched_comments = try_fetch_top_comments(video_id)
            if fetched_comments is not None:
                comments = fetched_comments

        report(40, "Generating summary…")
        plugin = registry.get("youtube")
        if not plugin:
            raise ValueError("YouTube plugin not registered")
        # Default to the languages the user understands, seeded with the
        # video's own detected language so a re-summarise of a French video
        # reads in French rather than falling back to English.
        langs = languages or [
            lang for lang in (detected.split("-")[0].lower(), "en", "fr") if lang
        ]
        summary, sections, timestamps = plugin.resummarize(
            raw_text=raw_text,
            title=title,
            channel=channel,
            detected_language=detected,
            user_languages=langs,
            description=description,
            comments=comments,
            comment_count=comment_count,
        )
        summ_usage = getattr(plugin.summarizer, "last_usage", None) or {}
        summary_lang = plugin.pick_summary_language(detected, langs)

        report(90, "Saving to knowledge base…")
        with SessionFactory() as session:
            item = KnowledgeItemRepository.get_by_id(session, item_id)
            if not item:
                raise ValueError("Item not found")
            item.summary = summary
            item.summary_length = _SUMMARY_LENGTH
            item.sections = json.dumps(sections)
            item.llm_model = summ_usage.get("model") or tunables.get("ingest_model")
            item.status = "completed"
            item.error_message = None
            if not quiet:
                item.surfaced_at = datetime.now(UTC)  # bump to top of "Newest"
                item.read_at = None  # …and back into the Feed
            if item.youtube_metadata is not None:
                item.youtube_metadata.timestamps = json.dumps(timestamps)
                item.youtube_metadata.summary_language = summary_lang
                # Persist any fields filled by the self-heal fetch above.
                for field, value in healed.items():
                    setattr(item.youtube_metadata, field, value)
            if fetched_comments is not None:
                YouTubeCommentRepository.replace(session, item_id, fetched_comments)
            BackgroundTaskRepository.set_completed(
                session,
                task_id,
                {"knowledge_item_id": item_id},
                knowledge_item_id=item_id,
            )
            session.commit()

        if summ_usage:
            from merlin.services import usage

            summ_model = summ_usage.get("model") or tunables.get("ingest_model")
            usage.record(
                surface="summarize",
                provider=usage.provider_for(summ_model),
                model=summ_model,
                input_tokens=summ_usage.get("input_tokens"),
                output_tokens=summ_usage.get("output_tokens"),
                cache_read_tokens=summ_usage.get("cache_read_tokens"),
                cost_usd=summ_usage.get("cost_usd"),
                knowledge_item_id=item_id,
            )

        # Re-classify (refreshes topics; leaves user-assigned rows + existing
        # tags untouched) then re-embed. Re-summarise previously left a stale
        # vector — same classify-then-embed order as the fresh ingest path.
        _classify(item_id)
        _index_for_search(item_id)

    return task_queue.submit_callable(
        work,
        task_type="resummarize_youtube",
        input_data={"item_id": item_id},
    )


def retry(
    item_id: str,
    languages: list[str] | None = None,
) -> str:
    """Re-ingest an existing item by reconstructing its URL from the video id.

    Unlike the old API (which hardcoded ["en", "fr"]), the caller may pass the
    desired languages; they default to the item's detected language then
    English.

    When the transcript is already stored this re-summarises in place; only if
    it's missing do we fall back to a full re-ingest from YouTube.
    """
    with SessionFactory() as session:
        item = KnowledgeItemRepository.get_by_id(session, item_id)
        if not item or item.source_type != "youtube":
            raise ValueError("Item not found")
        has_transcript = bool(item.raw_content)
        meta = item.youtube_metadata
        video_id = meta.video_id if meta else None
        detected = (meta.detected_language or "").split("-")[0] if meta else None

    langs = languages or [lang for lang in (detected, "en") if lang]

    if has_transcript:
        return resummarize(item_id, langs)

    if not video_id:
        raise ValueError("No YouTube metadata found")
    url = f"https://www.youtube.com/watch?v={video_id}"
    # A retry always proceeds — force past the already-ingested confirmation
    # gate. (No transcript here anyway, so this hits the fresh-ingest path.)
    return submit_youtube(url, langs, force=True)["task_id"]


def refetch(
    item_id: str,
    languages: list[str] | None = None,
) -> str:
    """Re-ingest an item from YouTube: fresh transcript, then a fresh summary.

    Unlike `resummarize`/`retry`, this ignores the stored transcript — it's the
    fix for an item built from the wrong subtitle track (e.g. an AI-dub
    transcript instead of the original audio's). Runs the full plugin ingest;
    `persist_result` updates the existing row in place, so the id, tags,
    topics and read/saved state survive. Returns a task_id to poll.
    """
    with SessionFactory() as session:
        item = KnowledgeItemRepository.get_by_id(session, item_id)
        if not item or item.source_type != "youtube":
            raise ValueError("Item not found")
        meta = item.youtube_metadata
        video_id = meta.video_id if meta else item.source_id

    plugin = registry.get("youtube")
    if not plugin:
        raise ValueError("YouTube plugin not registered")
    # The stored detected_language may be the very thing being fixed, so don't
    # seed the summary languages from it — use the ingest defaults.
    return task_queue.submit_ingest(
        plugin=plugin,
        raw_input=f"https://www.youtube.com/watch?v={video_id}",
        # fresh: ignore steps saved by an earlier failed attempt.
        options={"languages": languages or ["en", "fr"], "fresh": True},
        on_complete=persist_result,
    )


# ------------------------------------------------------------------
# Task inspection
# ------------------------------------------------------------------


def _serialize_task(task) -> dict:
    return {
        "id": task.id,
        "task_type": task.task_type,
        "status": task.status,
        "progress": task.progress or 0,
        "message": task.message,
        "title": task.title,
        "source_input": _parse_json(task.input_data, {}).get("raw_input"),
        "error": task.error,
        "knowledge_item_id": task.knowledge_item_id,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "result_data": _parse_json(task.result_data, None),
    }


def recent_tasks(limit: int = 10) -> list[dict]:
    with SessionFactory() as session:
        return [
            _serialize_task(t)
            for t in BackgroundTaskRepository.list_recent(session, limit=limit)
        ]


def ingest_task_snapshot(
    ids: list[str] | tuple[str, ...] = (), recent: int = 50
) -> list[dict]:
    """Ingest-family tasks the shared progress stream reports on, oldest first.

    Every unfinished one, the `recent` newest (so a task that started and
    finished between two polls is still seen settling), and any of `ids` —
    the tasks a client is tracking, whatever their age.
    """
    with SessionFactory() as session:
        rows = {t.id: t for t in BackgroundTaskRepository.list_unfinished(session)}
        for t in BackgroundTaskRepository.list_recent(session, limit=recent):
            rows.setdefault(t.id, t)
        for t in BackgroundTaskRepository.get_many(session, list(ids)):
            rows.setdefault(t.id, t)
        tasks = sorted(
            (t for t in rows.values() if is_ingest_task(t.task_type)),
            key=lambda t: (t.created_at is None, t.created_at),
        )
        return [_serialize_task(t) for t in tasks]


def get_task(task_id: str) -> dict | None:
    with SessionFactory() as session:
        task = BackgroundTaskRepository.get(session, task_id)
        return _serialize_task(task) if task else None


def cancel_task(task_id: str) -> bool:
    """Request cancellation of an in-flight ingest/re-summarise task.

    Cooperative: a still-queued task is marked cancelled immediately; a running
    one stops at its next progress checkpoint (blocking work already in flight —
    e.g. an LLM call — finishes first). Returns False if the task is unknown or
    already in a terminal state (nothing to cancel).
    """
    return task_queue.cancel(task_id)


INTERRUPTED_ERROR = "Interrupted — server restarted"


def is_ingest_task(task_type: str | None) -> bool:
    """Ingest-family tasks (ingest/re-fetch, re-summarise) — not topic jobs."""
    return (task_type or "").startswith(("ingest_", "resummarize_"))


def fail_interrupted_tasks() -> int:
    """Settle tasks a previous process left queued/processing. Run at startup.

    The queue is in-process, so a restart drops every job it held while their
    rows stay unfinished forever — and the SPA, which re-attaches to unfinished
    ingests after a reload, would resurrect them as rows that never move.
    Ingests are marked failed (they land in Needs attention, where Retry
    re-runs them); anything else (topic jobs) is marked cancelled. Returns the
    number of tasks settled.
    """
    with SessionFactory() as session:
        tasks = BackgroundTaskRepository.list_unfinished(session)
        for task in tasks:
            if is_ingest_task(task.task_type):
                BackgroundTaskRepository.set_failed(session, task.id, INTERRUPTED_ERROR)
            else:
                BackgroundTaskRepository.set_cancelled(session, task.id)
        session.commit()
    return len(tasks)


def _parse_json(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default
