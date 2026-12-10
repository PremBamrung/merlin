"""Top YouTube comments — read the stored set, or re-fetch it on demand.

Comments are fetched best-effort at ingest (and self-healed for older items on
re-summarise — see `services.ingest`). This module serves the Reader's
Comments tab and the chat tools: `list_comments` reads what's stored,
`refresh_comments` replaces it with a fresh fetch (synchronous — a top-level
page is one ~3-5 s yt-dlp call, not worth a background task).

`heal_missing_comments` is the background backfill for recent items whose
comments couldn't be fetched at ingest (watch-page cooldown, a failed call):
fetch them, then quietly re-summarise so the summary gets its "What Viewers
Say" section. Items that predate comments are never touched.
"""

from datetime import UTC

from sqlalchemy import func

from merlin.config import settings
from merlin.core.logging import logger
from merlin.db.engine import SessionFactory
from merlin.db.models import KnowledgeItem, YouTubeMetadata
from merlin.db.repositories.app_state import AppStateRepository
from merlin.db.repositories.knowledge import (
    KnowledgeItemRepository,
    YouTubeCommentRepository,
)
from merlin.knowledge_sources.plugins.youtube.comments import (
    CommentsUnavailable,
    comments_cooling_down,
    fetch_watch_page,
)

# app_state key: {item_id: failed heal attempts}. An item is given up on after
# _HEAL_MAX_ATTEMPTS (a deleted/private video would otherwise take a slot in
# every pass forever).
_HEAL_FAILURES_KEY = "comments_heal_failures"
_HEAL_MAX_ATTEMPTS = 3


def comment_dict(c) -> dict:
    """A stored comment row as a plain dict (the shape the fetcher returns)."""
    return {
        "comment_id": c.comment_id,
        "author": c.author,
        "text": c.text,
        "like_count": c.like_count or 0,
        "is_pinned": bool(c.is_pinned),
        "is_uploader": bool(c.is_uploader),
        "is_hearted": bool(c.is_hearted),
        "posted_at": c.posted_at,
    }


def _iso(dt) -> str | None:
    """ISO string with an explicit UTC offset — SQLite hands back naive
    datetimes, which the browser would otherwise read as local time."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def _serialize(c) -> dict:
    d = comment_dict(c)
    d["posted_at"] = _iso(c.posted_at)
    return d


def list_comments(item_id: str, limit: int | None = None) -> dict | None:
    """The item's stored top comments, best first; None if the item is missing.

    `fetched_at` is null when they were never fetched; `enabled` is False when
    YOUTUBE_COMMENTS_LIMIT=0 (so the UI can say why there are none).
    """
    with SessionFactory() as session:
        item = KnowledgeItemRepository.get_by_id(session, item_id)
        if item is None:
            return None
        meta = item.youtube_metadata
        fetched = meta.comments_fetched_at if meta else None
        rows = YouTubeCommentRepository.list_for_item(session, item_id)
        if limit is not None:
            rows = rows[: max(limit, 0)]
        return {
            "item_id": item.id,
            "title": item.title,
            "source_type": item.source_type,
            "enabled": settings.youtube_comments_limit > 0,
            "fetched_at": _iso(fetched),
            "comments": [_serialize(c) for c in rows],
        }


def refresh_comments(item_id: str) -> dict | None:
    """Re-fetch the item's top comments from YouTube and replace the stored set.

    Returns the new `list_comments` payload; None if the item is missing.
    Raises ValueError for a non-YouTube item, or when the fetch is off, paused
    by an IP-block cooldown, or fails — the stored set is then left untouched.
    """
    with SessionFactory() as session:
        item = KnowledgeItemRepository.get_by_id(session, item_id)
        if item is None:
            return None
        if item.source_type != "youtube" or item.youtube_metadata is None:
            raise ValueError("Comments are only available for YouTube videos.")
        video_id = item.youtube_metadata.video_id

    if settings.youtube_comments_limit <= 0:
        raise ValueError("Comment fetching is off (YOUTUBE_COMMENTS_LIMIT=0)")
    try:
        page = fetch_watch_page(video_id)
    except CommentsUnavailable as e:
        raise ValueError(str(e)) from e
    if page["comments"] is None:
        raise ValueError("Couldn't fetch comments (see the log)")

    _store(item_id, page["comments"], page["info"].get("comment_count"))
    return list_comments(item_id)


def _store(item_id: str, comments: list[dict], comment_count: int | None) -> None:
    """Replace the stored set (stamps comments_fetched_at) + the video's total."""
    with SessionFactory() as session:
        YouTubeCommentRepository.replace(session, item_id, comments)
        meta = session.get(YouTubeMetadata, item_id)
        if meta is not None and comment_count is not None:
            meta.comment_count = comment_count
        session.commit()


