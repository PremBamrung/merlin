"""The local LLM endpoint: Local/Cloud mode, reachability, probe and cooldown.

A local OpenAI-compatible server (LOCAL_LLM_BASE_URL) runs on a machine that
isn't always on. In Local mode (`llm_mode`, a runtime tunable switched from the
web UI) every ingest and chat call tries it first (`merlin.rag.model`'s
`LocalFirstModel`); when it can't be reached the call runs on the cloud provider
and the endpoint is skipped for `local_cooldown_seconds` — or until the probe
sees it answer again, whichever comes first.

The probe is `GET {base}/models` with a short timeout: it never runs the model,
so it can't wake or load anything. It runs in a background thread while Local
mode is on, and once right away when the mode is switched to Local.

State is in-process (one uvicorn worker), guarded by a lock: ingest runs in
worker threads and chat on the event loop.
"""

from __future__ import annotations

from datetime import UTC, datetime
import threading
import time

import httpx

from merlin.config import settings
from merlin.core import tunables
from merlin.core.logging import logger

MODES = ("cloud", "local")
PROBE_TIMEOUT = 2.0

_lock = threading.Lock()
_down_until = 0.0  # epoch seconds; local is skipped until then
_reachable: bool | None = None  # last known (None = never checked)
_last_checked: float | None = None
_last_error: str | None = None
_context_window: int | None = None  # the served model's, from the probe
_probe_started = False


def configured() -> bool:
    return settings.local_llm_configured


def mode() -> str:
    value = tunables.get("llm_mode")
    return value if value in MODES else "cloud"


def local_mode() -> bool:
    """Local mode is selected and there is an endpoint to use."""
    return configured() and mode() == "local"


def cooling_down() -> bool:
    with _lock:
        return time.time() < _down_until


def use_local() -> bool:
    """Whether the next call should try the local endpoint."""
    return local_mode() and not cooling_down()


def model_name() -> str:
    return settings.local_llm_model.strip()


def mark_down(reason: str) -> None:
    """The endpoint failed: skip it for the cooldown."""
    global _down_until, _reachable, _last_checked, _last_error
    seconds = tunables.get("local_cooldown_seconds")
    with _lock:
        was_down = time.time() < _down_until
        _down_until = time.time() + max(int(seconds or 0), 0)
        _reachable = False
        _last_checked = time.time()
        _last_error = reason[:300]
    if not was_down:
        logger.warning(
            f"local LLM unreachable ({reason}); using the cloud for {seconds}s"
        )


def mark_up() -> None:
    """The endpoint answered: use it again (ends any cooldown)."""
    global _down_until, _reachable, _last_checked, _last_error
    with _lock:
        was_down = _reachable is False
        _down_until = 0.0
        _reachable = True
        _last_checked = time.time()
        _last_error = None
    if was_down:
        logger.info("local LLM reachable again; back on local")


def reset() -> None:
    """Forget all state (tests)."""
    global _down_until, _reachable, _last_checked, _last_error, _context_window
    with _lock:
        _down_until, _reachable, _last_checked, _last_error = 0.0, None, None, None
        _context_window = None


def probe() -> bool:
    """Check the endpoint now (`GET /models`); updates the state. True if it
    answered and serves the configured model."""
    if not configured():
        return False
    url = settings.local_llm_base_url.rstrip("/") + "/models"
    headers = (
        {"Authorization": f"Bearer {settings.local_llm_api_key}"}
        if settings.local_llm_api_key
        else {}
    )
    try:
        resp = httpx.get(url, headers=headers, timeout=PROBE_TIMEOUT)
    except Exception as exc:  # connection refused, timeout, DNS…
        mark_down(_short(exc))
        return False
    if resp.status_code != 200:
        mark_down(f"HTTP {resp.status_code}: {_body_message(resp)}")
        return False
    try:
        listed = [m for m in resp.json().get("data") or [] if isinstance(m, dict)]
    except Exception:
        listed = []
    ids = {m.get("id") for m in listed}
    if ids and model_name() not in ids:
        mark_down(f"model {model_name()!r} not served (has: {', '.join(sorted(ids))})")
        return False
    _remember_context_window(
        next((m for m in listed if m.get("id") == model_name()), None)
    )
    mark_up()
    return True


def _remember_context_window(entry: dict | None) -> None:
    """Keep the model's context window when the server reports one
    (`context_length`, or llama.cpp-style `meta.n_ctx`)."""
    global _context_window
    if not entry:
        return
    meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
    for value in (entry.get("context_length"), meta.get("n_ctx")):
        if isinstance(value, int) and value > 0:
            with _lock:
                _context_window = value
            return


def context_window() -> int | None:
    """The local model's context window (from the last good probe), or None."""
    with _lock:
        return _context_window


def status() -> dict:
    """What the UI shows: the mode, whether local is reachable, and which
    endpoint calls go to right now ("local" | "fallback" | "cloud")."""
    with _lock:
        down_until, reachable = _down_until, _reachable
        checked, error = _last_checked, _last_error
    current = mode()
    cooling = time.time() < down_until
    if current == "local" and configured():
        active = "fallback" if cooling else "local"
    else:
        active = "cloud"
    return {
        "mode": current,
        "active": active,
        "local": {
            "configured": configured(),
            "model": model_name() or None,
            "context_window": context_window(),
            "base_url": settings.local_llm_base_url.strip() or None,
            "reachable": reachable,
            "down_until": _iso(down_until) if cooling else None,
            "last_checked": _iso(checked) if checked else None,
            "error": error,
        },
        "cooldown_seconds": tunables.get("local_cooldown_seconds"),
    }


def start_probe_thread() -> None:
    """Probe every LOCAL_LLM_PROBE_INTERVAL seconds while Local mode is on.

    One daemon thread per process; does nothing when no endpoint is configured.
    """
    global _probe_started
    if _probe_started or not configured():
        return
    _probe_started = True

    def _run() -> None:
        while True:
            try:
                if local_mode():
                    probe()
            except Exception:  # never let the probe crash anything
                logger.warning("local LLM probe failed", exc_info=True)
            time.sleep(max(settings.local_llm_probe_interval, 5.0))

    threading.Thread(target=_run, name="local-llm-probe", daemon=True).start()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _short(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {text}"[:300]


def _body_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:200]
    except Exception:
        pass
    return resp.text[:200]
