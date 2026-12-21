"""Search YouTube by topic via yt-dlp — no API key.

One flat `extract_info` of YouTube's results page (no per-video page fetch):
about 1–2 s for a page of results, with id, title, channel, duration, view
count, live status and an *approximate* publish date. That date is worked back
from the page's "3 months ago", so it is only as fine as that text: an older
video is right to the year, no better.

Filters (upload date, length, sort) travel in the results URL's `sp` parameter,
YouTube's own undocumented encoding — see `_filter_param`. YouTube ignores a
value it doesn't know rather than failing, so if a filter stops having an
effect, look there first. There is no newest-first sort for that reason:
YouTube now ignores it (checked 2026-12-21); filter by upload date instead.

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

import base64
from datetime import UTC, datetime
import re
from typing import Literal
from urllib.parse import urlencode

import yt_dlp

from merlin.config import settings
from merlin.core.logging import logger
from merlin.core.rate_limit import MinIntervalRateLimiter

MAX_RESULTS = 20
# Extra results requested so filtering out Shorts/live still fills the page
# (most-viewed lists are heavy on Shorts).
_OVERFETCH = 10
_SHORT_SECONDS = 60
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SKIP_LIVE = {"is_live", "is_upcoming", "post_live"}

Uploaded = Literal["any", "week", "month", "year"]
Duration = Literal["any", "short", "medium", "long"]  # <4 min, 4–20, >20
Sort = Literal["relevance", "views"]

# YouTube's codes for each filter value (0 = leave the filter out).
_UPLOADED_CODES: dict[str, int] = {"any": 0, "week": 3, "month": 4, "year": 5}
_DURATION_CODES: dict[str, int] = {"any": 0, "short": 1, "long": 2, "medium": 3}
_SORT_CODES: dict[str, int] = {"relevance": 0, "views": 3}

_search_rate_limiter = MinIntervalRateLimiter(
    settings.youtube_search_min_interval, name="youtube-search"
)


class YouTubeSearchError(RuntimeError):
    """The search itself failed (network, YouTube refused, yt-dlp broke)."""


def _filter_param(uploaded: Uploaded, duration: Duration, sort: Sort) -> str:
    """The results URL's `sp` value: a small base64 protobuf message.

    Field 1 is the sort; field 2 holds the filters (1 = upload date, 2 = result
    type, 3 = duration). Every value is a varint under 128, so each field is two
    bytes. The type is always "video", which keeps channels and playlists out.
    """
    filters = b""
    for field, code in (
        (1, _UPLOADED_CODES[uploaded]),
        (2, 1),  # videos only
        (3, _DURATION_CODES[duration]),
    ):
        if code:
            filters += bytes([field << 3, code])
    message = bytes([2 << 3 | 2, len(filters)]) + filters
    if _SORT_CODES[sort]:
        message = bytes([1 << 3, _SORT_CODES[sort]]) + message
    return base64.b64encode(message).decode()


def search_videos(
    query: str,
    limit: int = 10,
    *,
    uploaded: Uploaded = "any",
    duration: Duration = "any",
    sort: Sort = "relevance",
) -> list[dict]:
    """Up to `limit` videos for `query`, in the order YouTube returns them.

    Each is ``{video_id, url, title, channel, duration, view_count,
    published_approx, thumbnail_url}``; `duration`, `view_count` and
    `published_approx` (YYYY-MM-DD, approximate) may be None. Raises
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
        "playlistend": limit + _OVERFETCH,
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
    }
    url = "https://www.youtube.com/results?" + urlencode(
        {"search_query": q, "sp": _filter_param(uploaded, duration, sort)}
    )
    _search_rate_limiter.wait()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw = ydl.extract_info(url, download=False)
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
    timestamp = entry.get("timestamp")
    return {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": entry.get("title") or "",
        "channel": entry.get("channel") or entry.get("uploader") or None,
        "duration": int(duration) if duration is not None else None,
        "view_count": entry.get("view_count"),
        "published_approx": (
            datetime.fromtimestamp(timestamp, UTC).date().isoformat()
            if timestamp is not None
            else None
        ),
        # Stable 320×180 still; the flat entry's thumbnail list varies in size.
        "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
    }
