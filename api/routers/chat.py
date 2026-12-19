"""Chat endpoint — an agentic, tool-calling chat streamed in the Vercel AI SDK
data-stream protocol (consumed by `useChat` on the frontend).

`POST /api/chat` receives the AI SDK message list (plus our extra `filters`
field, which the request model tolerates) and drives a Pydantic AI agent through
`VercelAIAdapter`, which emits text / tool-call / tool-result / reasoning parts
as SSE. When `filters.item_id` is set the request is the Reader's single-item
chat: a tool-less agent grounded in that item's transcript (§3a).

The adapter handles framing and tool-delta assembly; we own the proxy-buffering
headers, the loop cap (`UsageLimits`), and emitting the consolidated citations
data-part.

A library turn runs in the background (`merlin.services.chat_turns`): the POST
only tails it, so a closed tab or a reload doesn't cancel the answer, the
server saves it, and `GET /api/chat/{id}/stream` picks a running answer back
up. The Reader chat is ephemeral and still streams straight from the request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from functools import partial
import re
import uuid

from fastapi import APIRouter, BackgroundTasks, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic_ai.ui.vercel_ai import VercelAIAdapter
from pydantic_ai.ui.vercel_ai.response_types import DataChunk
from pydantic_ai.usage import UsageLimits

from merlin import llm_pricing
from merlin.services import (
    app_settings,
    chat as chat_service,
    chat_history,
    chat_turns,
    library,
    llm_source,
    usage as usage_service,
)

from ..errors import APIError, not_found
from ..schemas import (
    ChatThreadDetail,
    ChatThreadSummary,
    RenameThreadRequest,
    SaveThreadRequest,
    SaveThreadResponse,
)

router = APIRouter(prefix="/api", tags=["chat"])

# Match the AI SDK v6 client; the adapter also supports v5.
_SDK_VERSION = 6

# Extra model-requests allowed beyond `chat_max_requests` for the agent to emit
# its final answer after the tools start refusing (see merlin.rag.agent). Keeps
# the graceful wind-down from being cut off by the hard `request_limit`.
_BUDGET_GRACE = 3

# Proxy/buffering headers so the SSE stream isn't buffered by an intermediary
# (nginx/Cloudflare) and reaches the browser token-by-token. Never GZip this.
_NO_BUFFER_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}

# The AI SDK checks this header to recognise its UI-message stream protocol.
_STREAM_HEADERS = {**_NO_BUFFER_HEADERS, "x-vercel-ai-ui-message-stream": "v1"}


# Inline citation markers the model emits, e.g. `[#a1b2c3d4]` — but models often
# drop the `#` and mirror the bracketed id shown in tool output (`[a1b2c3d4]`),
# so the `#` is optional — and a sentence drawing on several items may get one
# bracket listing them all (`[#a, #b]`, `[#a; #b]`, `[#a #b]`). Require 8+
# hex/dash chars per id (a UUID or its prefix) so ordinary prose brackets (`[1]`,
# footnotes) never match. Same shapes as web/src/lib/citationMarkers.ts.
_MARKER_ID = r"[0-9a-fA-F-]{8,}"
_MARKER_GROUP_RE = re.compile(
    rf"\[\s*#?{_MARKER_ID}(?:(?:\s*[,;]\s*|\s+)#?{_MARKER_ID}|#{_MARKER_ID})*\s*\]"
)
_MARKER_ID_RE = re.compile(_MARKER_ID)


def _marker_ids(text: str) -> list[str]:
    """Every id inside the answer's citation markers, single or grouped."""
    return [
        marker_id
        for group in _MARKER_GROUP_RE.findall(text)
        for marker_id in _MARKER_ID_RE.findall(group)
    ]


def _resolve_marker(marker: str, viewed: dict[str, dict]) -> str | None:
    """Map a marker id to a viewed item id, tolerating abbreviation.

    Models routinely shorten UUIDs (they emit `[#98aa2fbb]` for the full id
    `98aa2fbb-…`), so fall back from an exact hit to a **unique** prefix match.
    Ambiguous prefixes (matching >1 viewed item) are dropped — better to miss a
    citation than mis-attribute one.
    """
    marker = marker.lower()
    if marker in viewed:
        return marker
    hits = [iid for iid in viewed if iid.lower().startswith(marker)]
    return hits[0] if len(hits) == 1 else None


