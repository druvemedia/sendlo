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
