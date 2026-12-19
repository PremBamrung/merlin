"""Local/Cloud mode — the local LLM tried first, the cloud as fallback.

Covers `LocalFirstModel` (fallback, cooldown, streams, thinking mapping), the
probe (`merlin.core.local_llm`), the `/api/llm` endpoints, thinking profiles
following the model that runs, and usage labelled by the model that answered.

No network: both endpoints are FunctionModels and the probe's HTTP call is
stubbed.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

LOCAL = "qwen4"
BASE = "http://100.64.0.1:8080/v1"


@pytest.fixture
def local(monkeypatch):
    """A configured local endpoint, state reset, Local mode off."""
    from merlin.core import local_llm
    from merlin.rag import model as model_mod

    monkeypatch.setattr("merlin.config.settings.local_llm_base_url", BASE)
    monkeypatch.setattr("merlin.config.settings.local_llm_model", LOCAL)
    local_llm.reset()
    model_mod.clear_model_cache()
    yield local_llm
    local_llm.reset()
    model_mod.clear_model_cache()


def _local_mode():
    from merlin.core import tunables

    tunables.update({"llm_mode": "local"})


def _models(calls: list, name: str, *, fail: Exception | None = None, text="ok"):
    """A FunctionModel named `name` that records each call's model settings."""
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    def fn(messages, info):
        calls.append(dict(info.model_settings or {}))
        if fail is not None:
            raise fail
        return ModelResponse(parts=[TextPart(text)], model_name=name)

    async def stream_fn(messages, info):
        calls.append(dict(info.model_settings or {}))
        if fail is not None:
            raise fail
        yield text

    return FunctionModel(fn, stream_function=stream_fn, model_name=name)


def _unreachable():
    from pydantic_ai.exceptions import ModelAPIError

    return ModelAPIError(model_name=LOCAL, message="Connection error.")


def _run(model, settings=None) -> str:
    from pydantic_ai import Agent

    return Agent(model).run_sync("hi", model_settings=settings).output


# --------------------------------------------------------------------------- #
# LocalFirstModel
# --------------------------------------------------------------------------- #


def test_local_answers_while_reachable(local):
    from merlin.rag.model import LocalFirstModel

    _local_mode()
    lc, cc = [], []
    model = LocalFirstModel(_models(lc, LOCAL, text="local"), _models(cc, "gemini"))

    assert _run(model) == "local"
    assert len(lc) == 1 and cc == []
    assert local.status()["local"]["reachable"] is True


def test_unreachable_local_falls_back_and_cools_down(local):
    from merlin.rag.model import LocalFirstModel

    _local_mode()
    lc, cc = [], []
    model = LocalFirstModel(
        _models(lc, LOCAL, fail=_unreachable()), _models(cc, "gemini", text="cloud")
    )

    assert _run(model) == "cloud"
    status = local.status()
    assert status["active"] == "fallback"
    assert status["local"]["reachable"] is False
    assert "Connection error" in status["local"]["error"]

    # During the cooldown local isn't tried at all.
    assert _run(model) == "cloud"
    assert len(lc) == 1 and len(cc) == 2


def test_bad_request_falls_back_without_cooldown(local):
    from pydantic_ai.exceptions import ModelHTTPError

    from merlin.rag.model import LocalFirstModel

    _local_mode()
    lc, cc = [], []
    bad = ModelHTTPError(status_code=400, model_name=LOCAL, body="context too long")
    model = LocalFirstModel(_models(lc, LOCAL, fail=bad), _models(cc, "gemini"))

    assert _run(model) == "ok"
    assert len(cc) == 1
    assert local.status()["active"] == "local"  # no cooldown for a bad request


def test_other_errors_are_not_swallowed(local):
    from merlin.rag.model import LocalFirstModel

    _local_mode()
    model = LocalFirstModel(
        _models([], LOCAL, fail=RuntimeError("bug")), _models([], "gemini")
    )
    with pytest.raises(RuntimeError, match="bug"):
        _run(model)


def test_stream_falls_back_before_first_chunk(local):
    from pydantic_ai import Agent

    from merlin.rag.model import LocalFirstModel

    _local_mode()
    lc, cc = [], []
    model = LocalFirstModel(
        _models(lc, LOCAL, fail=_unreachable()), _models(cc, "gemini", text="cloud")
    )

    async def run():
        async with Agent(model).run_stream("hi") as result:
            return await result.get_output()

    assert asyncio.run(asyncio.wait_for(run(), 5)) == "cloud"
    assert len(lc) == 1 and len(cc) == 1
    assert local.cooling_down()


