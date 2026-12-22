"""Chat service — the application-layer facade for agentic chat.

The library-wide chat is a **Pydantic AI agent** (tool-calling: it searches and
reads the knowledge base itself); the Reader's single-item chat reuses a
tool-less agent whose context is the item's full transcript, supplied as per-run
instructions. Both run on the same chat model and are streamed to the
browser through `api`'s `VercelAIAdapter` glue — this module exposes the pieces
the route needs without `api` reaching into `merlin.rag` directly (preserving
the `api → services → rag` dependency arrow).
"""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from merlin.core import tunables
from merlin.rag.agent import ChatDeps, agent, item_agent
from merlin.rag.model import (
    build_chat_model,
    thinking_model_settings,
    thinking_supported,
)
from merlin.rag.prompts import ITEM_CHAT_SYSTEM_PROMPT, format_item_context
from merlin.services import comments, library

# The browser's per-message timestamp part (web/src/hooks/useAgentChat.ts).
MESSAGE_TIME_PART = "data-message-time"

# The two source tiers saved under each answer (api/routers/chat.py).
_CITATION_PARTS = ("data-citations", "data-sources-viewed")
# Where a library tool's text output names an item: `[id] title` or `id: …`.
_TOOL_ITEM_RE = re.compile(r"^(?:\[|id: )([0-9a-f]{8}[0-9a-f-]*)", re.MULTILINE)

__all__ = [
    "ChatDeps",
    "agent",
    "item_agent",
    "build_chat_model",
    "chat_thinking",
    "deps_from_filters",
    "deps_from_request",
    "item_instructions",
    "model_settings_from_filters",
    "thinking_supported",
]


def chat_thinking(requested: str | None) -> str | None:
    """The level a chat message runs at: the chat model's profile level when it
    sets one ("chat" — the composers are locked to it), else the composer's
    `requested` level."""
    return tunables.profile_level("chat") or requested or None


def deps_from_filters(filters: dict | None) -> ChatDeps:
    """Build the per-run dependencies from the chat's FilterBar selections."""
    filters = filters or {}
    deps = ChatDeps(
        source_types=filters.get("source_types") or None,
        tags=filters.get("tags") or None,
        thinking=chat_thinking(filters.get("thinking")),
    )
    # "Compare these takes": search and browse only see these items, and the
    # instructions list them. Unknown ids are dropped; if none are left the
    # chat scopes to nothing rather than silently widening to the library.
    item_ids = filters.get("item_ids")
    if isinstance(item_ids, list) and item_ids:
        from merlin.services import groups

        items = groups.scope_items(item_ids)
        deps.item_ids = [m["id"] for m in items]
        label = filters.get("scope_label")
        deps.scope = {
            "label": str(label)[:200] if label else None,
            "items": items,
        }
    return deps


def deps_from_request(body: dict | None) -> ChatDeps:
    """Per-run dependencies from the whole chat request body: the FilterBar
    selections plus the user's timezone (`tz`, IANA) and the send time of each
    user message, so the agent knows when every message was written."""
    body = body or {}
    deps = deps_from_filters(body.get("filters"))
    deps.tz = _parse_tz(body.get("tz"))
    deps.user_times = user_message_times(body.get("messages"), body.get("sent_at"))
    deps.known.update(conversation_items(body.get("messages")))
    return deps


def conversation_items(messages: list | None) -> dict[str, dict]:
    """``{item_id: citation}`` for every library item earlier turns retrieved,
    so an answer can cite one without a tool fetching it again.

    Mostly the sources saved under each answer; items a tool only listed
    (`browse_library`) are read back from its output.
    """
    known: dict[str, dict] = {}
    refs: list[str] = []
    for msg in messages or []:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") in _CITATION_PARTS:
                for c in (part.get("data") or {}).get("items") or []:
                    if isinstance(c, dict) and c.get("item_id"):
                        known.setdefault(c["item_id"], c)
            elif isinstance(part.get("output"), str):
                refs += _TOOL_ITEM_RE.findall(part["output"])
    refs = [r for r in dict.fromkeys(refs) if not library.match_item_id(r, known)]
    listed = ChatDeps()
    for item in library.items_by_ref(refs):
        listed.know_item(item)
    return {**listed.known, **known}


def user_message_times(
    messages: list | None, sent_at: float | int | None
) -> list[datetime | None]:
    """The send time of each user message, oldest first.

    A message's own `data-message-time` part wins (the browser stamps it at the
    end of the turn and saves it with the thread). The latest message has no
    stamp yet, so it takes the request's `sent_at` — the very time the browser
    stamps it with later, so the model sees the same text on every later turn
    and the prompt cache holds. Falls back to the server clock; None where an
    older message was never stamped (threads from before stamping).
    """
    users = [
        m for m in messages or [] if isinstance(m, dict) and m.get("role") == "user"
    ]
    times: list[datetime | None] = []
    for i, msg in enumerate(users):
        ms = next(
            (
                (p.get("data") or {}).get("ms")
                for p in msg.get("parts") or []
                if isinstance(p, dict) and p.get("type") == MESSAGE_TIME_PART
            ),
            None,
        )
        if ms is None and i == len(users) - 1:
            ms = sent_at
        times.append(_from_epoch_ms(ms))
    if users and times[-1] is None:
        times[-1] = datetime.now(UTC)
    return times


def _from_epoch_ms(ms: object) -> datetime | None:
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_tz(name: object) -> tzinfo | None:
    """An IANA zone from the browser; None (→ the server's zone) when absent or
    unknown."""
    if not isinstance(name, str) or not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def model_settings_from_filters(filters: dict | None) -> dict | None:
    """Per-request model settings for the chat's `filters.thinking` level
    (minimal|low|medium|high), or the chat model's locked profile level. None —
    the model's default — when the level is missing/invalid or the provider has
    no thinking control."""
    return thinking_model_settings(chat_thinking((filters or {}).get("thinking")))


def item_instructions(item_id: str) -> str:
    """Per-run instructions for single-item (Reader) chat.

    Stuffs the item's metadata + summary + top comments + full transcript into
    the system instructions. Raises ValueError if the item doesn't exist (the
    route maps this to a 400).
    """
    item = library.get_item(item_id)
    if item is None:
        raise ValueError("Item not found.")
    stored = comments.list_comments(item_id)
    item["top_comments"] = stored["comments"] if stored else []
    return ITEM_CHAT_SYSTEM_PROMPT.format(context=format_item_context(item))
