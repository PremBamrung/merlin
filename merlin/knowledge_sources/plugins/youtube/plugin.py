"""
YouTubePlugin — knowledge source plugin for YouTube videos.

Wraps the existing extraction/summarisation pipeline and returns
a normalised IngestResult that the generic API layer can persist.
"""

from datetime import datetime
import json
import re
from typing import Optional

from merlin.core import tunables
from merlin.core.logging import logger
from merlin.knowledge_sources.base import (
    IngestRequest,
    IngestResult,
    KnowledgeSourcePlugin,
)
from merlin.knowledge_sources.plugins.youtube.audio_transcriber import AudioTranscriber
from merlin.knowledge_sources.plugins.youtube.comments import (
    CommentsUnavailable,
    fetch_watch_page,
)
from merlin.knowledge_sources.plugins.youtube.extractors import (
    SubtitleExtractor,
    SubtitlesUnavailable,
    VideoExtractor,
)
from merlin.knowledge_sources.plugins.youtube.summarizer import VideoSummarizer


def _fallback_reason(e: SubtitlesUnavailable) -> str:
    """Why we're transcribing audio — the start of the progress message."""
    if e.kind == "cooldown":
        return f"YouTube is blocking subtitles (paused, {e.detail})"
    if e.kind == "blocked":
        return "YouTube blocked the subtitle request"
    if e.kind == "none":
        return "This video has no subtitles"
    if e.detail:
        return f"Couldn't fetch subtitles ({e.detail})"
    return "Couldn't fetch subtitles"


def _fallback_failure(e: SubtitlesUnavailable) -> str:
    """Short why-no-subtitles — prefixes the fallback's steps and its error."""
    if e.kind in ("cooldown", "blocked"):
        return "Subtitles blocked by YouTube"
    if e.kind == "none":
        return "No subtitles on this video"
    return "Couldn't fetch subtitles"


# Language code → full name mapping (used for summary language selection)
LANGUAGE_MAP = {
    "en": "english",
    "fr": "french",
    "de": "german",
    "es": "spanish",
    "it": "italian",
    "pt": "portuguese",
    "ru": "russian",
    "ja": "japanese",
    "ko": "korean",
    "zh": "chinese",
    "ar": "arabic",
    "hi": "hindi",
    "nl": "dutch",
    "pl": "polish",
    "tr": "turkish",
    "sv": "swedish",
    "da": "danish",
    "no": "norwegian",
    "fi": "finnish",
    "cs": "czech",
    "hu": "hungarian",
    "ro": "romanian",
    "el": "greek",
    "he": "hebrew",
    "th": "thai",
    "vi": "vietnamese",
    "id": "indonesian",
    "ms": "malay",
    "uk": "ukrainian",
    "ca": "catalan",
    "bg": "bulgarian",
    "hr": "croatian",
    "sk": "slovak",
    "sl": "slovenian",
    "sr": "serbian",
    "et": "estonian",
    "lv": "latvian",
    "lt": "lithuanian",
}

# Reverse of LANGUAGE_MAP (full English name → ISO code) for normalising
# Whisper's detected-language field, which Groq returns as a full name
# (e.g. "french") rather than a code.
_LANGUAGE_NAME_TO_CODE = {name: code for code, name in LANGUAGE_MAP.items()}


def _normalize_language(value: Optional[str]) -> Optional[str]:
    """Normalise a Whisper-detected language to a 2-letter ISO code.

    Accepts a full English name ("french"), an ISO code ("fr"/"fr-FR"), or None.
    Returns a known 2-letter code, or None if it can't be mapped (caller defaults).
    """
    if not value:
        return None
    v = value.strip().lower()
    if v in _LANGUAGE_NAME_TO_CODE:
        return _LANGUAGE_NAME_TO_CODE[v]
    base = v.split("-")[0].split("_")[0]
    if base in LANGUAGE_MAP:
        return base
    return None


def _comments_to_json(comments: list[dict]) -> list[dict]:
    """Comments with `posted_at` as text (JSON has no datetimes)."""
    return [
        {**c, "posted_at": c["posted_at"].isoformat() if c.get("posted_at") else None}
        for c in comments
    ]


