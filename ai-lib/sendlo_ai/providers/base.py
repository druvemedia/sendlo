"""Provider adapter base — the low-level, provider-neutral contract.

An adapter wraps exactly ONE provider's SDK and exposes a single
`complete()` call. It never retries (Sendlo adds zero retries; whatever the
SDK does internally is bounded by the deadline the router hands down). It
translates every SDK exception / refusal into a `ProviderError`. Provider
SDK objects never leave this module tree.

Extracted verbatim (AI-COMMON-1) from review-service's
`app/services/ai/providers/base.py` (AI-1). Behavior is unchanged; only the
import path moved.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass


@dataclass(frozen=True)
class AdapterResult:
    """Low-level, provider-neutral result of one `complete()` call.

    `text` is always populated; `parsed` is the decoded JSON object when a
    `json_schema` was requested and the provider returned parseable JSON.
    Token counts / `request_id` are best-effort — `None` when the provider
    did not return them, never fabricated. A successful generation is never
    failed solely because usage metadata was absent.
    """

    text: str
    parsed: dict | None
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    finish_reason: str | None  # normalised: "stop" | "length" | "content_filter" | "other"
    request_id: str | None


class ProviderAdapter(abc.ABC):
    """One real provider. Separate concrete class per provider even when two
    share a transport (xAI reuses the OpenAI client but stays its own
    class, so the domain never thinks xAI is OpenAI)."""

    #: stable, uppercase provider identifier — matches `AIProvider`
    name: str

    @abc.abstractmethod
    async def complete(
        self,
        *,
        model: str,
        system: str,
        user: str,
        max_output_tokens: int,
        timeout_seconds: float,
        json_schema: dict | None = None,
    ) -> AdapterResult:
        """Run one generation. Raise `ProviderError` on any failure,
        including a provider-native safety/content refusal
        (`AIErrorKind.SAFETY_REFUSAL`)."""
        raise NotImplementedError
