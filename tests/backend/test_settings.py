"""Settings page — runtime-tunable knobs (env defaults + app_state overrides).

Covers the endpoints (read, override, reset, validation), the proxy model list,
and that each knob actually changes behaviour. No network: the proxy's
/v1/models is stubbed and chat runs on a scripted FunctionModel.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


@pytest.fixture
def litellm(monkeypatch):
    """Switch the process to the LiteLLM provider (model cache cleared)."""
    from merlin.rag import model as model_mod

    monkeypatch.setattr("merlin.config.settings.llm_provider", "litellm")
    monkeypatch.setattr("merlin.config.settings.litellm_base_url", "http://omv:4000/v1")
    monkeypatch.setattr("merlin.config.settings.litellm_api_key", "sk-merlin")
    monkeypatch.setattr("merlin.config.settings.chat_model", "")
    model_mod.clear_model_cache()
    yield
    model_mod.clear_model_cache()


_PROXY_MODELS = {
    "data": [
        {"id": "gemini-3.8-flash", "mode": "chat", "max_input_tokens": 1_048_576},
        {"id": "gemini-4-argon", "mode": "chat", "max_input_tokens": 2_000_000},
        {"id": "gemini-web-search", "mode": "chat", "max_input_tokens": 1_048_576},
        {"id": "text-embedder", "mode": "embedding"},
    ]
}


@pytest.fixture
def proxy_models(monkeypatch):
    """Stub the proxy's GET /v1/models; records the URL and headers it got."""
    seen: dict = {}

    def fake_get(url, headers=None, timeout=None):
        seen["url"], seen["headers"] = url, headers or {}
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: _PROXY_MODELS
        )

    monkeypatch.setattr("merlin.services.app_settings.httpx.get", fake_get)
    return seen


def _knob(page: dict, key: str) -> dict:
    for section in page["sections"]:
        for item in section["settings"]:
            if item["key"] == key:
                return item
    raise KeyError(key)


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #


def test_get_settings_defaults_come_from_env(client, monkeypatch):
    monkeypatch.setattr("merlin.config.settings.classify_thinking_level", "minimal")
    monkeypatch.setattr("merlin.config.settings.chat_max_requests", 20)

    page = client.get("/api/settings").json()

    assert [s["id"] for s in page["sections"]] == [
        "source",
        "thinking",
        "chat",
        "models",
        "profiles",
        "grouping",
    ]
    classify = _knob(page, "classify_thinking")
    assert classify == {
        "key": "classify_thinking",
        "kind": "thinking",
        "value": "minimal",
        "default": "minimal",
        "overridden": False,
        "min": None,
        "max": None,
        "options": ["minimal", "low", "medium", "high"],
        "profile": None,
    }
    assert _knob(page, "search_step_thinking")["value"] == "low"
    budget = _knob(page, "chat_max_requests")
    assert (budget["value"], budget["min"], budget["max"]) == (20, 1, 50)
    # The derived context window is not a visible knob.
    with pytest.raises(KeyError):
        _knob(page, "chat_context_window")
    assert page["thinking_supported"] is False  # tests default to OpenRouter


def test_override_then_reset(client):
    page = client.patch(
        "/api/settings", json={"summarize_thinking": "HIGH", "chat_max_requests": 7}
    ).json()
    knob = _knob(page, "summarize_thinking")
    assert (knob["value"], knob["overridden"]) == ("high", True)
    assert _knob(page, "chat_max_requests")["value"] == 7

    # It persists across reads, and a null resets just that knob.
    page = client.patch("/api/settings", json={"summarize_thinking": None}).json()
    knob = _knob(page, "summarize_thinking")
    assert knob["overridden"] is False and knob["value"] == knob["default"]
    assert _knob(client.get("/api/settings").json(), "chat_max_requests")["value"] == 7


@pytest.mark.parametrize(
    "patch",
    [
        {"classify_thinking": "max"},
        {"classify_thinking": 3},
        {"chat_max_requests": 0},
        {"chat_max_requests": 51},
        {"chat_max_requests": "ten"},
        {"chat_model": "   "},
        {"nope": "low"},
        {"chat_context_window": 5},
    ],
)
def test_invalid_patch_is_rejected_and_writes_nothing(client, patch):
    resp = client.patch("/api/settings", json={"summarize_thinking": "high", **patch})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_input"
    # All-or-nothing: the valid key in the same patch was not saved either.
    page = client.get("/api/settings").json()
    assert _knob(page, "summarize_thinking")["overridden"] is False


