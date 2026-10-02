"""Provider-neutral error taxonomy.

Provider adapters translate each SDK's own exceptions/statuses into these
normalized kinds. Nothing outside `sendlo_ai` — no domain service, API
model, persistence model, or route in a consuming service — imports an
OpenAI / Gemini / xAI exception type; they see only `ProviderError` and
`AIErrorKind`.

Extracted verbatim (AI-COMMON-1) from review-service's
`app/services/ai/errors.py` (AI-1). Behavior is unchanged; only the import
path moved. Consuming services that persist `AIErrorKind` values into a
`String(32)` column (as review-service's `generated_reviews.error_kind` /
`questionnaire_generation_attempts.error_kind` do) must keep every value
here <= 32 chars.
"""

from __future__ import annotations

from enum import StrEnum


class AIErrorKind(StrEnum):
    # --- transient / provider-side: fallback-eligible ---
    TIMEOUT = "TIMEOUT"
    CONNECTION_ERROR = "CONNECTION_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    SERVER_ERROR = "SERVER_ERROR"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"

    # --- provider-specific configuration problems: SKIP that provider,
    #     continue the chain, never retry that provider ---
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    AUTHENTICATION_ERROR = "AUTHENTICATION_ERROR"
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    # The provider exists but does not offer the requested capability
    # (e.g. image generation on a text-only provider). Same handling as a
    # provider-config problem: skip it, never retry it. 22 chars (<= 32).
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"

    # --- output problems: exactly ONE fallback, then stop ---
    MALFORMED_OUTPUT = "MALFORMED_OUTPUT"
    VALIDATION_ERROR = "VALIDATION_ERROR"

    # --- terminal: NO automatic fallback ---
    SAFETY_REFUSAL = "SAFETY_REFUSAL"
    INVALID_REQUEST = "INVALID_REQUEST"

    # --- no usable provider was configured at all ---
    NO_PROVIDER = "NO_PROVIDER"

    UNKNOWN = "UNKNOWN"


# Kinds that let the router move on to the NEXT provider in the chain.
_TRANSPORT_FALLBACK = frozenset(
    {
        AIErrorKind.TIMEOUT,
        AIErrorKind.CONNECTION_ERROR,
        AIErrorKind.RATE_LIMITED,
        AIErrorKind.SERVER_ERROR,
        AIErrorKind.PROVIDER_UNAVAILABLE,
    }
)

# Kinds that are a problem with THIS provider's configuration — skip it and
# keep going, but never retry it.
_PROVIDER_SKIP_FALLBACK = frozenset(
    {
        AIErrorKind.MODEL_UNAVAILABLE,
        AIErrorKind.AUTHENTICATION_ERROR,
        AIErrorKind.CONFIGURATION_ERROR,
        AIErrorKind.UNSUPPORTED_CAPABILITY,
    }
)

# Kinds that permit EXACTLY ONE additional provider, then stop.
_OUTPUT_FALLBACK = frozenset(
    {
        AIErrorKind.MALFORMED_OUTPUT,
        AIErrorKind.VALIDATION_ERROR,
    }
)

# Kinds that are terminal — the router stops immediately, no fallback.
_TERMINAL = frozenset(
    {
        AIErrorKind.SAFETY_REFUSAL,
        AIErrorKind.INVALID_REQUEST,
    }
)


def is_transport_fallback(kind: AIErrorKind) -> bool:
    return kind in _TRANSPORT_FALLBACK


def is_provider_skip(kind: AIErrorKind) -> bool:
    return kind in _PROVIDER_SKIP_FALLBACK


def is_output_fallback(kind: AIErrorKind) -> bool:
    return kind in _OUTPUT_FALLBACK


def is_terminal(kind: AIErrorKind) -> bool:
    return kind in _TERMINAL


def is_retryable_hint(kind: AIErrorKind) -> bool:
    """Coarse UI hint a caller may surface to its end user (e.g. in a 502
    envelope's `errors` list) — never the internal `error_kind`. A transient
    failure is worth trying again; a safety refusal / invalid request / auth
    problem is not."""
    return kind in _TRANSPORT_FALLBACK or kind in _OUTPUT_FALLBACK


class ProviderError(Exception):
    """Raised by a provider adapter (translated from its SDK) and by the
    router (on chain exhaustion / a terminal kind). Carries only safe,
    already-classified data — never a raw SDK exception message that might
    embed a key or a request body."""

    def __init__(
        self,
        kind: AIErrorKind,
        *,
        provider: str | None = None,
        model: str | None = None,
        detail: str = "",
    ) -> None:
        self.kind = kind
        self.provider = provider
        self.model = model
        # `detail` is a short, adapter-sanitised string (e.g. an HTTP status
        # phrase). Adapters MUST NOT put `str(sdk_exception)` here unfiltered.
        self.detail = detail
        super().__init__(f"{kind.value} ({provider or 'router'})")


class AIOutputRejected(Exception):
    """Raised by a domain validator callback handed to the router when a
    provider's output is structurally/semantically unusable. The router
    converts this into a `ProviderError(VALIDATION_ERROR | MALFORMED_OUTPUT)`
    and applies the exactly-one-fallback rule.

    `terminal=True` (GMB-12G-1) marks a rejection caused by the caller's INPUT,
    not by the provider (e.g. a requested topic the model judged unrelated to
    the business): another provider would get the same input, so the router
    stops instead of spending the fallback call. Default `False` keeps every
    existing rejection's one-fallback semantics."""

    def __init__(self, *, malformed: bool = False, reason: str = "", terminal: bool = False) -> None:
        self.malformed = malformed
        self.reason = reason
        self.terminal = terminal
        super().__init__(reason or ("malformed" if malformed else "validation_failed"))
