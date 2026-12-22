"""
Centralised configuration using Pydantic Settings.
All environment variables are defined here — single source of truth.
LLM instances are lazily created to avoid import-time failures.
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).parent.parent / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = f"sqlite:///{Path(__file__).parent.parent / 'merlin.db'}"
    # SQLite journal mode. WAL is best for native runs, but is UNSAFE on a macOS
    # Docker bind mount (mmap/-shm + fsync semantics don't survive the VM↔host
    # boundary, so committed-but-uncheckpointed writes can be lost on restart).
    # The Docker .env overrides this to DELETE, which commits straight into the
    # main .db file.
    sqlite_journal_mode: str = "WAL"

    # Finished steps of an ingest that then failed or was cancelled (metadata,
    # comments, transcript, audio) are kept this long, so a retry resumes.
    ingest_checkpoint_days: float = 7.0
    # Where that audio is kept. Empty = "ingest_audio" next to the database.
    ingest_audio_dir: str = ""

    # Which LLM backend every path (summarise, classify, chat) runs on, via
    # Pydantic AI: "openrouter" (default) or "litellm" (the self-hosted proxy on
    # the NAS, fronting Gemini on Vertex — see docs/LITELLM_GEMINI_PLAN.md).
    llm_provider: str = "openrouter"

    # OpenRouter (OpenAI-compatible).
    openrouter_api_key: str = ""
    openrouter_model_deployment: str = ""
    openrouter_endpoint: str = "https://openrouter.ai/api/v1"

    # LiteLLM proxy (OpenAI-compatible). Model names are the proxy's
    # `model_name` aliases from its config.yaml, not Vertex ids. Use a LiteLLM
    # virtual key for Merlin, not the master key.
    litellm_base_url: str = ""
    litellm_api_key: str = ""
    litellm_model: str = "gemini-3.8-flash"
    # A proxy alias with Google Search grounding, used by the chat agent's
    # `web_search` tool (library chat only, LiteLLM only).
    litellm_web_search_model: str = "gemini-web-search"
    # Reasoning effort for ingest LLM work on LiteLLM: minimal | low | medium |
    # high (chat picks its own per message). An 8-item eval (2026-11-02) found
    # summaries at low on par with medium at ~2.5× the speed, and classify at
    # minimal kept every primary topic (secondary topics and tags drifted a bit).
    ingest_thinking_level: str = "low"  # summarise
    classify_thinking_level: str = "minimal"  # per-item tags + topics
    # Topic discovery (clustering the library into proposed topics) — not part
    # of that eval, so it keeps the previous level.
    discover_thinking_level: str = "medium"
    # Per-model thinking profiles, JSON keyed by model alias, e.g.
    # MODEL_THINKING='{"strata-qwen4-35b": {"summarize": "high", "classify":
    # "low", "discover": "high", "search_step": "high", "chat": "high"}}'.
    # While that alias is the ingest model (summarize/classify/discover) or the
    # chat model (search_step, and "chat" = the composers' level, locked), its
    # levels replace the knobs above. Overridable from the Settings page
    # (core/tunables.py). Tasks a profile leaves out keep the knob's level.
    model_thinking: dict[str, dict[str, str]] = {}
    # Per-model cap on requests in flight at once, JSON keyed by model alias,
    # e.g. MODEL_MAX_CONCURRENCY='{"strata-qwen4-35b": 1}' for a one-slot local
    # server. Calls over the cap wait in Merlin (chat and ingest share the cap).
    model_max_concurrency: dict[str, int] = {}

    # Local LLM (an OpenAI-compatible server on a machine that isn't always on,
    # e.g. a desktop GPU over Tailscale). Empty base URL = no Local mode. In
    # Local mode (`llm_mode`, switched from the web UI) every ingest + chat call
    # tries this endpoint first and falls back to the provider above when it
    # can't be reached, then skips it for `local_llm_cooldown_seconds` (or until
    # the probe sees it again). See docs/LOCAL_LLM.md.
    local_llm_base_url: str = ""  # e.g. http://100.x.y.z:8080/v1
    local_llm_api_key: str = ""
    local_llm_model: str = ""  # the id the server lists at /v1/models
    # Fail fast when the machine is off/asleep; a long read for slow generation.
    local_llm_connect_timeout: float = 3.0
    local_llm_read_timeout: float = 600.0
    # Default for the Settings-page knob (seconds on the cloud after a failure).
    local_llm_cooldown_seconds: int = 300
    # How often the background probe checks the endpoint while in Local mode.
    local_llm_probe_interval: float = 30.0
    # Merlin thinking level → the server's `reasoning_effort` (JSON). The default
    # fits a server offering none/low/high/max.
    local_llm_effort_map: dict[str, str] = {
        "minimal": "none",
        "low": "low",
        "medium": "high",
        "high": "high",
    }

    # Agentic chat (Pydantic AI). The chat agent runs independently of the
    # ingest model (summarise/classify). `chat_model` is an optional override;
    # it falls back to the provider's default model so no new config.
    # The chosen model MUST support tool-calling (a reasoning model surfaces a
    # `reasoning` part in the UI; a standard one shows only the tool trace).
    chat_model: str = ""
    # Per-turn budget of agent model-requests. On the final allowed request the
    # tools are withdrawn and the model is told to answer from what it has (see
    # merlin.rag.agent) — so a long search ends with a graceful answer, not an
    # error. Also the hard loop/runaway guard.
    chat_max_requests: int = 20
    # Context-window size (tokens) of the chat model, the denominator for the
    # in-chat context-usage meter. Default = deepseek-v4-flash's 1.05M window.
    # The response carries token *counts* but never the model's window size, so
    # this can't be derived live; override via CHAT_CONTEXT_WINDOW if the model
    # changes. 0 ⇒ unknown (the UI then shows tokens without a percentage).
    chat_context_window: int = 1_048_576

    @property
    def is_litellm(self) -> bool:
        return self.llm_provider.strip().lower() == "litellm"

    @property
    def ingest_model_name(self) -> str:
        """Model id for ingest LLM work (summarise + classify) on the provider."""
        return (
            self.litellm_model if self.is_litellm else self.openrouter_model_deployment
        )

    @property
    def chat_model_name(self) -> str:
        """Model id for the chat agent — explicit override or provider default."""
        return self.chat_model or self.ingest_model_name

    @property
    def local_llm_configured(self) -> bool:
        return bool(self.local_llm_base_url.strip() and self.local_llm_model.strip())

    @property
    def llm_provider_name(self) -> str:
        """Provider label stored on llm_usage rows ("openrouter" | "litellm")."""
        return "litellm" if self.is_litellm else "openrouter"

    # Classification / backfill (non-ingestion bulk LLM jobs — topic backfill,
    # per-topic + full re-scan, and the clustering pipeline all run through
    # merlin.core.parallel_llm). 10-way concurrency by default for throughput on a
    # UI-triggered ~1,100-call run; a 429 trips the cooldown/retry below, so an
    # over-aggressive provider self-corrects. All env-driven so they can be tuned
    # per provider without a redeploy.
    classify_concurrency: int = 10  # CLASSIFY_CONCURRENCY — parallel LLM calls
    classify_min_interval: float = 0.0  # CLASSIFY_MIN_INTERVAL — seconds between calls
    classify_cooldown_seconds: float = 20.0  # 429 backoff base (doubles on repeat)
    classify_max_retries: int = 4
    # How structured-output calls (topic classify + clustering) steer the model,
    # mapped to a Pydantic AI output mode (see services.classify._output_type):
    # "json_mode"→PromptedOutput | "json_schema"→NativeOutput |
    # "function_calling"→tool output. Default json_mode is broadest-compatible:
    # our OpenRouter DeepSeek preset runs in *thinking* mode, which rejects both
    # native response_format and tool_choice — only prompted JSON works. Switch
    # via LLM_STRUCTURED_METHOD if you move to a model that enforces schemas.
    llm_structured_method: str = "json_mode"

    # Groq (audio transcription fallback)
    groq_api_key: str = ""
    # Max upload size for Groq's /audio/transcriptions endpoint. Files above
    # this are split into chunks and transcribed separately. Groq's hard limit
    # is 25 MB (free) / 100 MB (dev); keep a margin below 25. Decimal megabytes.
    groq_max_upload_mb: float = 24.0
    # Chunk length (seconds) when an audio file exceeds groq_max_upload_mb.
    groq_audio_chunk_seconds: int = 600

    # Embeddings / reranking (hybrid semantic search — see
    # docs/CHAT_AGENT_RETRIEVAL_PLAN.md "Fix 3" + docs/JINA_API_REFERENCE.md).
    # "none" → NullEmbedder (pure FTS5, the historical behaviour); "jina" → Jina
    # cloud embeddings + reranking. Built lazily via merlin.rag.embeddings; the
    # whole vector arm degrades to FTS5-only when the provider is absent/errors.
    embedding_provider: str = "none"
    jina_api_key: str = ""
    jina_embedding_model: str = "jina-embeddings-v5-text-small"
    jina_reranker_model: str = "jina-reranker-v3"
    # Minimum seconds between Jina calls, enforced process-wide across the ingest
    # worker threads (the same burst guard as youtube_subtitle_min_interval).
    # 0 = no throttling (default). Set this on a free key (≈100 RPM / 2 concurrent
    # requests) — e.g. 0.7 keeps bulk ingest comfortably under the cap. The
    # interactive search path is unaffected unless it actually bursts, since the
    # limiter only blocks when calls land closer together than this interval.
    jina_min_interval: float = 0.0
    # On app startup, spawn a background thread that embeds any completed item
    # missing a vector (the backlog + ingest-time failures). Idempotent and cheap
    # when nothing is missing; a no-op when no provider is configured. Set false
    # to disable the auto-heal and rely solely on scripts/backfill_embeddings.py.
    embedding_auto_heal: bool = True

    # Groups of takes (services/groups.py): items on one specific subject from
    # several authors, found live from the stored vectors for the home page's
    # "Compare N takes" chip and the Reader's "Related" panel. Cosine
    # thresholds are tied to the embedding model (set on Jina v5 by the spike
    # in docs/STORIES_PLAN.md §3.4) and can be overridden from the Settings
    # page (core/tunables.py).
    # Pairwise similarity for items to form a group.
    group_threshold: float = 0.80
    # Reader "Related": nearest other-author items above this similarity.
    related_threshold: float = 0.75
    # Fewest items a group needs to be suggested.
    group_min_items: int = 3

    # App
    app_password: str = ""
    log_level: str = "INFO"

    # Tracing (merlin/core/telemetry.py): every agent run, model call, tool call
    # and outbound HTTP call, one JSON line per span in <traces_dir>/YYYY-MM-DD
    # .jsonl (UTC). Empty = off, the default (and always in tests). Docker sets
    # it to /app/logs/traces. Read the files with scripts/traces.py.
    traces_dir: str = ""
    # Record prompts, outputs and tool arguments/results (not just timings).
    traces_include_content: bool = True
    # false = each model span keeps only the messages new at that step (the
    # agent span holds the full conversation once). true = write spans as-is.
    traces_verbatim: bool = False
    # Delete trace files older than this many days at startup and at each UTC
    # day rollover. 0 = keep forever. Past days are gzipped either way.
    traces_retention_days: int = 90

    # YouTube subtitle fetching — minimum seconds between requests to
    # YouTube's transcript endpoint (across all ingest workers), to avoid
    # being temporarily IP-banned (HTTP 429) during bulk ingestion.
    youtube_subtitle_min_interval: float = 10.0
    # When YouTube blocks the transcript endpoint (HTTP 429 / IP block), pause
    # all subtitle fetching for this long so the IP can recover; ingestion falls
    # back to audio transcription meanwhile. Repeated blocks (with no successful
    # fetch in between) escalate the pause by doubling, up to the _max cap.
    youtube_subtitle_cooldown: float = 1800.0  # 30 minutes
    youtube_subtitle_cooldown_max: float = 7200.0  # 2 hour escalation cap
    # Optional Netscape cookies.txt from a browser signed in to YouTube, sent
    # with transcript fetches and yt-dlp audio downloads (helps when YouTube
    # blocks this server). Empty = no cookies.
    youtube_cookies_file: str = ""
    # Top-level YouTube comments kept per video (YouTube's "Top" order, then
    # re-sorted by likes). Fetched best-effort at ingest; they ground a "What
    # Viewers Say" summary section, the Reader's Comments tab and chat. 0 = off.
    youtube_comments_limit: int = 20
    # Minimum seconds between watch-page fetches (metadata + comments, one
    # yt-dlp call) across all ingest workers, so a batch never bursts.
    youtube_comments_min_interval: float = 5.0
    # IP-block cooldown for watch-page fetches — its OWN, tripped only by a
    # block on that call (a transcript-endpoint 429 no longer drops comments).
    youtube_comments_cooldown: float = 1800.0  # 30 minutes
    youtube_comments_cooldown_max: float = 7200.0  # 2 hour escalation cap
    # Minimum seconds between YouTube topic searches (Add source dialog, ⌘K,
    # the chat agent's search_youtube). Light: a search is one results page.
    youtube_search_min_interval: float = 1.0
    # Background heal: recent YouTube items that missed their comments at
    # ingest get them fetched later, then a (quiet) re-summarise adds the
    # "What Viewers Say" section. At most _max_per_run items per pass (each is
    # one full summary LLM call), one pass every _interval seconds. Items that
    # predate comments are never touched.
    comments_heal_enabled: bool = True
    comments_heal_max_per_run: int = 10
    comments_heal_interval: float = 1800.0


settings = Settings()