def _usage_and_generation_ids(result):
    """Pull the RunUsage, *every* OpenRouter generation id, and the resolved
    model name off a finished run.

    A turn's tool loop makes several model round-trips, each tagged with its own
    `gen-…` `provider_response_id`. The RunUsage aggregates tokens over all of
    them, so cost must be summed over all of them too (the service does the sum)
    — keying only off the last id would undercount multi-step turns. The
    resolved model name (e.g. `deepseek/deepseek-v4-flash-…`) is what the
    response reports — used for pricing, since our configured id is an
    unpriceable `@preset/…`.
    """
    # Pydantic AI exposes usage as a property (older versions used a method).
    # Only call it if it isn't already the RunUsage object — avoids the
    # deprecation warning the callable shim emits when invoked.
    try:
        u = result.usage
        if not hasattr(u, "input_tokens") and callable(u):  # pragma: no cover
            u = u()
    except Exception:  # pragma: no cover - defensive
        u = None
    gen_ids: list[str] = []
    model_name: str | None = None
    try:
        for msg in result.all_messages():
            gid = getattr(msg, "provider_response_id", None)
            if gid and gid not in gen_ids:
                gen_ids.append(gid)
            name = getattr(msg, "model_name", None)
            if name:
                model_name = name
    except Exception:  # pragma: no cover - defensive
        pass
    return u, gen_ids, model_name


def _last_response_usage(result):
    """RequestUsage of the final model response in the turn — the prompt that
    saw the most conversation + the answer it produced.

    This is the right basis for *context-window occupancy*: the last request's
    prompt already contains the whole accumulated conversation (history is
    re-sent every turn), so its `input_tokens` (+ the answer's `output_tokens`)
    is how full the window has grown. NOT `RunUsage.input_tokens`, which *sums*
    every request in the tool loop and would multiply the window by the loop.
    """
    last = None
    try:
        for msg in result.all_messages():
            mu = getattr(msg, "usage", None)
            if mu is not None and getattr(mu, "input_tokens", 0):
                last = mu
    except Exception:  # pragma: no cover - defensive
        pass
    return last


def _turn_usage(result) -> dict:
    """The live `data-usage` payload streamed under each answer.

    Cost + tokens are billed over the *summed* RunUsage (you pay per request in
    the tool loop); context occupancy is the *last* request's prompt + answer
    (see `_last_response_usage`). Cost is a cache-aware pricing-map **estimate**
    (the authoritative spend lands in `llm_usage` via the background task); it's
    None — and the context limit omitted — when they can't be derived, so the UI
    degrades to tokens-only rather than showing a fake denominator.
    """
    u, _gen_ids, model_name = _usage_and_generation_ids(result)
    model = model_name or app_settings.effective("chat_model")
    input_tokens = getattr(u, "input_tokens", None) if u is not None else None
    output_tokens = getattr(u, "output_tokens", None) if u is not None else None
    cache_read = getattr(u, "cache_read_tokens", None) if u is not None else None
    local = usage_service.provider_for(model) == llm_pricing.LOCAL_PROVIDER
    cost = (
        0.0
        if local
        else llm_pricing.token_cost(
            model, input_tokens or 0, output_tokens or 0, cache_read or 0
        )
    )
    last = _last_response_usage(result)
    context_used = None
    if last is not None:
        context_used = (getattr(last, "input_tokens", 0) or 0) + (
            getattr(last, "output_tokens", 0) or 0
        )
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "requests": getattr(u, "requests", None) if u is not None else None,
        "cost_usd": cost,
        "cost_estimated": cost is not None,
        "context_used": context_used,
        "context_limit": (
            llm_source.local_context_window()
            if local
            else app_settings.effective("chat_context_window")
        )
        or None,
    }


def _queue_chat_usage(
    schedule: Callable[..., object], result, *, item_id: str | None
) -> None:
    """Enqueue cost/token capture for a finished turn via `schedule(fn, **kw)`.

    Runs after the answer is out so the OpenRouter cost lookup never delays the
    streamed answer — after the response (`BackgroundTasks.add_task`) for the
    Reader, after the saved turn for a background library turn. Reader
    (per-item) chat is tagged in `meta` but not attributed to the item's
    `knowledge_item_id` — per-item cost means *ingest* cost, not what you spent
    chatting about the item.
    """
    u, gen_ids, model_name = _usage_and_generation_ids(result)
    if u is None:
        return
    # cache-read tokens are persisted as a first-class column (via
    # record_chat_turn → usage.record), so they no longer belong in meta.
    meta = {
        "tool_calls": getattr(u, "tool_calls", None),
    }
    if item_id:
        meta["item_id"] = item_id
    schedule(
        usage_service.record_chat_turn,
        model=model_name or app_settings.effective("chat_model"),
        generation_ids=gen_ids,
        input_tokens=getattr(u, "input_tokens", None),
        output_tokens=getattr(u, "output_tokens", None),
        cache_read_tokens=getattr(u, "cache_read_tokens", None),
        requests=getattr(u, "requests", 1) or 1,
        item_id=item_id,
        meta=meta,
    )


