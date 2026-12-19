"""Runtime-tunable settings: env defaults, overridable from the Settings page.

A small, fixed set of behaviour knobs (thinking levels, the chat search budget,
model aliases) that are worth changing without a redeploy. Each knob's default
is its env value from `merlin.config.settings`; an override saved from the UI
lives in the `app_state` table under one key and wins until it's reset.

Infrastructure and secrets (API keys, base URLs, the provider) are deliberately
NOT here — they stay env-only.

Reads go to SQLite every time (one primary-key lookup — cheap, and never stale
across workers). If the DB isn't reachable (no migrations yet, a unit test
without a schema), every knob falls back to its env default.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from merlin.config import settings
from merlin.core.logging import logger

THINKING_LEVELS = ("minimal", "low", "medium", "high")

# What a per-model thinking profile can set. The ingest model's profile drives
# summarize/classify/discover; the chat model's drives search_step and "chat",
# which locks both composers (library chat and the Reader) to one level.
INGEST_TASKS = ("summarize", "classify", "discover")
CHAT_TASKS = ("search_step", "chat")
PROFILE_TASKS = INGEST_TASKS + CHAT_TASKS
MAX_CONCURRENCY = 64

# Library chat's first step of each turn — deciding what to search — runs at no
# more than this level by default; only steps with tool results in hand (judging
# them, writing the answer) use the composer's level. Each Gemini Flash step at
# medium cost ~4s more than at low (measured 2026-11-02 via the proxy: median
# first text 1.6s at low vs 5.7s at medium), paid per step of the tool loop.
DEFAULT_SEARCH_STEP_THINKING = "low"

_STATE_KEY = "settings"


@dataclass(frozen=True)
class Tunable:
    key: str
    # "thinking" | "int" | "float" | "model" | "profiles" (model → task →
    # level) | "limits" (model → max requests in flight) | "mode" (cloud|local)
    kind: str
    default: Callable[[], Any]
    min: float | None = None
    max: float | None = None


TUNABLES: dict[str, Tunable] = {
    t.key: t
    for t in (
        Tunable(
            "summarize_thinking", "thinking", lambda: settings.ingest_thinking_level
        ),
        Tunable(
            "classify_thinking", "thinking", lambda: settings.classify_thinking_level
        ),
        Tunable(
            "discover_thinking", "thinking", lambda: settings.discover_thinking_level
        ),
        Tunable(
            "search_step_thinking", "thinking", lambda: DEFAULT_SEARCH_STEP_THINKING
        ),
        Tunable(
            "chat_max_requests",
            "int",
            lambda: settings.chat_max_requests,
            min=1,
            max=50,
        ),
        Tunable("chat_model", "model", lambda: settings.chat_model_name),
        # Groups of takes: cosine thresholds on the stored item vectors, plus
        # the smallest group the home page suggests (services/groups.py).
        Tunable(
            "group_threshold",
            "float",
            lambda: settings.group_threshold,
            min=0.5,
            max=0.99,
        ),
        Tunable(
            "related_threshold",
            "float",
            lambda: settings.related_threshold,
            min=0.5,
            max=0.99,
        ),
        Tunable(
            "group_min_items", "int", lambda: settings.group_min_items, min=2, max=20
        ),
        Tunable("ingest_model", "model", lambda: settings.ingest_model_name),
        # Local/Cloud: whether ingest + chat try the local LLM endpoint first
        # (merlin.core.local_llm). Switched from the rail's toggle.
        Tunable("llm_mode", "mode", lambda: "cloud"),
        # Seconds on the cloud after the local endpoint fails (the probe ends it
        # early when the endpoint answers again).
        Tunable(
            "local_cooldown_seconds",
            "int",
            lambda: settings.local_llm_cooldown_seconds,
            min=30,
            max=3600,
        ),
        # Per-model thinking profiles and concurrency caps (MODEL_THINKING /
        # MODEL_MAX_CONCURRENCY). An override replaces the whole map.
        Tunable("model_thinking", "profiles", lambda: settings.model_thinking),
        Tunable(
            "model_max_concurrency", "limits", lambda: settings.model_max_concurrency
        ),
        # Derived, not shown as a knob: the context window of an overridden chat
        # model (looked up when it's picked), so the context meter stays right.
        Tunable(
            "chat_context_window",
            "int",
            lambda: settings.chat_context_window,
            min=0,
            max=100_000_000,
        ),
    )
}


def overrides() -> dict[str, Any]:
    """The saved overrides (`{}` when none, or when the DB isn't available)."""
    from merlin.db.engine import get_db
    from merlin.db.repositories.app_state import AppStateRepository

    try:
        with get_db() as session:
            raw = AppStateRepository.get(session, _STATE_KEY)
    except Exception as exc:  # no schema yet, DB unreachable — use env defaults
        logger.debug(f"tunables: overrides unavailable ({exc}); using env defaults")
        return {}
    return {k: v for k, v in (raw or {}).items() if k in TUNABLES}


def default(key: str) -> Any:
    return TUNABLES[key].default()


def get(key: str) -> Any:
    """The effective value of `key`: its override if saved, else the env default."""
    return _effective(overrides(), key)


def _effective(saved: dict[str, Any], key: str) -> Any:
    return saved[key] if key in saved else default(key)


def active_model(role: str, saved: dict[str, Any] | None = None) -> str:
    """The model that runs `role` ("chat_model" | "ingest_model") right now:
    the local model while Local mode is using it, else the saved/env alias."""
    from merlin.core import local_llm  # local_llm reads tunables

    if local_llm.use_local():
        return local_llm.model_name()
    return _effective(overrides() if saved is None else saved, role)


def _active_profile(saved: dict[str, Any], task: str) -> tuple[str, dict]:
    """(model, its thinking profile) for the model that runs `task`."""
    model = active_model("chat_model" if task in CHAT_TASKS else "ingest_model", saved)
    profiles = _effective(saved, "model_thinking") or {}
    profile = profiles.get(model) if isinstance(profiles, dict) else None
    return model, profile if isinstance(profile, dict) else {}


def profile_level(task: str) -> str | None:
    """The level the active model's profile sets for `task`, or None when it
    has no profile or the profile leaves `task` out. "chat" is the composers'
    locked level (it has no knob of its own)."""
    _, profile = _active_profile(overrides(), task)
    level = str(profile.get(task) or "").strip().lower()
    return level if level in THINKING_LEVELS else None


def thinking(task: str) -> str:
    """The effective thinking level for an ingest task or the search step: the
    active model's profile wins over the Settings-page knob."""
    saved = overrides()
    _, profile = _active_profile(saved, task)
    level = str(profile.get(task) or "").strip().lower()
    return level if level in THINKING_LEVELS else _effective(saved, f"{task}_thinking")


def max_concurrency(model: str) -> int | None:
    """The cap on `model`'s requests in flight, or None for no cap."""
    limits = get("model_max_concurrency") or {}
    cap = limits.get(model) if isinstance(limits, dict) else None
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        return None
    return cap


def validate(key: str, value: Any) -> Any:
    """`value` normalised for `key`; raises ValueError if it isn't valid."""
    t = TUNABLES.get(key)
    if t is None:
        raise ValueError(f"Unknown setting: {key}")
    if t.kind == "thinking":
        level = str(value).strip().lower() if isinstance(value, str) else None
        if level not in THINKING_LEVELS:
            raise ValueError(f"{key} must be one of {', '.join(THINKING_LEVELS)}.")
        return level
    if t.kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be a whole number.")
        if (t.min is not None and value < t.min) or (
            t.max is not None and value > t.max
        ):
            raise ValueError(f"{key} must be between {t.min} and {t.max}.")
        return value
    if t.kind == "float":
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{key} must be a number.")
        value = float(value)
        if (t.min is not None and value < t.min) or (
            t.max is not None and value > t.max
        ):
            raise ValueError(f"{key} must be between {t.min} and {t.max}.")
        return value
    if t.kind == "profiles":
        return _validate_profiles(key, value)
    if t.kind == "limits":
        return _validate_limits(key, value)
    if t.kind == "mode":
        mode = value.strip().lower() if isinstance(value, str) else None
        if mode not in ("cloud", "local"):
            raise ValueError(f"{key} must be cloud or local.")
        return mode
    # model
    return _model_name(key, value)


def _model_name(key: str, value: Any) -> str:
    name = value.strip() if isinstance(value, str) else ""
    if not name or len(name) > 200:
        raise ValueError(f"{key} must be a model name.")
    return name


def _validate_profiles(key: str, value: Any) -> dict[str, dict[str, str]]:
    """model → {task: level}; tasks from PROFILE_TASKS, levels from
    THINKING_LEVELS. A model with no levels left is dropped."""
    if not isinstance(value, dict):
        raise ValueError(f"{key} must map model names to thinking levels.")
    out: dict[str, dict[str, str]] = {}
    for model, profile in value.items():
        name = _model_name(key, model)
        if not isinstance(profile, dict):
            raise ValueError(f"{key}: {name} must map tasks to thinking levels.")
        levels = {}
        for task, level in profile.items():
            if task not in PROFILE_TASKS:
                raise ValueError(
                    f"{key}: unknown task {task!r} (one of {', '.join(PROFILE_TASKS)})."
                )
            lvl = level.strip().lower() if isinstance(level, str) else None
            if lvl not in THINKING_LEVELS:
                raise ValueError(
                    f"{key}: {name}.{task} must be one of {', '.join(THINKING_LEVELS)}."
                )
            levels[task] = lvl
        if levels:
            out[name] = levels
    return out


def _validate_limits(key: str, value: Any) -> dict[str, int]:
    """model → max requests in flight (1–MAX_CONCURRENCY)."""
    if not isinstance(value, dict):
        raise ValueError(f"{key} must map model names to whole numbers.")
    out: dict[str, int] = {}
    for model, cap in value.items():
        name = _model_name(key, model)
        if isinstance(cap, bool) or not isinstance(cap, int):
            raise ValueError(f"{key}: {name} must be a whole number.")
        if not 1 <= cap <= MAX_CONCURRENCY:
            raise ValueError(f"{key}: {name} must be between 1 and {MAX_CONCURRENCY}.")
        out[name] = cap
    return out


def update(patch: dict[str, Any]) -> dict[str, Any]:
    """Apply `patch` (key → value, or None to reset to default) atomically.

    Every value is validated before anything is written; returns the new
    overrides.
    """
    from merlin.db.engine import get_db
    from merlin.db.repositories.app_state import AppStateRepository

    cleaned = {
        k: (None if v is None else validate(k, v)) for k, v in (patch or {}).items()
    }
    with get_db() as session:
        current = {
            k: v
            for k, v in (AppStateRepository.get(session, _STATE_KEY) or {}).items()
            if k in TUNABLES
        }
        for k, v in cleaned.items():
            if v is None:
                current.pop(k, None)
            else:
                current[k] = v
        AppStateRepository.set(session, _STATE_KEY, current)
    return current


def reset_all() -> None:
    """Drop every override (tests; a "reset everything" action)."""
    from merlin.db.engine import get_db
    from merlin.db.repositories.app_state import AppStateRepository

    with get_db() as session:
        AppStateRepository.set(session, _STATE_KEY, {})