# --------------------------------------------------------------------------- #
# Proxy model list + the chat model's context window
# --------------------------------------------------------------------------- #


def test_models_list_filters_web_search_and_non_chat(client, litellm, proxy_models):
    body = client.get("/api/settings/models").json()
    assert body == {
        "available": True,
        "models": [
            {"id": "gemini-3.8-flash", "context_window": 1_048_576},
            {"id": "gemini-4-argon", "context_window": 2_000_000},
        ],
    }
    assert proxy_models["url"] == "http://omv:4000/v1/models"
    assert proxy_models["headers"] == {"Authorization": "Bearer sk-merlin"}


def test_models_unavailable_off_litellm_or_when_proxy_fails(client, monkeypatch):
    assert client.get("/api/settings/models").json() == {
        "available": False,
        "models": [],
    }

    monkeypatch.setattr("merlin.config.settings.llm_provider", "litellm")
    monkeypatch.setattr("merlin.config.settings.litellm_base_url", "http://omv:4000/v1")

    def boom(*a, **k):
        raise OSError("unreachable")

    monkeypatch.setattr("merlin.services.app_settings.httpx.get", boom)
    assert client.get("/api/settings/models").json()["available"] is False


def test_picking_chat_model_records_its_context_window(
    client, litellm, proxy_models, monkeypatch
):
    from merlin.core import tunables

    monkeypatch.setattr("merlin.config.settings.chat_context_window", 123)
    client.patch("/api/settings", json={"chat_model": "gemini-4-argon"})
    assert tunables.get("chat_context_window") == 2_000_000

    client.patch("/api/settings", json={"chat_model": None})
    assert tunables.get("chat_context_window") == 123  # back to env


# --------------------------------------------------------------------------- #
# Each knob changes behaviour
# --------------------------------------------------------------------------- #


def test_model_and_summarise_level_overrides_reach_the_builders(client, litellm):
    from merlin.knowledge_sources.plugins.youtube.summarizer import VideoSummarizer
    from merlin.rag.model import build_chat_model, build_ingest_model

    client.patch(
        "/api/settings",
        json={
            "chat_model": "gemini-4-argon",
            "ingest_model": "gemini-4-argon",
            "summarize_thinking": "high",
        },
    )
    assert build_chat_model().model_name == "gemini-4-argon"
    ingest = build_ingest_model()
    assert ingest.model_name == "gemini-4-argon"
    assert ingest.settings["openai_reasoning_effort"] == "high"
    # The summarizer resolves its model per call, so a change applies at once.
    summarizer = VideoSummarizer()
    assert summarizer.model.model_name == "gemini-4-argon"
    client.patch("/api/settings", json={"ingest_model": None})
    assert summarizer.model.model_name == "gemini-3.8-flash"


@pytest.mark.parametrize(
    "surface,key",
    [("classify", "classify_thinking"), ("discover", "discover_thinking")],
)
def test_structured_calls_follow_their_override(client, monkeypatch, surface, key):
    from pydantic import BaseModel
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from merlin.services import classify

    class Out(BaseModel):
        ok: bool

    levels: list = []

    def fake_build(level=None):
        levels.append(level)
        return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart('{"ok":1}')]))

    monkeypatch.setattr("merlin.rag.model.build_ingest_model", fake_build)
    monkeypatch.setattr("merlin.services.usage.record", lambda **k: None)

    client.patch("/api/settings", json={key: "high"})
    classify._run_structured(Out, "sys", "user", surface=surface)
    assert levels == ["high"]


def _search_then_answer_recording(efforts: list):
    from pydantic_ai.messages import ModelRequest, ToolReturnPart
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    async def stream_fn(messages, info):
        efforts.append((info.model_settings or {}).get("openai_reasoning_effort"))
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(
            isinstance(p, ToolReturnPart) for p in last.parts
        ):
            yield "answer"
        else:
            yield {
                0: DeltaToolCall(
                    name="search_library",
                    json_args=json.dumps({"query": "moats"}),
                    tool_call_id="call-1",
                )
            }

    return FunctionModel(stream_function=stream_fn)


def test_search_step_level_override(client, monkeypatch, litellm):
    efforts: list = []
    monkeypatch.setattr(
        "merlin.services.chat.build_chat_model",
        lambda: _search_then_answer_recording(efforts),
    )
    client.patch("/api/settings", json={"search_step_thinking": "minimal"})

    body = {
        "id": "conv-1",
        "trigger": "submit-message",
        "messages": [
            {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "moats?"}]}
        ],
        "filters": {"thinking": "medium"},
    }
    assert client.post("/api/chat", json=body).status_code == 200
    assert efforts == ["minimal", "medium"]


