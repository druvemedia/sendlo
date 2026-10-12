# sendlo-ai (`ai-lib`)

Provider-neutral AI infrastructure shared by Sendlo backend microservices:
provider adapters (OpenAI, Gemini, xAI), the fallback router, and the error
taxonomy. Extracted from review-service's `app/services/ai/` (AI-1) in
**AI-COMMON-1**.

## Purpose / boundary

This package contains **only** the provider-neutral layer. It has **no
domain logic**: no prompts, no grounding/validation rules, no persistence,
no database, no Redis lock, no rate limiting, no knowledge of "a review" or
"a Google reply" or any other business concept. See
`docs/AI_COMMON_ARCHITECTURE_AUDIT.md` (§3.12, §5, §11) in the main repo for
the full shared-vs-domain-specific boundary this package embodies, and
`docs/AI_COMMON_IMPLEMENTATION_PLAN.md` for the phased rollout this package
is part of.

As of **AI-COMMON-1**, no service imports this package yet — it exists
standalone, proven equivalent to review-service's current behavior by its
own test suite. review-service continues to use its own local
`app/services/ai/` implementation unchanged until AI-COMMON-2.

> **Current state (verified 2026-10-12 at `ee0f90d`):** the paragraph above
> describes AI-COMMON-1 only. Today **review-service and gmb-service both
> depend on this package** (`-e ../ai-lib` in their `requirements.txt`;
> `COPY ai-lib /ai-lib` in their Dockerfiles) and import `sendlo_ai` (8 and 20
> modules respectively). The package now also contains image adapters
> (`openai_image_adapter.py`, `gemini_image_adapter.py`), `image_router.py`
> and `image_catalog.py`. A change here ships with both services.

## Public API

```python
from sendlo_ai import (
    AdapterResult, ProviderAdapter,        # low-level provider contract
    OpenAIAdapter, GeminiAdapter, XAIAdapter,
    ProviderPlan, ProviderRouter, RouterResult,   # fallback engine
    AIErrorKind, ProviderError, AIOutputRejected,  # error taxonomy
    ProviderConfigEntry, has_usable_provider, build_router,  # selection
)
```

- **`ProviderAdapter`** — one abstract method, `complete(...)`, wrapping
  exactly one provider's SDK. `OpenAIAdapter`/`GeminiAdapter`/`XAIAdapter`
  (xAI subclasses `OpenAIAdapter`, since it exposes an OpenAI-compatible
  endpoint) are the concrete implementations.
- **`ProviderRouter`** — tries an ordered list of `ProviderPlan`s
  sequentially (never in parallel), one logical attempt per provider, no
  Sendlo-level retry loop, with a whole-chain deadline + per-provider
  budget. Applies the locked fallback policy (transient → next provider;
  provider-config problem → skip, never retry; malformed/invalid output →
  exactly one more provider then stop; safety refusal / invalid request →
  stop immediately).
- **`AIErrorKind`** / **`ProviderError`** / **`AIOutputRejected`** — the
  provider- and domain-neutral error taxonomy every adapter and the router
  speak exclusively; no SDK exception type ever crosses this boundary.
- **`ProviderConfigEntry`** / **`has_usable_provider`** / **`build_router`**
  — a Settings-decoupled equivalent of review-service's
  `provider_factory.py`. A caller resolves `provider/model/enabled/priority`
  (from wherever it wants — a DB row, a `.env`-only chain, a cached
  cross-service read) plus the already-resolved `api_key`, and hands this
  module a plain `list[ProviderConfigEntry]`. **This package never reads an
  environment variable or a database itself.**

## What this package deliberately does NOT do

- No prompts, no domain input/output dataclasses (`ReviewGenerationInput`
  and friends stay in each owning service).
- No persistence, no migrations, no database of its own.
- No Redis lock, no rate limiting (domain-specific concerns — a "session"
  or "location" cap belongs to the caller).
- No provider probing, no model discovery, no billing/cost tracking.
- No import of any consuming service's `Settings`, config, or DB models.

## Installation

Within a consuming service (once repointed — not yet true for any service
as of AI-COMMON-1):

```
# requirements.txt
-e ../ai-lib
```

Standalone, for this package's own test suite:

```bash
cd ai-lib
pip install -e ".[test]"
pytest
```

`sendlo-shared` (the platform's `shared-lib`, used here only for
`get_logger`/`utcnow` — both pure, dependency-light helpers with no
DB/Redis/RabbitMQ connection at import time) must already be installed in
the same environment, e.g. via `pip install -e ../shared-lib` first — this
mirrors how every other service in this monorepo already depends on
`shared-lib`.

## Tests

```bash
cd ai-lib
pip install -e ".[test]"
pytest
```

Zero real network calls, zero real API keys — every adapter test uses a
fake SDK client or a bare (non-network-constructed) SDK exception instance.
`tests/test_provider_config.py` includes the required AI-COMMON-1
equivalence proof against review-service's current provider-selection
behavior (see that file's module docstring for why it doesn't literally
import review-service's code).

## Image generation (GMB-10D)

A separate, provider-neutral capability — a provider is never assumed to offer both text and images.

- `ImageAdapter` / `ImageResult` (`providers/image_base.py`): one `generate(model, prompt, aspect, timeout)` call, `aspect` is `"square"` or `"landscape"` (3:2), adapters map it to their provider's nearest size. Never retries; every SDK failure/refusal becomes a `ProviderError`.
- `OpenAIImageAdapter` (`images.generate`; GPT image models return base64 and take `output_format`, DALL-E takes `response_format="b64_json"`) and `GeminiImageAdapter` (`generate_content` with `response_modalities=["IMAGE"]`; Imagen is shut down upstream).
- `ImageRouter`: the same fallback matrix as `ProviderRouter` (transient -> next provider, config/auth/unsupported-capability -> skip, rejected output -> exactly one more provider, safety refusal -> stop).
- `build_image_router(entries, models=...)` / `has_usable_image_provider`: reuse the caller's `ProviderConfigEntry` chain (enabled/priority/api_key) but keep only image-capable providers (`IMAGE_CAPABLE_PROVIDERS`) that have an image model in `models`; the entry's own `model` is a text model and is never used. Unsupported providers raise/skipped as `AIErrorKind.UNSUPPORTED_CAPABILITY`.

No prompts, storage, logo handling or business rules live here.

### Image model catalog (GMB-10D.3)

`sendlo_ai.image_catalog` is a pure, static provider → supported-image-models list (`IMAGE_MODEL_CATALOG`, `is_supported_image_model`, `image_models_for`, `image_catalog_as_dicts`). No network, no DB, no credentials, no knowledge of any consumer — it never queries a provider's model-list API. It exists because image adapters build model-family-specific requests and Gemini places the model id in the request path, so an arbitrary string is unsafe. Consumers share it: Review Service validates an admin's choice, the admin UI renders its dropdown from it, GMB re-checks before building a router. Listed models (verified against provider docs when added): OpenAI `gpt-image-2.5-sunburst`, `gpt-image-2.5-flare`; Gemini `gemini-3.1-flash-image`, `gemini-3.1-flash-lite-image`, `gemini-3-pro-image`. Legacy models are not listed. Adapter guards: the OpenAI image adapter refuses (before any network call) a model whose family it cannot build a request for, and the Gemini adapter refuses any id that is not a short plain `gemini-…` token.