def test_thinking_levels_map_to_local_efforts(local, monkeypatch):
    from merlin.rag.model import LocalFirstModel

    _local_mode()
    lc, cc = [], []
    model = LocalFirstModel(_models(lc, LOCAL), _models(cc, "gemini"))

    _run(model, {"openai_reasoning_effort": "minimal"})
    assert lc[-1]["openai_reasoning_effort"] == "none"
    _run(model, {"openai_reasoning_effort": "medium"})
    assert lc[-1]["openai_reasoning_effort"] == "high"


def test_cloud_fallback_drops_effort_on_openrouter(local):
    from merlin.rag.model import LocalFirstModel

    _local_mode()
    cc = []
    model = LocalFirstModel(
        _models([], LOCAL, fail=_unreachable()), _models(cc, "deepseek")
    )
    _run(model, {"openai_reasoning_effort": "low"})
    assert "openai_reasoning_effort" not in cc[-1]


def test_cloud_fallback_keeps_effort_on_litellm(local, monkeypatch):
    from merlin.rag.model import LocalFirstModel

    monkeypatch.setattr("merlin.config.settings.llm_provider", "litellm")
    _local_mode()
    cc = []
    model = LocalFirstModel(
        _models([], LOCAL, fail=_unreachable()), _models(cc, "gemini")
    )
    _run(model, {"openai_reasoning_effort": "low"})
    assert cc[-1]["openai_reasoning_effort"] == "low"


def test_builders_wrap_only_in_local_mode(local, monkeypatch):
    from merlin.rag import model as model_mod

    monkeypatch.setattr("merlin.config.settings.openrouter_api_key", "sk-test")
    monkeypatch.setattr(
        "merlin.config.settings.openrouter_model_deployment", "deepseek/deepseek-v4"
    )
    assert not isinstance(model_mod.build_chat_model(), model_mod.LocalFirstModel)
    assert not isinstance(model_mod.build_ingest_model(), model_mod.LocalFirstModel)

    _local_mode()
    chat = model_mod.build_chat_model()
    ingest = model_mod.build_ingest_model("minimal")
    assert isinstance(chat, model_mod.LocalFirstModel)
    assert chat.local.model_name == LOCAL
    assert chat.cloud.model_name == "deepseek/deepseek-v4"
    # The local model carries the mapped level and the split timeouts.
    s = ingest.local.settings
    assert s["openai_reasoning_effort"] == "none"
    assert s["timeout"].connect == 3.0 and s["timeout"].read == 600.0
    assert ingest.local.client.max_retries == 0


def test_unconfigured_local_mode_stays_on_cloud(monkeypatch):
    from merlin.core import local_llm
    from merlin.rag import model as model_mod

    monkeypatch.setattr("merlin.config.settings.openrouter_api_key", "sk-test")
    monkeypatch.setattr("merlin.config.settings.openrouter_model_deployment", "ds")
    _local_mode()
    assert not local_llm.local_mode()
    assert not isinstance(model_mod.build_chat_model(), model_mod.LocalFirstModel)


# --------------------------------------------------------------------------- #
# Probe
# --------------------------------------------------------------------------- #


def _stub_get(monkeypatch, response=None, exc=None):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if exc is not None:
            raise exc
        return response

    monkeypatch.setattr("merlin.core.local_llm.httpx.get", fake_get)
    return calls


def _models_response(ids, status=200):
    data = [{"id": i, "context_length": 524288, "meta": {"n_ctx": 524288}} for i in ids]
    return httpx.Response(status, json={"object": "list", "data": data})


def test_probe_ends_cooldown_and_reads_context_window(local, monkeypatch):
    calls = _stub_get(monkeypatch, _models_response([LOCAL]))
    local.mark_down("boom")
    assert local.cooling_down()

    assert local.probe() is True
    assert calls == [f"{BASE}/models"]
    assert not local.cooling_down()
    assert local.context_window() == 524288


def test_probe_failures_start_cooldown(local, monkeypatch):
    _stub_get(monkeypatch, exc=httpx.ConnectError("refused"))
    assert local.probe() is False
    assert local.cooling_down()
    assert "ConnectError" in local.status()["local"]["error"]

    local.reset()
    _stub_get(
        monkeypatch,
        httpx.Response(403, json={"error": {"message": "Host not allowed"}}),
    )
    assert local.probe() is False
    assert local.status()["local"]["error"] == "HTTP 403: Host not allowed"

    local.reset()
    _stub_get(monkeypatch, _models_response(["other"]))
    assert local.probe() is False
    assert "not served" in local.status()["local"]["error"]


