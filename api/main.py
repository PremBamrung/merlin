"""FastAPI application — the thin HTTP skin over `merlin.services`.

In prod this single process serves both `/api/*` and the built React SPA
(`web/dist`, mounted as static files → same origin, no CORS). In dev the Vite
dev server runs on :5173 and proxies/origins are allowed via CORS.

The OpenAPI schema (`/openapi.json`) is the source for the generated TS client
(`openapi-typescript`), which is what keeps the frontend types from drifting
from the backend (FRONTEND_V3_PLAN.md §2).
"""

from __future__ import annotations

import os
from pathlib import Path
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from merlin.bootstrap import register_plugins
from merlin.config import settings
from merlin.core.logging import logger
from merlin.core.telemetry import setup_tracing
from merlin.knowledge_sources.registry import registry
from merlin.rag.embeddings import get_embedder
from merlin.services import app_settings, llm_source
from merlin.services.chat import thinking_supported

from .errors import install_error_handlers, not_found
from .routers import (
    chat,
    home,
    inbox,
    ingest,
    insights,
    items,
    llm as llm_router,
    search,
    settings as settings_router,
    topics,
    youtube,
)
from .schemas import HealthResponse

# Dev origins for the Vite dev server. Override/extend with a comma-separated
# CORS_ORIGINS env var. In prod the SPA is same-origin, so CORS is irrelevant.
_DEFAULT_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]
_WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"


def _cors_origins() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "")
    extra = [o.strip() for o in raw.split(",") if o.strip()]
    return [*_DEFAULT_ORIGINS, *extra]


def _start_embedding_self_heal() -> None:
    """Fill missing item vectors in the background, off the boot path.

    Runs once per process start in a daemon thread so it never delays uvicorn or
    the health check. Skipped entirely when auto-heal is off or no embedding
    provider is configured (so it adds nothing under EMBEDDING_PROVIDER=none and
    never fires in tests). Idempotent — a no-op once everything is embedded.
    """
    if not settings.embedding_auto_heal or not get_embedder().enabled:
        return

    def _run() -> None:
        try:
            from merlin.services.embeddings import heal_missing_embeddings

            heal_missing_embeddings()
        except Exception:  # never let self-heal crash anything
            logger.warning("Embedding self-heal failed", exc_info=True)

    threading.Thread(target=_run, name="embedding-self-heal", daemon=True).start()


_comments_heal_started = False


def _start_comments_heal() -> None:
    """Periodically fetch comments for recent items that missed them at ingest
    (then quietly re-summarise them) — `services.comments.heal_missing_comments`.

    One daemon thread per process: first pass a couple of minutes after boot,
    then every COMMENTS_HEAL_INTERVAL seconds. Off when COMMENTS_HEAL_ENABLED is
    false or comment fetching is off (YOUTUBE_COMMENTS_LIMIT=0, as in tests).
    """
    global _comments_heal_started
    if (
        _comments_heal_started
        or not settings.comments_heal_enabled
        or settings.youtube_comments_limit <= 0
    ):
        return
    _comments_heal_started = True

    def _run() -> None:
        import time

        from merlin.services.comments import heal_missing_comments

        time.sleep(120)  # let boot + any re-attached ingests settle first
        while True:
            try:
                heal_missing_comments()
            except Exception:  # never let the heal crash anything
                logger.warning("Comments heal failed", exc_info=True)
            time.sleep(max(settings.comments_heal_interval, 60))

    threading.Thread(target=_run, name="comments-heal", daemon=True).start()


def _settle_interrupted_tasks() -> None:
    """Fail the tasks a previous process died holding (the queue is in-memory).

    Never fatal: on a DB that isn't migrated yet this just logs and moves on.
    """
    try:
        from merlin.services.ingest import fail_interrupted_tasks

        if n := fail_interrupted_tasks():
            logger.info("Settled %d task(s) interrupted by the last restart", n)
    except Exception:
        logger.warning("Settling interrupted tasks failed", exc_info=True)