def _make_on_complete(
    deps: chat_service.ChatDeps,
    schedule: Callable[..., object],
    *,
    item_id: str | None = None,
):
    """on_complete hook: queue token/cost usage capture, then (library chat only)
    split the items a tool surfaced into **used** vs merely **viewed** and emit
    them as two data-parts for the frontend's "Sources" / "Also searched" tiers.

    "Used" is derived from the final answer text: the items the model tagged
    with an inline `[#id]` marker. Two graceful fallbacks keep the Sources list
    sensible when the model ignores markers — match item titles appearing in the
    text, then (last resort) treat every viewed item as used, so a clearly
    grounded answer never shows an empty Sources list.
    """

    async def on_complete(result):
        _queue_chat_usage(schedule, result, item_id=item_id)
        # Live per-turn tokens / est. cost / context-window usage. Emitted first
        # (before the citations split) so *both* the library and Reader paths get
        # it — the Reader's on_complete returns early below (no viewed items).
        yield DataChunk(type="data-usage", data=_turn_usage(result))

        viewed = deps.cited  # {item_id: citation}
        if not viewed:
            return

        text = getattr(result, "output", "") or ""

        # Primary signal: explicit [#id] markers, resolved against what tools
        # actually surfaced (drops hallucinated ids, tolerates abbreviation).
        used_ids = {
            resolved
            for m in _marker_ids(text)
            if (resolved := _resolve_marker(m, viewed))
        }

        # Fallback 1: no markers → items whose title appears verbatim in the text.
        if not used_ids:
            lowered = text.lower()
            used_ids = {
                iid
                for iid, c in viewed.items()
                if c.get("title") and c["title"].lower() in lowered
            }

        # Fallback 2: still nothing → treat all viewed as used (never empty).
        if not used_ids:
            used_ids = set(viewed)

        # Source cards want a thumbnail, channel and date the agent's citation
        # doesn't carry — one batched lookup, off the event loop.
        details = await run_in_threadpool(library.card_details, list(viewed))
        cards = {iid: {**c, **details.get(iid, {})} for iid, c in viewed.items()}

        used = [c for iid, c in cards.items() if iid in used_ids]
        also = [c for iid, c in cards.items() if iid not in used_ids]

        if used:
            yield DataChunk(type="data-citations", data={"items": used})
        if also:
            yield DataChunk(type="data-sources-viewed", data={"items": also})

    return on_complete


def _apply_stream_headers(response: Response) -> Response:
    for key, value in _NO_BUFFER_HEADERS.items():
        response.headers[key] = value
    return response


@router.post("/chat")
async def chat(request: Request, background_tasks: BackgroundTasks) -> Response:
    # Read the body once (Starlette caches it, so the adapter re-reads for free)
    # to pull our extra `filters` field out of the AI SDK message payload.
    try:
        body = await request.json()
    except Exception:
        body = {}
    filters = (body or {}).get("filters") or {}
    item_id = filters.get("item_id")

    model = chat_service.build_chat_model()

    if item_id:
        # Reader single-item chat: tool-less agent, transcript as instructions.
        # ValueError (missing item) propagates to the 400 handler.
        instructions = chat_service.item_instructions(item_id)
        response = await VercelAIAdapter.dispatch_request(
            request,
            agent=chat_service.item_agent,
            deps=chat_service.ChatDeps(),
            model=model,
            # The Reader composer's thinking level (LiteLLM only; None → default).
            model_settings=chat_service.model_settings_from_filters(filters),
            instructions=instructions,
            # No tools → a single model request; keep a tiny margin.
            usage_limits=UsageLimits(request_limit=2),
            on_complete=_make_on_complete(
                chat_service.ChatDeps(), background_tasks.add_task, item_id=item_id
            ),
            sdk_version=_SDK_VERSION,
        )
        return _apply_stream_headers(response)

    # Library-wide agentic chat: one background turn per thread (the AI SDK's
    # chat id is the thread id).
    thread_id = (body or {}).get("id")
    if not thread_id:
        raise APIError(400, "invalid_input", "A chat needs a thread id.")
    if chat_turns.registry.running(thread_id):
        raise _busy()
    # Once the agent spends its `chat_max_requests` search budget the tools start
    # refusing and the agent is told to answer from what it has (see
    # merlin.rag.agent), so a long search ends with a graceful answer.
    # `request_limit` sits a few steps above the budget: a hard backstop that
    # also gives the model room to produce that final answer.
    deps = chat_service.deps_from_request(body)
    adapter = await VercelAIAdapter.from_request(
        request,
        agent=chat_service.agent,
        sdk_version=_SDK_VERSION,
        server_message_id=uuid.uuid4().hex,
    )
    # Usage capture runs once the turn is saved — not via BackgroundTasks, which
    # die with a disconnected response.
    after: list[Callable[[], object]] = []
    # No model_settings here: the thinking level rides on `deps.thinking` and the
    # agent's StepThinking capability applies it per step of the tool loop.
    chunks = adapter.run_stream(
        deps=deps,
        model=model,
        usage_limits=UsageLimits(
            request_limit=app_settings.effective("chat_max_requests") + _BUDGET_GRACE
        ),
        on_complete=_make_on_complete(
            deps, lambda fn, **kw: after.append(partial(fn, **kw))
        ),
    )
    try:
        turn = await chat_turns.start_turn(
            thread_id,
            body.get("messages") or [],
            _payloads(chunks),
            sent_at=body.get("sent_at"),
            after=after,
        )
    except chat_turns.TurnBusy:
        raise _busy() from None
    return _tail_response(turn)