# --------------------------------------------------------------------------- #
# Background heal
# --------------------------------------------------------------------------- #


def heal_candidates() -> list[dict]:
    """Completed YouTube items, newest first, whose comments were never fetched
    and that were ingested after comments existed (the earliest stored
    `comments_fetched_at` — so the pre-comments backlog is left alone, and a
    DB that has never fetched any comments heals nothing)."""
    with SessionFactory() as session:
        cutoff = session.query(func.min(YouTubeMetadata.comments_fetched_at)).scalar()
        if cutoff is None:
            return []
        rows = (
            session.query(KnowledgeItem.id, YouTubeMetadata.video_id)
            .join(
                YouTubeMetadata, YouTubeMetadata.knowledge_item_id == KnowledgeItem.id
            )
            .filter(
                KnowledgeItem.source_type == "youtube",
                KnowledgeItem.status == "completed",
                KnowledgeItem.raw_content.isnot(None),
                YouTubeMetadata.comments_fetched_at.is_(None),
                KnowledgeItem.ingested_at >= cutoff,
            )
            .order_by(KnowledgeItem.ingested_at.desc())
            .all()
        )
        return [{"item_id": r[0], "video_id": r[1]} for r in rows]


def _summary_languages(item_id: str) -> list[str] | None:
    """The item's stored summary language as a code list for `resummarize`, so
    a heal keeps the language the user got at ingest (resummarize's default
    would follow the video's own language instead)."""
    from merlin.knowledge_sources.plugins.youtube.plugin import LANGUAGE_MAP

    with SessionFactory() as session:
        meta = session.get(YouTubeMetadata, item_id)
        name = meta.summary_language if meta else None
    code = next((c for c, n in LANGUAGE_MAP.items() if n == name), None)
    return [code] if code else None


def heal_missing_comments(max_items: int | None = None) -> dict:
    """One heal pass. Returns counts: `checked`, `fetched` (comments stored),
    `resummarized` (re-summarise tasks submitted), `failed`, `cooling_down`.

    Per item: fetch failed → counted against it (given up after 3); fetched
    but the video has none → stamped, nothing else; fetched with comments →
    stored, then a quiet re-summarise (keeps the item's place and read state).
    Stops the pass as soon as the watch-page cooldown is active.
    """
    from merlin.services import ingest

    result = {
        "checked": 0,
        "fetched": 0,
        "resummarized": 0,
        "failed": 0,
        "cooling_down": False,
    }
    if settings.youtube_comments_limit <= 0:
        return result
    limit = settings.comments_heal_max_per_run if max_items is None else max_items
    with SessionFactory() as session:
        failures: dict = AppStateRepository.get(session, _HEAL_FAILURES_KEY) or {}
    todo = [
        c
        for c in heal_candidates()
        if failures.get(c["item_id"], 0) < _HEAL_MAX_ATTEMPTS
    ][: max(limit, 0)]

    for cand in todo:
        if comments_cooling_down():
            result["cooling_down"] = True
            break
        item_id = cand["item_id"]
        result["checked"] += 1
        try:
            page = fetch_watch_page(cand["video_id"])
            comments = page["comments"]
        except CommentsUnavailable as e:
            logger.warning(f"Comments heal: fetch failed for {item_id}: {e}")
            comments = None
        if comments is None:
            failures[item_id] = failures.get(item_id, 0) + 1
            result["failed"] += 1
            continue
        _store(item_id, comments, page["info"].get("comment_count"))
        failures.pop(item_id, None)
        result["fetched"] += 1
        if comments:
            ingest.resummarize(item_id, _summary_languages(item_id), quiet=True)
            result["resummarized"] += 1

    with SessionFactory() as session:
        AppStateRepository.set(session, _HEAL_FAILURES_KEY, failures)
        session.commit()
    if result["checked"]:
        logger.info(f"Comments heal: {result}")
    return result