def _prune_ingest_checkpoints() -> None:
    """Delete the saved steps of ingests nobody retried in time. Never fatal."""
    try:
        from merlin.core.checkpoints import prune_expired

        if n := prune_expired():
            logger.info("Deleted %d expired ingest step(s)", n)
    except Exception:
        logger.warning("Pruning ingest checkpoints failed", exc_info=True)


def create_app() -> FastAPI:
    # First, so everything below runs instrumented. A no-op unless TRACES_DIR
    # is set; never raises.
    setup_tracing()

    app = FastAPI(
        title="Merlin API",
        version="3.0.0",
        description="Thin HTTP layer over the Merlin knowledge-base core.",
    )

    # Register knowledge-source plugins once at startup (idempotent).
    register_plugins()

    # Nothing is running yet in this process, so any unfinished task row is an
    # orphan from the last one — settle it before the SPA re-attaches to it.
    _settle_interrupted_tasks()
    _prune_ingest_checkpoints()

    # Backfill any missing item vectors in the background (no-op without a
    # provider; never blocks boot). New items embed at ingest; this heals the
    # existing backlog and any ingest-time embedding failures.
    _start_embedding_self_heal()

    # Recent items that missed their comments get them later (watch-page
    # cooldown, a failed fetch), plus a quiet re-summarise for the viewers part.
    _start_comments_heal()

    # Local/Cloud: while Local mode is on, check the local LLM every
    # LOCAL_LLM_PROBE_INTERVAL seconds (no-op when none is configured).
    llm_source.start_probe()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    install_error_handlers(app)

    app.include_router(items.router)
    app.include_router(search.router)
    app.include_router(youtube.router)
    app.include_router(home.router)
    app.include_router(topics.router)
    app.include_router(ingest.router)
    app.include_router(chat.router)
    app.include_router(insights.router)
    app.include_router(inbox.router)
    app.include_router(settings_router.router)
    app.include_router(llm_router.router)

    @app.get("/api/health", response_model=HealthResponse, tags=["meta"])
    def health():
        return {
            "status": "ok",
            "source_types": registry.source_types(),
            "chat_thinking": thinking_supported(),
            "chat_thinking_lock": app_settings.chat_thinking_lock(),
        }

    # Serve the built SPA when present (prod, same origin → no CORS). A plain
    # StaticFiles(html=True) mount only serves index.html for the *root* request,
    # so a full reload of a deep client route (/feed, /library/:id) would 404.
    # Instead: serve content-addressed assets directly, and fall back to the SPA
    # shell for client-side routes via the catch-all below.
    if _WEB_DIST.is_dir():
        index_html = _WEB_DIST / "index.html"

        # Hashed build assets: StaticFiles 404s a missing file rather than
        # masking it with the shell, and handles content types / range / etags.
        app.mount(
            "/assets",
            StaticFiles(directory=str(_WEB_DIST / "assets")),
            name="assets",
        )

        # Catch-all (registered after the routers + the /assets mount, so both
        # win). include_in_schema=False keeps it out of the generated TS client.
        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str):
            # An unknown /api/* route that fell through → genuine JSON 404,
            # never the HTML shell.
            if full_path == "api" or full_path.startswith("api/"):
                raise not_found()
            # A real root-level file (favicon.svg, icons.svg, …) → serve as-is,
            # guarded against path traversal.
            candidate = (_WEB_DIST / full_path).resolve()
            if (
                full_path
                and candidate.is_file()
                and candidate.is_relative_to(_WEB_DIST)
            ):
                return FileResponse(candidate)
            # A missing path that names a file (has an extension) → real 404, so
            # a broken asset reference surfaces clearly instead of returning the
            # shell with a 200 (which then fails as "Unexpected token <").
            if "." in full_path.rsplit("/", 1)[-1]:
                raise not_found()
            # Anything else (extensionless client route, or "/") → the SPA shell,
            # served uncached so a deploy isn't masked by a stale bundle.
            return FileResponse(index_html, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
