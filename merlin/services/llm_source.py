"""Local/Cloud LLM source — the rail toggle and the Settings page's status.

Wraps `merlin.core.local_llm` for the API: the current mode, whether the local
endpoint is reachable, and which endpoint calls go to right now. Returns plain
dicts.
"""

from __future__ import annotations

from merlin.core import local_llm, tunables


def status() -> dict:
    return local_llm.status()


def set_mode(mode: str) -> dict:
    """Switch Local/Cloud (saved like any Settings knob, applies from the next
    request). Switching to Local checks the endpoint right away, so the status
    that comes back is current. Raises ValueError for an unknown mode, or for
    Local when no endpoint is configured."""
    mode = tunables.validate("llm_mode", mode)
    if mode == "local" and not local_llm.configured():
        raise ValueError(
            "No local LLM is configured (set LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL)."
        )
    tunables.update({"llm_mode": mode})
    if mode == "local":
        local_llm.probe()
    return local_llm.status()


def probe() -> dict:
    """Check the local endpoint now (ends a cooldown early if it answers)."""
    local_llm.probe()
    return local_llm.status()


def start_probe() -> None:
    """Start the background probe (once per process; no-op when unconfigured)."""
    local_llm.start_probe_thread()


def local_context_window() -> int | None:
    return local_llm.context_window()
