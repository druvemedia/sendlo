"""AI-COMMON-3: GMB review-reply AI — domain-specific generation logic.

Provider-neutral execution (adapters, fallback router, error taxonomy)
lives in `sendlo_ai` (see `docs/AI_COMMON_ARCHITECTURE_AUDIT.md`). Nothing
in this package re-implements a provider adapter, a fallback/retry loop,
or a timeout mechanism — it only defines GMB's own semantic input/output,
prompt, validation, and provider-selection bridge, mirroring the exact
shape review-service's own `app/services/ai/` package uses.
"""
