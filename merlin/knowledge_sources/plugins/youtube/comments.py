"""The YouTube watch page via yt-dlp: video metadata + top comments in ONE call.

No API key, same cookies as the audio path. `fetch_watch_page` is what an
ingest uses — one `extract_info` that returns the title, channel, date, views,
duration, description, subscriber count, the video's total comment count and
its top-level comments, so an ingest touches the watch page once instead of
pytube's player + channel-page scrape followed by a separate comments fetch.
`fetch_top_comments` is the comments-only view of the same call (Reader
refresh, re-summarise self-heal, the background comments heal).

YouTube's "Top comments" order is its own relevance ranking (a 2k-like comment
can sit above a 500k one), so the fetched page is re-sorted: pinned first, then
by likes. Top-level comments only — replies are skipped.

Rate limiting: watch-page calls have their own spacing
(YOUTUBE_COMMENTS_MIN_INTERVAL across all workers, plus a short sleep between
the HTTP calls inside one fetch) AND their own IP-block cooldown, tripped only
by a block on this call. They deliberately do NOT obey the subtitle cooldown:
YouTube rate-limits the transcript endpoint separately (the yt-dlp audio
fallback keeps working through a subtitle block), so a subtitle 429 used to
silently drop comments for every ingest in the next 30 min–2 h.
"""

from datetime import UTC, datetime
from pathlib import Path
import tempfile

import yt_dlp

from merlin.config import settings
from merlin.core.logging import logger
from merlin.core.rate_limit import MinIntervalRateLimiter
from merlin.knowledge_sources.plugins.youtube.cookies import ytdlp_cookie_copy
from merlin.knowledge_sources.plugins.youtube.extractors import _is_ip_block

_COOLDOWN_STATE_KEY = "youtube_comments_cooldown"


def _load_cooldown_state() -> dict | None:
    from merlin.db.engine import get_db
    from merlin.db.repositories.app_state import AppStateRepository

    with get_db() as session:
        return AppStateRepository.get(session, _COOLDOWN_STATE_KEY)


def _save_cooldown_state(state: dict) -> None:
    from merlin.db.engine import get_db
    from merlin.db.repositories.app_state import AppStateRepository

    with get_db() as session:
        AppStateRepository.set(session, _COOLDOWN_STATE_KEY, state)


# Spaces watch-page fetches across ingest workers / Reader refreshes / the
# comments heal, and pauses them all after a block (persisted in app_state, so
# a restart doesn't re-probe a blocked IP).
_comments_rate_limiter = MinIntervalRateLimiter(
    settings.youtube_comments_min_interval,
    name="youtube-comments",
    cooldown_seconds=settings.youtube_comments_cooldown,
    cooldown_max=settings.youtube_comments_cooldown_max,
    load_state=_load_cooldown_state,
    save_state=_save_cooldown_state,
)
# yt-dlp's own pause between the HTTP calls of one fetch (watch page, player,
# comment pages), so a single fetch isn't a burst either.
_SLEEP_BETWEEN_REQUESTS = 1.0


class CommentsUnavailable(Exception):
    """The watch page / comments couldn't be fetched (disabled, cooldown, error)."""


def _cooldown_skip_message() -> str:
    remaining = _comments_rate_limiter.cooldown_remaining()
    return (
        f"YouTube watch-page fetching paused (IP-block cooldown, "
        f"{remaining / 60:.1f} min left)"
    )


def comments_cooling_down() -> bool:
    """True while watch-page fetches are paused after an IP block."""
    return _comments_rate_limiter.in_cooldown()


def _normalize(raw: dict) -> dict | None:
    text = (raw.get("text") or "").strip()
    if not text:
        return None
    ts = raw.get("timestamp")
    return {
        "comment_id": raw.get("id"),
        "author": raw.get("author"),
        "text": text,
        "like_count": raw.get("like_count") or 0,
        "is_pinned": bool(raw.get("is_pinned")),
        "is_uploader": bool(raw.get("author_is_uploader")),
        # The creator ♥-ed it ("hearted by creator").
        "is_hearted": bool(raw.get("is_favorited")),
        # yt-dlp derives this from "2 years ago" — approximate by design.
        "posted_at": datetime.fromtimestamp(ts, UTC) if ts else None,
    }


def _rank_comments(raw_comments: list[dict] | None, limit: int) -> list[dict]:
    """Top-level comments only, pinned first then most-liked, capped."""
    comments = [
        c
        for raw in raw_comments or []
        if raw.get("parent", "root") == "root" and (c := _normalize(raw))
    ]
    comments.sort(key=lambda c: (not c["is_pinned"], -c["like_count"]))
    return comments[:limit]


def _thousands(n) -> str | None:
    return f"{n:,}" if isinstance(n, int) else None


def _duration(seconds) -> str | None:
    if not isinstance(seconds, (int, float)):
        return None
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02}:{minutes:02}:{secs:02}"


def _date(upload_date) -> str:
    """yt-dlp's "YYYYMMDD" → the plugin's "DD/MM/YYYY" ("" when unknown)."""
    try:
        return datetime.strptime(upload_date, "%Y%m%d").strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return ""