def test_search_budget_override(client):
    from merlin.rag import agent

    client.patch("/api/settings", json={"chat_max_requests": 2})
    assert agent._over_budget(SimpleNamespace(run_step=2)) is False
    assert agent._over_budget(SimpleNamespace(run_step=3)) is True


def test_tunables_fall_back_to_env_without_a_db(monkeypatch):
    from merlin.core import tunables

    def broken():
        raise RuntimeError("no db")

    monkeypatch.setattr("merlin.db.engine.get_db", broken)
    monkeypatch.setattr("merlin.config.settings.chat_max_requests", 9)
    assert tunables.overrides() == {}
    assert tunables.get("chat_max_requests") == 9


# --------------------------------------------------------------------------- #
# Per-model thinking profiles + concurrency caps
# --------------------------------------------------------------------------- #

_QWEN = "strata-qwen4-35b"
_QWEN_PROFILE = {
    "summarize": "high",
    "classify": "low",
    "discover": "high",
    "search_step": "high",
    "chat": "high",
}


def test_profiles_default_from_env_and_validate(client, monkeypatch):
    monkeypatch.setattr(
        "merlin.config.settings.model_thinking", {_QWEN: {"classify": "low"}}
    )
    monkeypatch.setattr("merlin.config.settings.model_max_concurrency", {_QWEN: 1})
    page = client.get("/api/settings").json()
    assert page["profile_tasks"] == [
        "summarize",
        "classify",
        "discover",
        "search_step",
        "chat",
    ]
    profiles = _knob(page, "model_thinking")
    assert (profiles["kind"], profiles["value"]) == (
        "profiles",
        {_QWEN: {"classify": "low"}},
    )
    limits = _knob(page, "model_max_concurrency")
    assert (limits["kind"], limits["value"], limits["max"]) == (
        "limits",
        {_QWEN: 1},
        64,
    )

    # An override replaces the whole map; levels are normalised, empty
    # profiles dropped.
    page = client.patch(
        "/api/settings",
        json={"model_thinking": {_QWEN: {"summarize": "HIGH"}, "other": {}}},
    ).json()
    assert _knob(page, "model_thinking")["value"] == {_QWEN: {"summarize": "high"}}

    for bad in (
        {"model_thinking": {_QWEN: {"summarize": "xhigh"}}},
        {"model_thinking": {_QWEN: {"translate": "low"}}},
        {"model_thinking": {_QWEN: "high"}},
        {"model_thinking": "high"},
        {"model_max_concurrency": {_QWEN: 0}},
        {"model_max_concurrency": {_QWEN: 65}},
        {"model_max_concurrency": {_QWEN: "one"}},
        {"model_max_concurrency": {"  ": 1}},
    ):
        resp = client.patch("/api/settings", json=bad)
        assert resp.status_code == 400, bad
        assert resp.json()["error"]["code"] == "invalid_input"


def test_ingest_profile_wins_over_knobs_only_while_its_model_is_active(
    client, litellm, monkeypatch
):
    from merlin.core import tunables
    from merlin.rag.model import build_ingest_model

    client.patch(
        "/api/settings",
        json={
            "model_thinking": {_QWEN: _QWEN_PROFILE},
            "summarize_thinking": "minimal",
            "classify_thinking": "medium",
        },
    )
    # Not the active model yet: the knobs apply.
    assert build_ingest_model().settings["openai_reasoning_effort"] == "minimal"
    assert tunables.thinking("classify") == "medium"
    page = client.get("/api/settings").json()
    assert _knob(page, "summarize_thinking")["profile"] is None

    client.patch("/api/settings", json={"ingest_model": _QWEN})
    assert build_ingest_model().settings["openai_reasoning_effort"] == "high"
    assert tunables.thinking("classify") == "low"
    assert tunables.thinking("discover") == "high"
    page = client.get("/api/settings").json()
    assert _knob(page, "summarize_thinking")["profile"] == {
        "model": _QWEN,
        "level": "high",
    }
    # The knob keeps its own saved value underneath.
    assert _knob(page, "summarize_thinking")["value"] == "minimal"
    # search_step follows the chat model, which is still the default.
    assert _knob(page, "search_step_thinking")["profile"] is None