def _comments_from_json(comments: list[dict]) -> list[dict]:
    return [
        {
            **c,
            "posted_at": datetime.fromisoformat(c["posted_at"])
            if c.get("posted_at")
            else None,
        }
        for c in comments
    ]


_YT_REGEX = re.compile(
    r"(?:youtube\.com/(?:[^/\n\s]+/\S+/|(?:v|e(?:mbed)?)/"
    r"|\S*?[?&]v=)|youtu\.be/)([a-zA-Z0-9_-]{11})"
)


class YouTubePlugin(KnowledgeSourcePlugin):
    source_type = "youtube"
    display_name = "YouTube Video"
    input_schema = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "title": "YouTube URL"},
            "languages": {
                "type": "array",
                "items": {"type": "string"},
                "title": "Preferred languages",
                "default": ["en", "fr"],
            },
        },
        "required": ["url"],
    }

    def __init__(self):
        self._video_extractor = VideoExtractor()
        self._subtitle_extractor = SubtitleExtractor()
        self._summarizer: Optional[VideoSummarizer] = None

    @property
    def summarizer(self) -> VideoSummarizer:
        if self._summarizer is None:
            self._summarizer = VideoSummarizer()
        return self._summarizer

    # ------------------------------------------------------------------
    # KnowledgeSourcePlugin interface
    # ------------------------------------------------------------------

    def can_handle(self, raw_input: str) -> bool:
        return bool(_YT_REGEX.search(raw_input))

    def validate_input(self, raw_input: str, options: dict) -> list[str]:
        errors = []
        if not self.can_handle(raw_input):
            errors.append("Not a valid YouTube URL")
        return errors

    def ingest(self, request: IngestRequest) -> IngestResult:
        url = request.raw_input
        user_languages: list[str] = request.options.get("languages", ["en", "fr"])

        request.report(5, "Extracting video ID…")
        video_id = self._video_extractor.extract_video_id(url)
        if not video_id:
            raise ValueError(f"Could not extract video ID from: {url}")

        # A re-fetch wants everything new, not what a failed attempt left behind.
        if request.options.get("fresh") and request.checkpoints:
            request.checkpoints.clear(video_id)

        request.report(10, "Fetching video details and top comments…")
        video_info, comments = self._get_watch_page(request, url, video_id)
        video_info["video_id"] = video_id
        request.set_title(video_info.get("title", ""))

        # The transcript comes last: its endpoint is the one YouTube rate-limits
        # hardest, and it can't take the metadata/comments down with it any more.
        transcript = self._get_transcript(request, video_id, video_info, user_languages)
        raw_text = transcript["raw_text"]
        detected_language = transcript["detected_language"]
        transcribe_audio_seconds = transcript["audio_seconds"]

        request.report(50, "Generating summary…")
        summary_lang = self.pick_summary_language(detected_language, user_languages)
        summary, sections, timestamps = self.summarizer.summarize(
            subtitles=raw_text,
            title=video_info["title"],
            channel=video_info["channel"],
            lang=summary_lang,
            description=video_info.get("description", ""),
            comments=comments,
            comment_count=video_info.get("comment_count"),
        )
        # Token counts + provider-reported cost from the call just made.
        summ_usage = self.summarizer.last_usage or {}

        request.report(90, "Saving to knowledge base…")

        # Build thumbnail URL (no network call needed)
        thumbnail_url = f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"

        # Parse publish date
        published_at = None
        try:
            published_at = datetime.strptime(video_info["date"], "%d/%m/%Y")
        except Exception:
            pass

        # Parse views integer
        views = None
        try:
            views = int(video_info["views"].replace(",", "").replace(" views", ""))
        except Exception:
            pass

        return IngestResult(
            source_type="youtube",
            source_id=video_id,
            title=video_info["title"],
            author=video_info.get("channel"),
            published_at=published_at,
            raw_content=raw_text,
            summary=summary,
            tags=[],
            sections=sections,
            word_count=len(raw_text.split()),
            # Prefer the resolved model from the response (e.g.
            # deepseek/deepseek-v4-flash) so the pricing map can price it; our
            # configured id is an unpriceable @preset/… .
            llm_model=summ_usage.get("model") or tunables.get("ingest_model"),
            summarize_input_tokens=summ_usage.get("input_tokens"),
            summarize_output_tokens=summ_usage.get("output_tokens"),
            summarize_cache_read_tokens=summ_usage.get("cache_read_tokens"),
            summarize_cost_usd=summ_usage.get("cost_usd"),
            transcribe_audio_seconds=transcribe_audio_seconds,
            transcribe_model="whisper-large-v3-turbo"
            if transcribe_audio_seconds
            else None,
            source_metadata={
                "video_id": video_id,
                "channel": video_info.get("channel"),
                "views": views,
                "duration": video_info.get("duration"),
                "subscribers": video_info.get("subscribers"),
                "videos_count": video_info.get("videos"),
                "timestamps": json.dumps(timestamps),
                "detected_language": detected_language,
                "transcript_language": transcript["transcript_language"],
                "transcript_source": transcript["transcript_source"],
                "summary_language": summary_lang,
                "thumbnail_url": thumbnail_url,
                "description": video_info.get("description", ""),
                "comment_count": video_info.get("comment_count"),
            },
            comments=comments,
        )

    def resummarize(
        self,
        raw_text: str,
        title: str,
        channel: str | None,
        detected_language: str,
        user_languages: list[str],
        description: str | None = None,
        comments: list[dict] | None = None,
        comment_count: int | None = None,
    ) -> tuple[str, dict, dict]:
        """Re-summarise an already-ingested video from its stored transcript.

        No subtitle/audio re-download — the transcript is already persisted, so
        this only re-runs the summariser (e.g. to pick up a new prompt or
        language). `description` is the (possibly self-healed) video description
        the caller wants to ground the summary with; `comments` the stored top
        comments (adds the "What Viewers Say" section). Returns
        (summary, sections, timestamps).
        """
        summary_lang = self.pick_summary_language(
            detected_language or "", user_languages
        )
        return self.summarizer.summarize(
            subtitles=raw_text,
            title=title,
            channel=channel or "",
            lang=summary_lang,
            description=description,
            comments=comments,
            comment_count=comment_count,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_watch_page(
        self, request: IngestRequest, url: str, video_id: str
    ) -> tuple[dict, list[dict] | None]:
        """`_fetch_watch_page`, or what an earlier failed attempt saved of it."""
        saved = request.load_step(video_id, "watch_page")
        if saved:
            logger.info(f"Reusing saved metadata and comments for {video_id}")
            return saved["info"], _comments_from_json(saved["comments"])
        info, comments = self._fetch_watch_page(url, video_id)
        # Without its comments the page is worth fetching again on a retry.
        if comments is not None:
            request.save_step(
                video_id,
                "watch_page",
                {"info": info, "comments": _comments_to_json(comments)},
            )
        return info, comments

    def _get_transcript(
        self,
        request: IngestRequest,
        video_id: str,
        video_info: dict,
        user_languages: list[str],
    ) -> dict:
        """The transcript and what is known about it, saved for a retry.

        Keys: raw_text, detected_language, transcript_language,
        transcript_source, audio_seconds (None unless Groq transcribed it).
        """
        saved = request.load_step(video_id, "transcript")
        # The languages can decide which subtitle track is picked.
        if saved and saved["languages"] == user_languages:
            logger.info(f"Reusing saved transcript for {video_id}")
            request.report(45, "Reusing saved transcript…")
            return saved["transcript"]
        transcript = self._fetch_transcript(
            request, video_id, video_info, user_languages
        )
        if (
            request.save_step(
                video_id,
                "transcript",
                {"languages": user_languages, "transcript": transcript},
            )
            and request.checkpoints
        ):
            request.checkpoints.drop_audio(video_id)
        return transcript

    def _fetch_transcript(
        self,
        request: IngestRequest,
        video_id: str,
        video_info: dict,
        user_languages: list[str],
    ) -> dict:
        """Subtitles from YouTube, else the audio through Whisper."""
        request.report(25, "Extracting subtitles…")
        # Title + the start of the description: which language the video is
        # presented in, used to tell the original audio from an AI dub.
        hint_text = (
            f"{video_info.get('title', '')}\n"
            f"{(video_info.get('description') or '')[:500]}"
        )
        unavailable: SubtitlesUnavailable | None = None
        try:
            subtitle_result = self._subtitle_extractor.extract_subtitles(
                video_id,
                user_languages + ["en", "fr", "de"],
                hint_text=hint_text,
            )
        except SubtitlesUnavailable as e:
            subtitle_result, unavailable = None, e

        # Audio seconds billed by Groq — only set when the transcription
        # fallback runs (subtitles are free); drives the transcribe cost row.
        transcribe_audio_seconds: float | None = None
        if subtitle_result:
            subtitles = subtitle_result["subtitles"]
            detected_language = subtitle_result["language_code"]
            transcript_language = subtitle_result.get("transcript_language")
            transcript_source = subtitle_result.get("transcript_source")
            raw_text = self._subtitle_extractor.extract_text(subtitles)
        else:
            unavailable = unavailable or SubtitlesUnavailable("none")
            reason = _fallback_reason(unavailable)
            request.report(35, f"{reason} — transcribing the audio instead…")
            logger.warning(
                f"No subtitles for {video_id} ({unavailable}), falling back to "
                f"audio transcription"
            )
            # Keep the reason on screen through the fallback's own steps.
            why = _fallback_failure(unavailable)

            def fallback_report(percent: int, message: str) -> None:
                request.report(percent, f"{why} · {message}")

            # Keep the audio until its transcript is saved: a retry after a
            # Groq failure then doesn't download it again.
            audio_path = (
                request.checkpoints.audio_path(video_id)
                if request.checkpoints
                else None
            )
            keep = {"keep_audio": audio_path} if audio_path else {}
            success, fallback_subtitles, error_msg, audio_language = (
                AudioTranscriber.transcribe_video(
                    video_id, report=fallback_report, **keep
                )
            )
            if not success or not fallback_subtitles:
                raise ValueError(f"{why}, and the audio fallback failed: {error_msg}")
            subtitles = fallback_subtitles
            # Whisper auto-detects the spoken language — use it instead of
            # assuming English, so a French video summarises as French.
            detected_language = _normalize_language(audio_language) or "en"
            transcript_language = detected_language
            transcript_source = "audio"
            raw_text = self._subtitle_extractor.extract_text(subtitles)
            # Approximate billed audio length from the last segment's end time
            # (Groq bills by audio duration). Best-effort — never blocks ingest.
            try:
                transcribe_audio_seconds = max(
                    (s.get("start", 0) or 0) + (s.get("duration", 0) or 0)
                    for s in subtitles
                )
            except (ValueError, TypeError, AttributeError):
                transcribe_audio_seconds = None

        return {
            "raw_text": raw_text,
            "detected_language": detected_language,
            "transcript_language": transcript_language,
            "transcript_source": transcript_source,
            "audio_seconds": transcribe_audio_seconds,
        }

    def _fetch_watch_page(
        self, url: str, video_id: str
    ) -> tuple[dict, list[dict] | None]:
        """Video metadata + top comments from ONE yt-dlp watch-page call.

        If that call can't run (watch-page cooldown, block, yt-dlp error), fall
        back to pytube for the metadata alone; comments are then None ("not
        fetched") and the background comments heal picks them up later.
        """
        try:
            page = fetch_watch_page(video_id)
            if page["info"].get("title"):
                return page["info"], page["comments"]
            logger.warning(f"yt-dlp returned no title for {video_id}; using pytube")
            comments = page["comments"]
        except CommentsUnavailable as e:
            logger.warning(
                f"Watch-page fetch failed for {video_id} ({e}); using pytube"
            )
            comments = None
        video_info = self._video_extractor.extract_video_info(url)
        if not video_info:
            raise ValueError("Failed to fetch video metadata from YouTube")
        return video_info, comments

    @staticmethod
    def pick_summary_language(detected_code: str, user_languages: list[str]) -> str:
        """Pick the summary language from the languages the user understands.

        If the video's own language is one the user understands, summarise in it
        (read in the original). Otherwise summarise in the user's *preferred*
        understood language — the first in their list — never a hard-coded
        English, so the language picker actually controls the output.
        """
        if not user_languages:
            return "english"
        normalized = [lang.lower() for lang in user_languages]
        base = detected_code.split("-")[0].split("_")[0].lower()
        if base in normalized:
            return LANGUAGE_MAP.get(base, "english")
        return LANGUAGE_MAP.get(normalized[0], "english")
