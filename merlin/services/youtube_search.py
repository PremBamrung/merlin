"""YouTube topic search — find videos to ingest without leaving Merlin.

Used by the Add source dialog, the ⌘K "Search YouTube" action and the chat
agent's `search_youtube` tool. The search itself is the YouTube plugin's
`search_videos` (yt-dlp, no API key); this layer marks each result against the
library, so the UI can badge what you already have:

* ``item_id`` — the video is already in the library (same rule as
  `ingest.submit_youtube`'s "exists": the item has a stored transcript);
* ``task_id`` — it's already queued or ingesting.

Nothing is ingested here. Picking results goes through the normal
`ingest.submit_youtube`, one call per video, which re-checks both of these.
"""

from __future__ import annotations

from merlin.db.engine import SessionFactory
from merlin.db.models import KnowledgeItem
from merlin.knowledge_sources.plugins.youtube.search import (
    MAX_RESULTS,
    Duration,
    Sort,
    Uploaded,
    YouTubeSearchError,
    search_videos,
)
from merlin.services.ingest import inflight_youtube_tasks

DEFAULT_LIMIT = 10

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_RESULTS",
    "Duration",
    "Sort",
    "Uploaded",
    "YouTubeSearchError",
    "search",
]


def search(
    query: str,
    limit: int = DEFAULT_LIMIT,
    *,
    uploaded: Uploaded = "any",
    duration: Duration = "any",
    sort: Sort = "relevance",
) -> dict:
    """``{"query", "results": [video + item_id/task_id]}`` in YouTube's order.

    Raises YouTubeSearchError when YouTube can't be searched.
    """
    q = (query or "").strip()
    if not q:
        return {"query": q, "results": []}
    videos = search_videos(
        q,
        limit=max(1, min(limit, MAX_RESULTS)),
        uploaded=uploaded,
        duration=duration,
        sort=sort,
    )
    ids = [v["video_id"] for v in videos]
    with SessionFactory() as session:
        in_library = dict(
            session.query(KnowledgeItem.source_id, KnowledgeItem.id)
            .filter(
                KnowledgeItem.source_type == "youtube",
                KnowledgeItem.source_id.in_(ids),
                KnowledgeItem.raw_content.isnot(None),
            )
            .all()
        )
        running = inflight_youtube_tasks(session) if ids else {}
    results = [
        {
            **v,
            "item_id": in_library.get(v["video_id"]),
            "task_id": running.get(v["video_id"]),
        }
        for v in videos
    ]
    return {"query": q, "results": results}