def test_cooldown_length_is_the_knob(local):
    from merlin.core import tunables

    tunables.update({"local_cooldown_seconds": 60})
    local.mark_down("x")
    left = time.time() + 60
    status = local.status()
    assert status["cooldown_seconds"] == 60
    assert status["local"]["down_until"] is not None
    assert abs(local._down_until - left) < 2


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #


def test_status_defaults_to_cloud(client, local):
    body = client.get("/api/llm/status").json()
    assert body["mode"] == "cloud"
    assert body["active"] == "cloud"
    assert body["local"]["configured"] is True
    assert body["local"]["model"] == LOCAL
    assert body["cooldown_seconds"] == 300


def test_switch_to_local_probes_right_away(client, local, monkeypatch):
    calls = _stub_get(monkeypatch, _models_response([LOCAL]))
    body = client.put("/api/llm/mode", json={"mode": "local"}).json()
    assert calls and body["mode"] == "local" and body["active"] == "local"
    assert body["local"]["reachable"] is True
    assert body["local"]["context_window"] == 524288

    body = client.put("/api/llm/mode", json={"mode": "cloud"}).json()
    assert body["mode"] == "cloud" and body["active"] == "cloud"


def test_switch_to_local_when_desktop_is_off(client, local, monkeypatch):
    _stub_get(monkeypatch, exc=httpx.ConnectTimeout("timed out"))
    body = client.put("/api/llm/mode", json={"mode": "local"}).json()
    assert body["mode"] == "local" and body["active"] == "fallback"


def test_probe_endpoint(client, local, monkeypatch):
    _stub_get(monkeypatch, _models_response([LOCAL]))
    local.mark_down("x")
    _local_mode()
    body = client.post("/api/llm/probe").json()
    assert body["active"] == "local"


def test_local_mode_needs_an_endpoint(client):
    resp = client.put("/api/llm/mode", json={"mode": "local"})
    assert resp.status_code == 400
    assert "LOCAL_LLM_BASE_URL" in resp.json()["error"]["message"]
    assert client.put("/api/llm/mode", json={"mode": "nas"}).status_code == 422


def test_local_mode_enables_thinking_control(client, local, monkeypatch):
    assert client.get("/api/health").json()["chat_thinking"] is False
    _stub_get(monkeypatch, _models_response([LOCAL]))
    client.put("/api/llm/mode", json={"mode": "local"})
    assert client.get("/api/health").json()["chat_thinking"] is True
    assert client.get("/api/settings").json()["thinking_supported"] is True


# --------------------------------------------------------------------------- #
# Thinking profiles follow the model that runs
# --------------------------------------------------------------------------- #


def test_profile_follows_local_then_cloud(local, monkeypatch):
    from merlin.core import tunables

    monkeypatch.setattr("merlin.config.settings.openrouter_model_deployment", "ds")
    tunables.update(
        {
            "model_thinking": {
                LOCAL: {"summarize": "high", "chat": "high"},
                "ds": {"summarize": "minimal"},
            }
        }
    )
    assert tunables.thinking("summarize") == "minimal"  # Cloud mode: ds

    _local_mode()
    assert tunables.active_model("ingest_model") == LOCAL
    assert tunables.thinking("summarize") == "high"
    assert tunables.profile_level("chat") == "high"

    local.mark_down("desktop off")  # falling back: the cloud's profile again
    assert tunables.active_model("ingest_model") == "ds"
    assert tunables.thinking("summarize") == "minimal"
    assert tunables.profile_level("chat") is None


# --------------------------------------------------------------------------- #
# Usage is labelled by the model that answered
# --------------------------------------------------------------------------- #


def test_usage_provider_and_cost(local):
    from merlin import llm_pricing
    from merlin.services import usage

    assert usage.provider_for(LOCAL) == "local"
    assert usage.provider_for("deepseek/deepseek-v4-flash") == "openrouter"
    assert llm_pricing.cost("local", LOCAL, input_tokens=1000, output_tokens=10) == 0.0


def test_local_chat_turn_is_free_and_skips_openrouter(local, monkeypatch):
    from sqlalchemy import text

    from merlin.db.engine import engine
    from merlin.services import usage

    def boom(*a, **k):
        raise AssertionError("OpenRouter must not be asked about a local turn")

    monkeypatch.setattr(usage, "fetch_openrouter_costs", boom)
    usage.record_chat_turn(
        model=LOCAL,
        generation_ids=["chatcmpl-1"],
        input_tokens=500,
        output_tokens=50,
    )
    with engine.connect() as conn:
        row = conn.execute(text("SELECT provider, cost_usd FROM llm_usage")).one()
    assert row == ("local", 0.0)