def _video_info(raw: dict) -> dict:
    """yt-dlp's info dict in the shape `VideoExtractor.extract_video_info`
    returns (the plugin reads these keys), plus `comment_count`.

    The channel's video count isn't on the watch page; it's left out on purpose
    (pytube got it by paging through the channel's whole upload list)."""
    return {
        "title": raw.get("title") or "",
        "channel": raw.get("channel") or raw.get("uploader") or "",
        "date": _date(raw.get("upload_date")),
        "views": _thousands(raw.get("view_count")) or "",
        "duration": _duration(raw.get("duration")),
        "subscribers": _thousands(raw.get("channel_follower_count")) or "N/A",
        "videos": None,
        "description": raw.get("description") or "",
        "comment_count": raw.get("comment_count")
        if isinstance(raw.get("comment_count"), int)
        else None,
    }


def fetch_watch_page(video_id: str, comments_limit: int | None = None) -> dict:
    """One yt-dlp call: `{"info": {...}, "comments": [...] | None}`.

    `comments_limit` defaults to YOUTUBE_COMMENTS_LIMIT; 0 skips comments
    (`comments` is then None). `comments` is also None when the metadata came
    back but the comment pages failed — the caller keeps the metadata and treats
    comments as "not fetched". An empty list means the video genuinely has none.

    Raises CommentsUnavailable when cooled down after an IP block or when the
    watch page itself can't be read.
    """
    limit = (
        settings.youtube_comments_limit if comments_limit is None else comments_limit
    )
    if _comments_rate_limiter.in_cooldown():
        raise CommentsUnavailable(_cooldown_skip_message())
    _comments_rate_limiter.wait()
    # Another worker may have hit a block while we waited for our slot.
    if _comments_rate_limiter.in_cooldown():
        raise CommentsUnavailable(_cooldown_skip_message())

    url = f"https://www.youtube.com/watch?v={video_id}"
    with tempfile.TemporaryDirectory(prefix="merlin_comments_") as tmp:
        opts = {
            "skip_download": True,
            "getcomments": limit > 0,
            "quiet": True,
            "noprogress": True,
            "sleep_interval_requests": _SLEEP_BETWEEN_REQUESTS,
            "extractor_args": {
                "youtube": {
                    "comment_sort": ["top"],
                    # max-comments, max-parents, max-replies → top-level only
                    "max_comments": [str(limit), str(limit), "0"],
                }
            },
        }
        cookie_copy = ytdlp_cookie_copy(tmp)
        if cookie_copy:
            opts["cookiefile"] = cookie_copy
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                # process=False: no format selection (we download nothing), and
                # the comment pages stay a deferred `__post_extractor` — run
                # below, AFTER reading the page's total `comment_count`, which
                # yt-dlp would otherwise overwrite with the number it fetched.
                raw = ydl.extract_info(url, download=False, process=False) or {}
                info = _video_info(raw)
                comments = None
                if limit > 0:
                    comments = _run_comments(raw, video_id)
        except CommentsUnavailable:
            raise
        except Exception as e:
            _maybe_trip(e, video_id)
            raise CommentsUnavailable(f"Couldn't fetch the watch page: {e}") from e
        finally:
            if cookie_copy:
                Path(cookie_copy).unlink(missing_ok=True)

    # A clean fetch means the IP is healthy again — lift any cooldown.
    if comments is not None or limit <= 0:
        _comments_rate_limiter.clear_cooldown()
    if comments is not None:
        comments = _rank_comments(comments, limit)
        logger.info(f"Fetched {len(comments)} top comments for {video_id}")
    return {"info": info, "comments": comments}


def _run_comments(raw: dict, video_id: str) -> list[dict] | None:
    """Run yt-dlp's deferred comment extraction. None = it failed (metadata is
    still good); a block on the comment pages trips the cooldown."""
    post = raw.pop("__post_extractor", None)
    if post is None:  # an older/newer yt-dlp that resolved comments eagerly
        return raw.get("comments") or []
    try:
        return (post() or {}).get("comments") or []
    except Exception as e:
        _maybe_trip(e, video_id)
        logger.warning(f"Comments failed for {video_id} (metadata kept): {e}")
        return None


def _maybe_trip(error: Exception, video_id: str) -> None:
    if _is_ip_block(str(error)):
        cooldown = _comments_rate_limiter.trip_cooldown()
        logger.warning(
            f"YouTube blocked the watch-page fetch for {video_id}; pausing "
            f"watch-page/comment requests for {cooldown / 60:.0f} min"
        )


def fetch_top_comments(video_id: str, limit: int | None = None) -> list[dict]:
    """The video's top-level comments, pinned first then most-liked.

    Raises CommentsUnavailable when fetching is disabled
    (YOUTUBE_COMMENTS_LIMIT=0), cooled down after an IP block, or fails.
    An empty list means the video genuinely has no comments (or they're off).
    """
    limit = settings.youtube_comments_limit if limit is None else limit
    if limit <= 0:
        raise CommentsUnavailable("Comment fetching is off (YOUTUBE_COMMENTS_LIMIT=0)")
    comments = fetch_watch_page(video_id, comments_limit=limit)["comments"]
    if comments is None:
        raise CommentsUnavailable("Couldn't fetch comments (see the log)")
    return comments


def try_fetch_top_comments(video_id: str) -> list[dict] | None:
    """Best-effort `fetch_top_comments` for the ingest path: None when nothing
    was fetched (off / cooled down / failed), so the caller can tell "not
    fetched" from "fetched, none" and a comment failure never fails an ingest."""
    try:
        return fetch_top_comments(video_id)
    except CommentsUnavailable as e:
        logger.warning(f"Skipping comments for {video_id}: {e}")
        return None