async def _payloads(chunks) -> AsyncIterator[str]:
    """The adapter's chunks as JSON strings, minus the `[DONE]` sentinel (the
    turn writes its own once it has added its closing parts)."""
    async for chunk in chunks:
        payload = chunk.encode(_SDK_VERSION)
        if payload != "[DONE]":
            yield payload


def _busy() -> APIError:
    return APIError(
        409, "conflict", "This conversation is still answering. Stop it or wait."
    )


def _tail_response(turn: chat_turns.Turn) -> StreamingResponse:
    # A disconnect cancels only this reader; the turn keeps running.
    return StreamingResponse(
        turn.tail(), media_type="text/event-stream", headers=_STREAM_HEADERS
    )


@router.get("/chat/{thread_id}/stream")
async def resume_chat_stream(thread_id: str, have: int | None = None) -> Response:
    """The AI SDK's resume call (`useChat` reconnecting on mount): replay the
    thread's running (or just-finished) turn from its first frame, then follow
    it. 204 when there's nothing to resume — no turn, or the client already
    holds `have` messages, which includes the answer."""
    turn = chat_turns.registry.get(thread_id)
    if turn is None or (have is not None and have >= turn.message_count):
        return Response(status_code=204)
    return _tail_response(turn)


@router.post("/chat/{thread_id}/stop", status_code=204)
async def stop_chat(thread_id: str) -> Response:
    """Cancel the thread's running turn. Returns once its partial answer is
    saved, so a refetch right after sees it. 204 either way."""
    await chat_turns.stop_turn(thread_id)
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# Chat history — continuable threads (library-wide chat only). The Reader's
# per-item chat is ephemeral and never hits these. The server saves each turn
# (services/chat_turns.py); the PUT stays for renames and older clients.
# --------------------------------------------------------------------------- #


@router.get("/chat/threads", response_model=list[ChatThreadSummary])
def list_chat_threads():
    return chat_history.list_threads()


@router.get("/chat/threads/{thread_id}", response_model=ChatThreadDetail)
def get_chat_thread(thread_id: str):
    thread = chat_history.get_thread(thread_id)
    if thread is None:
        raise not_found("Conversation not found.")
    return thread


@router.put("/chat/threads/{thread_id}", response_model=SaveThreadResponse)
def save_chat_thread(
    thread_id: str, body: SaveThreadRequest, background_tasks: BackgroundTasks
):
    result = chat_history.save_thread(
        thread_id,
        [m.model_dump() for m in body.messages],
        title=body.title,
    )
    # Title generation is a slow LLM call — run it after the response is sent so
    # the save returns immediately; the title shows up on a later sidebar refetch.
    if result.pop("needs_title", False):
        background_tasks.add_task(chat_history.generate_and_store_title, thread_id)
    return result


@router.patch("/chat/threads/{thread_id}", response_model=SaveThreadResponse)
def rename_chat_thread(thread_id: str, body: RenameThreadRequest):
    if not chat_history.rename_thread(thread_id, body.title):
        raise not_found("Conversation not found.")
    return {"id": thread_id, "title": body.title}


@router.delete("/chat/threads/{thread_id}", status_code=204)
async def delete_chat_thread(thread_id: str):
    # Stop a running answer first, or its save would bring the thread back.
    await chat_turns.stop_turn(thread_id)
    if not await run_in_threadpool(chat_history.delete_thread, thread_id):
        raise not_found("Conversation not found.")
    return Response(status_code=204)
