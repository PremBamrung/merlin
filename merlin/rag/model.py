"""Pydantic AI models — OpenRouter or the LiteLLM proxy, built lazily.

Every LLM path (agentic chat, summarisation, classification) runs on one
OpenAI-compatible provider through Pydantic AI, picked by `LLM_PROVIDER`:
OpenRouter (default) or the self-hosted LiteLLM proxy (Gemini on Vertex). Models
are constructed on first use (not at import) to match `config.py`'s deliberate
avoidance of import-time LLM creation: importing this module must not require an
API key, so tests can inject a `TestModel` instead.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import lru_cache
import threading
from typing import TYPE_CHECKING

from pydantic_ai.models.wrapper import WrapperModel

from merlin.config import settings
from merlin.core import tunables

if TYPE_CHECKING:
    from pydantic_ai.models import Model


# Chat thinking levels the UI offers → the `reasoning_effort` sent to LiteLLM,
# which maps it onto Gemini's thinking config. There is no "off": Gemini 3.8
# Flash can't disable thinking (even `none` still thinks on a hard question), so
# the floor is "minimal" — the model then thinks only when it has to.
THINKING_EFFORT = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
}


def capped_thinking(level: str | None, ceiling: str) -> str | None:
    """`level`, lowered to `ceiling` if it's above it; None if unknown."""
    order = list(THINKING_EFFORT)
    lvl = (level or "").strip().lower()
    if lvl not in THINKING_EFFORT:
        return None
    return lvl if order.index(lvl) <= order.index(ceiling) else ceiling


def thinking_supported() -> bool:
    """Whether per-message thinking control is available (LiteLLM only)."""
    return settings.is_litellm


def thinking_model_settings(level: str | None) -> dict | None:
    """Per-request model settings for a chat thinking level, or None.

    None (the model's default) for an unknown level or when the provider doesn't
    support the control — an OpenRouter preset decides its own reasoning.
    """
    effort = THINKING_EFFORT.get((level or "").strip().lower())
    if effort is None or not thinking_supported():
        return None
    return {"openai_reasoning_effort": effort}


def _build_openrouter_model(model_name: str) -> Model:
    """Construct an OpenRouter chat model for `model_name` (uncached).

    Asks OpenRouter to bill usage on the response (`extra_body`) so the token
    sub-details (reasoning/cache) are accurate. Note: Pydantic AI does **not**
    surface OpenRouter's per-call cost field, so cost is derived from the pricing
    map (ingest paths) or the /generation endpoint (chat) — this flag only keeps
    the token accounting complete.
    """
    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
    from pydantic_ai.providers.openrouter import OpenRouterProvider

    if not settings.openrouter_api_key:
        raise ValueError("OPENROUTER_API_KEY is required.")
    if not model_name:
        raise ValueError("No model configured (OPENROUTER_MODEL_DEPLOYMENT).")

    provider = OpenRouterProvider(api_key=settings.openrouter_api_key)
    return OpenAIChatModel(
        model_name,
        provider=provider,
        settings=OpenAIChatModelSettings(extra_body={"usage": {"include": True}}),
    )


def _build_litellm_model(
    model_name: str, *, reasoning_effort: str | None = None
) -> Model:
    """Construct a model on the LiteLLM proxy for `model_name` (uncached).

    `reasoning_effort` becomes the model's default; a chat request can override
    it per run via `thinking_model_settings`.
    """
    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
    from pydantic_ai.providers.litellm import LiteLLMProvider

    if not settings.litellm_base_url:
        raise ValueError("LITELLM_BASE_URL is required when LLM_PROVIDER=litellm.")
    if not model_name:
        raise ValueError("No model configured (LITELLM_MODEL).")

    provider = LiteLLMProvider(
        api_base=settings.litellm_base_url, api_key=settings.litellm_api_key or None
    )
    model_settings = (
        OpenAIChatModelSettings(openai_reasoning_effort=reasoning_effort)
        if reasoning_effort
        else None
    )
    return OpenAIChatModel(model_name, provider=provider, settings=model_settings)


# Models are cached per (provider, name, level): the Settings page can switch
# the model or level at runtime (merlin.core.tunables), and each combination is
# built once.
@lru_cache(maxsize=8)
def _cached_model(litellm: bool, name: str, reasoning_effort: str | None) -> Model:
    if litellm:
        return _build_litellm_model(name, reasoning_effort=reasoning_effort)
    return _build_openrouter_model(name)


def clear_model_cache() -> None:
    """Forget every built model (tests that flip the provider/base URL)."""
    _cached_model.cache_clear()


# --------------------------------------------------------------------------- #
# Per-model concurrency cap (MODEL_MAX_CONCURRENCY, e.g. a one-slot local LLM
# server). Ingest runs `run_sync` in worker threads, each with its own event
# loop, and chat runs on the server's loop, so an anyio limiter (per loop, which
# is what Pydantic AI's ConcurrencyLimitedModel uses) wouldn't hold across them.
# A threading.Semaphore per model does; waiters poll it with an async sleep so
# no event loop is ever blocked.
# --------------------------------------------------------------------------- #

_POLL_SECONDS = 0.2
_slots: dict[str, tuple[int, threading.Semaphore]] = {}
_slots_lock = threading.Lock()


def _slot(name: str, cap: int) -> threading.Semaphore:
    """The process-wide semaphore for `name`; replaced when its cap changes
    (requests already holding the old one finish on it)."""
    with _slots_lock:
        current = _slots.get(name)
        if current is None or current[0] != cap:
            current = (cap, threading.Semaphore(cap))
            _slots[name] = current
        return current[1]


@asynccontextmanager
async def _held(sem: threading.Semaphore):
    while not sem.acquire(blocking=False):
        await asyncio.sleep(_POLL_SECONDS)
    try:
        yield
    finally:
        sem.release()


class CappedModel(WrapperModel):
    """Lets at most `cap` requests to the wrapped model run at once, across
    every thread and event loop in the process; the rest wait their turn."""

    def __init__(self, wrapped: Model, sem: threading.Semaphore):
        super().__init__(wrapped)
        self._sem = sem

    async def request(self, messages, model_settings, model_request_parameters):
        async with _held(self._sem):
            return await self.wrapped.request(
                messages, model_settings, model_request_parameters
            )

    @asynccontextmanager
    async def request_stream(
        self, messages, model_settings, model_request_parameters, run_context=None
    ):
        async with (
            _held(self._sem),
            self.wrapped.request_stream(
                messages, model_settings, model_request_parameters, run_context
            ) as stream,
        ):
            yield stream


def _capped(model: Model, name: str) -> Model:
    cap = tunables.max_concurrency(name)
    return CappedModel(model, _slot(name, cap)) if cap else model


def build_chat_model() -> Model:
    """The model for the agentic chat agent — the effective `chat_model`.

    No default reasoning effort: the composer picks one per message (or the
    model's thinking profile locks it, see `services.chat`).
    """
    name = tunables.get("chat_model")
    return _capped(_cached_model(settings.is_litellm, name, None), name)


def build_ingest_model(thinking: str | None = None) -> Model:
    """The model for ingest LLM work — summarise, classify, discover — the
    effective `ingest_model`. `thinking` overrides the summariser's level
    (its profile level, else `summarize_thinking`); classify/discover pass
    their own. LiteLLM only — OpenRouter ignores the level."""
    level = tunables.thinking("summarize") if thinking is None else thinking
    litellm = settings.is_litellm
    name = tunables.get("ingest_model")
    model = _cached_model(litellm, name, (level or None) if litellm else None)
    return _capped(model, name)
