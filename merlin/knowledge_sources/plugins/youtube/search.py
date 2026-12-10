"""Search YouTube by topic via yt-dlp's `ytsearchN:` — no API key.

One flat `extract_info` (no per-video page fetch): about 1.5–2 s for a page of
results, with id, title, channel, duration, view count and live status — but no
upload date (flat search entries don't carry it).

Results that can't make a useful summary are dropped here, before the caller
sees them: live and upcoming streams (no transcript yet) and Shorts (under a
minute, or a /shorts/ URL). Since that can thin a page out, a few extra results
are requested and the list is cut back to `limit` afterwards.

Rate limiting: searches get their own light spacing (YOUTUBE_SEARCH_MIN_INTERVAL)
and no cooldown. YouTube serves search from the results page, not the
transcript or watch-page endpoints whose blocks the other limiters track, and a
search is always interactive — a failure is reported straight back to the user.
"""

from __future__ import annotations

import re

import yt_dlp

from merlin.config import settings
from merlin.core.logging import logger
from merlin.core.rate_limit import MinIntervalRateLimiter

MAX_RESULTS = 20
# Extra results requested so filtering out Shorts/live still fills the page.
_OVERFETCH = 5
_SHORT_SECONDS = 60
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SKIP_LIVE = {"is_live", "is_upcoming", "post_live"}

_search_rate_limiter = MinIntervalRateLimiter(
    settings.youtube_search_min_interval, name="youtube-search"
)


class YouTubeSearchError(RuntimeError):
    """The search itself failed (network, YouTube refused, yt-dlp broke)."""


def search_videos(query: str, limit: int = 10) -> list[dict]:
    """Up to `limit` videos for `query`, in YouTube's relevance order.

    Each is ``{video_id, url, title, channel, duration, view_count,
    thumbnail_url}``; `duration` and `view_count` may be None. Raises
    YouTubeSearchError when the search fails.
    """
    q = (query or "").strip()
    if not q:
        return []
    limit = max(1, min(limit, MAX_RESULTS))
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
    }
    _search_rate_limiter.wait()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw = ydl.extract_info(f"ytsearch{limit + _OVERFETCH}:{q}", download=False)
    except Exception as e:
        logger.warning(f"YouTube search failed for {q!r}: {e}")
        raise YouTubeSearchError(f"YouTube search failed: {e}") from e

    results: list[dict] = []
    for entry in (raw or {}).get("entries") or []:
        video = _to_result(entry)
        if video is not None:
            results.append(video)
        if len(results) >= limit:
            break
    return results


def _to_result(entry: dict | None) -> dict | None:
    """One flat search entry → a result dict, or None if it should be skipped."""
    if not isinstance(entry, dict):
        return None
    video_id = entry.get("id") or ""
    if not _VIDEO_ID.match(video_id):
        return None  # a channel or playlist row, not a video
    if entry.get("live_status") in _SKIP_LIVE:
        return None
    duration = entry.get("duration")
    if "/shorts/" in (entry.get("url") or ""):
        return None
    if duration is not None and duration < _SHORT_SECONDS:
        return None
    return {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": entry.get("title") or "",
        "channel": entry.get("channel") or entry.get("uploader") or None,
        "duration": int(duration) if duration is not None else None,
        "view_count": entry.get("view_count"),
        # Stable 320×180 still; the flat entry's thumbnail list varies in size.
        "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
    }
