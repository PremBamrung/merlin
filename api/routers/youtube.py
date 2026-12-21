"""YouTube topic search — find videos to ingest (Add source dialog, ⌘K).

Calls exactly one `merlin.services.youtube_search` function and returns its
dict. A failed search (YouTube unreachable or refusing) is a 502
`upstream_error`, not bad input.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from merlin.services import youtube_search as yt_search

from ..errors import APIError
from ..schemas import YouTubeSearchResponse

router = APIRouter(prefix="/api", tags=["youtube"])


@router.get("/youtube/search", response_model=YouTubeSearchResponse)
def search_youtube(
    q: str = "",
    limit: int = Query(default=yt_search.DEFAULT_LIMIT, ge=1, le=yt_search.MAX_RESULTS),
    uploaded: yt_search.Uploaded = "any",
    duration: yt_search.Duration = "any",
    sort: yt_search.Sort = "relevance",
):
    try:
        return yt_search.search(
            q, limit=limit, uploaded=uploaded, duration=duration, sort=sort
        )
    except yt_search.YouTubeSearchError as e:
        raise APIError(502, "upstream_error", str(e)) from e