def test_profile_reaches_classify_and_discover_calls(client, monkeypatch):
    from pydantic import BaseModel
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from merlin.services import classify

    class Out(BaseModel):
        ok: bool

    levels: list = []

    def fake_build(level=None):
        levels.append(level)
        return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart('{"ok":1}')]))

    monkeypatch.setattr("merlin.rag.model.build_ingest_model", fake_build)
    monkeypatch.setattr("merlin.services.usage.record", lambda **k: None)
    client.patch(
        "/api/settings",
        json={"ingest_model": _QWEN, "model_thinking": {_QWEN: _QWEN_PROFILE}},
    )
    for surface in ("classify", "discover", "group_name"):
        classify._run_structured(Out, "sys", "user", surface=surface)
    assert levels == ["low", "high", "high"]


def _chat_body(thinking: str) -> dict:
    return {
        "id": "conv-1",
        "trigger": "submit-message",
        "messages": [
            {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "moats?"}]}
        ],
        "filters": {"thinking": thinking},
    }


def test_chat_profile_locks_the_composer_and_search_step(client, monkeypatch, litellm):
    efforts: list = []
    monkeypatch.setattr(
        "merlin.services.chat.build_chat_model",
        lambda: _search_then_answer_recording(efforts),
    )
    client.patch(
        "/api/settings",
        json={
            "chat_model": _QWEN,
            "model_thinking": {_QWEN: _QWEN_PROFILE},
            "search_step_thinking": "minimal",
        },
    )
    assert client.get("/api/health").json()["chat_thinking_lock"] == {
        "model": _QWEN,
        "level": "high",
    }
    # The composer asked for medium: the profile runs both steps at high.
    assert client.post("/api/chat", json=_chat_body("medium")).status_code == 200
    assert efforts == ["high", "high"]

    # The Reader's composer is locked too.
    from merlin.services import chat

    settings = chat.model_settings_from_filters({"thinking": "minimal"})
    assert settings == {"openai_reasoning_effort": "high"}


def test_no_chat_lock_without_a_profile_or_off_litellm(client, monkeypatch):
    assert client.get("/api/health").json()["chat_thinking_lock"] is None
    # A profile on a model that isn't the chat model doesn't lock anything.
    client.patch("/api/settings", json={"model_thinking": {_QWEN: _QWEN_PROFILE}})
    from merlin.services import chat

    assert chat.chat_thinking("low") == "low"
    # Off LiteLLM there's no thinking control, so no lock is reported.
    client.patch("/api/settings", json={"chat_model": _QWEN})
    assert client.get("/api/health").json()["chat_thinking_lock"] is None


def test_capped_model_runs_one_request_at_a_time_across_threads(monkeypatch):
    """Two ingest threads (each its own event loop) and a cap of 1: the second
    request waits for the first to finish."""
    import asyncio
    import threading
    import time

    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from merlin.rag import model as model_mod

    monkeypatch.setattr(model_mod, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr("merlin.config.settings.model_max_concurrency", {"m": 1})
    active, peak = 0, 0
    lock = threading.Lock()

    async def slow(messages, info):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        await asyncio.sleep(0.1)
        with lock:
            active -= 1
        return ModelResponse(parts=[TextPart("ok")])

    base = FunctionModel(slow)
    capped = model_mod._capped(base, "m")
    assert isinstance(capped, model_mod.CappedModel)
    assert model_mod._capped(base, "uncapped") is base

    agent = Agent(capped)
    started = time.monotonic()
    threads = [threading.Thread(target=agent.run_sync, args=("hi",)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1
    assert time.monotonic() - started >= 0.3


def test_capped_model_streams_and_releases(monkeypatch):
    import asyncio

    from pydantic_ai import Agent
    from pydantic_ai.models.function import FunctionModel

    from merlin.rag import model as model_mod

    monkeypatch.setattr("merlin.config.settings.model_max_concurrency", {"m": 1})

    async def stream_fn(messages, info):
        yield "hel"
        yield "lo"

    capped = model_mod._capped(FunctionModel(stream_function=stream_fn), "m")

    async def run():
        out = []
        for _ in range(2):  # the slot is released after each stream
            async with Agent(capped).run_stream("hi") as result:
                out.append(await result.get_output())
        return out

    assert asyncio.run(asyncio.wait_for(run(), 5)) == ["hello", "hello"]
    assert model_mod._slot("m", 1)._value == 1
