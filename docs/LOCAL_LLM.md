# Local LLM: Local/Cloud mode with cloud fallback

Merlin can run ingest (summaries, tags & topics, topic discovery) and both chats
on a model served from your own machine, an OpenAI-compatible server such as
llama-server or basalt on a desktop GPU. That machine isn't always on, so the
cloud provider (`LLM_PROVIDER`: LiteLLM or OpenRouter) stays configured as
the fallback.

## Setup

In `.env` (see `.env.example`):

```bash
LOCAL_LLM_BASE_URL="http://100.x.y.z:8080/v1"         # the desktop's Tailscale IP
LOCAL_LLM_MODEL="qwen4"                             # id listed at /v1/models
```

Use the IP, not a hostname: some servers (basalt) refuse requests addressed by
name (DNS-rebinding protection, HTTP 403) unless started with `--allowed-host`.
From Docker on the NAS, the container must be able to reach the desktop's
Tailscale IP. Check with `curl http://<ip>:8080/v1/models` from inside the
container.

Restart (Docker: rebuild) to pick up `.env`. The endpoint is infrastructure,
so it stays env-only. The mode and the fallback time are runtime settings.

## Using it

- **Rail toggle** (above Settings): one click switches Local ↔ Cloud. A green
  dot means the local model is answering. A red dot means Local is selected but
  the machine isn't answering, so the cloud stands in.
- **Settings → Model source**: the same switch, the endpoint's last check and
  error, **Check now**, and the **fallback time**.

## How it behaves

- **Local first.** In Local mode every model request goes to the local server.
  `merlin.rag.model.LocalFirstModel` wraps the cloud model built from the
  Settings page's chat/ingest model.
- **Fallback.** A connection error, timeout or 5xx makes the request run on the
  cloud and starts the **cooldown** (`local_cooldown_seconds`, default 300).
  During the cooldown calls go straight to the cloud. A 400/413/422 also falls
  back but doesn't start the cooldown, because the request itself was bad.
- **Fast failure.** Connecting times out after 3 s (`LOCAL_LLM_CONNECT_TIMEOUT`)
  with no retries, so a sleeping desktop costs about 3 s once, then nothing
  until the cooldown ends. Reads get 600 s for slow generation and model loads.
- **Probe.** While Local mode is on, a background thread calls
  `GET /v1/models` every 30 s with a 2 s timeout. It never runs the model. A
  success ends the cooldown early, and a failure starts or extends it.
  Switching to Local probes right away. The probe also reads the model's
  context window for the chat context meter.
- **Streams** fall back only if the failure happens before the first chunk. An
  answer cut off mid-stream fails that turn.
- **Thinking.** Merlin's levels map onto the server's `reasoning_effort`
  through `LOCAL_LLM_EFFORT_MAP` (minimal→none, medium→high by default). The
  per-model profiles (`MODEL_THINKING`) follow the model that actually runs: the
  local model's profile while it answers, the cloud model's during a fallback.
  Add a profile for the local model under Settings → Per-model profiles.
- **Concurrency.** `MODEL_MAX_CONCURRENCY` applies to the local model by its id
  (e.g. `{"qwen4": 1}` for a one-slot server). Calls over the cap wait for it.
  They don't spill to the cloud.
- **Usage.** Each row is labelled by the model that answered: provider `local`
  at $0.00 for the local model, the cloud provider for a fallback.
- `web_search` (chat on LiteLLM) keeps using the proxy's search model in Local
  mode.

## Code map

| Piece | Where |
|---|---|
| Mode, reachability, probe, cooldown | `merlin/core/local_llm.py` |
| `llm_mode`, `local_cooldown_seconds`, `active_model()` | `merlin/core/tunables.py` |
| `LocalFirstModel`, local model builder, effort mapping | `merlin/rag/model.py` |
| API: `GET /api/llm/status`, `PUT /api/llm/mode`, `POST /api/llm/probe` | `api/routers/llm.py` → `merlin/services/llm_source.py` |
| Usage label / cost | `services/usage.provider_for`, `llm_pricing.LOCAL_PROVIDER` |
| Rail toggle | `web/src/components/layout/LlmModeToggle.tsx` |
| Settings section | `web/src/routes/settings.tsx` (`SourcePanel`) |
| Tests | `tests/backend/test_local_llm.py` |
