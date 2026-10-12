"""The provider-neutral fallback router.

Given an ordered list of (adapter, model) plans (priority 0 first), it
tries them sequentially — never in parallel — with ONE logical attempt per
provider and no Sendlo-level retry loop. It enforces a whole-chain
deadline with per-provider remaining-budget semantics, and applies the
locked fallback policy:

  * transient / provider-unavailable        -> next provider
  * provider auth / config / bad-model      -> skip that provider, next one
  * output malformed / validation failure   -> EXACTLY ONE more provider,
                                               then stop
  * safety / content refusal                -> stop immediately, no fallback
  * invalid Sendlo request                  -> stop immediately, no fallback

On exhaustion it raises the last normalised `ProviderError`. With no usable
plan it raises `ProviderError(NO_PROVIDER)`.

Extracted verbatim (AI-COMMON-1) from review-service's
`app/services/ai/router.py` (AI-1). Behavior — fallback matrix, one-attempt-
per-provider, deadline math — is unchanged; only two things moved:
  1. import paths (`app.services.ai.*` -> `sendlo_ai.*`);
  2. the logger name (`"review-service.ai_router"` -> `"sendlo_ai.router"`),
     since this module no longer lives inside review-service. This is a
     purely cosmetic change to a structured-log field name — it does not
     alter control flow, timing, or any persisted/returned value, and (per
     AI-COMMON-1's scope) nothing in review-service imports this file yet,
     so review-service's own logs are unaffected until AI-COMMON-2 repoints
     it.

Still depends on `sendlo_shared` (this library's own package, `sendlo-shared`
on PyPI-equivalent internal naming) for `get_logger`/`utcnow` — both are
pure, dependency-light helpers with no DB/Redis/RabbitMQ connection at
import time (confirmed by inspection of `sendlo_shared.logging` and
`sendlo_shared.utils.time` before this extraction). This is a legitimate
platform-infrastructure dependency, not review-service-specific coupling —
see `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` §18.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from sendlo_ai.errors import (
    AIErrorKind,
    AIOutputRejected,
    ProviderError,
    is_terminal,
)
from sendlo_ai.providers.base import AdapterResult, ProviderAdapter
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("sendlo_ai.router")


@dataclass(frozen=True)
class ProviderPlan:
    adapter: ProviderAdapter
    model: str

    @property
    def provider(self) -> str:
        return self.adapter.name


@dataclass(frozen=True)
class RouterResult:
    result: AdapterResult
    provider: str
    model: str
    attempts: int  # how many providers were tried before this one succeeded


class ProviderRouter:
    def __init__(
        self,
        *,
        plans: list[ProviderPlan],
        per_provider_seconds: float,
        chain_seconds: float,
    ) -> None:
        self._plans = plans
        self._per_provider = max(1.0, float(per_provider_seconds))
        self._chain = max(self._per_provider, float(chain_seconds))

    async def run(
        self,
        *,
        system: str,
        user: str,
        max_output_tokens: int,
        json_schema: dict | None = None,
        validate: Callable[[AdapterResult], None] | None = None,
        log_context: dict | None = None,
    ) -> RouterResult:
        base_ctx = dict(log_context or {})
        if not self._plans:
            logger.warning("ai_router.no_provider", extra={**base_ctx})
            raise ProviderError(AIErrorKind.NO_PROVIDER, detail="no enabled provider with a key")

        deadline = utcnow().timestamp() + self._chain
        last_error: ProviderError | None = None
        output_fallback_used = False
        attempts = 0

        for index, plan in enumerate(self._plans):
            # Log-only: whether the chain has another plan after this one. The
            # `will_fallback` log fields below report a fallback only when one can
            # actually happen (the chain deadline may still cut it short).
            has_next = index + 1 < len(self._plans)
            remaining = deadline - utcnow().timestamp()
            if remaining <= 0.5:
                last_error = ProviderError(
                    AIErrorKind.TIMEOUT, provider=None, detail="chain deadline reached"
                )
                break

            attempts += 1
            per = min(self._per_provider, remaining)
            ctx = {
                **base_ctx,
                "provider": plan.provider,
                "model": plan.model,
                "attempt_order": attempts,
                "provider_budget_s": round(per, 2),
            }
            t0 = utcnow().timestamp()

            try:
                result = await asyncio.wait_for(
                    plan.adapter.complete(
                        model=plan.model,
                        system=system,
                        user=user,
                        max_output_tokens=max_output_tokens,
                        timeout_seconds=per,
                        json_schema=json_schema,
                    ),
                    timeout=per + 1.0,
                )
            except (TimeoutError, asyncio.TimeoutError):  # noqa: UP041 - explicit
                last_error = ProviderError(
                    AIErrorKind.TIMEOUT, provider=plan.provider, model=plan.model,
                    detail="wait_for deadline",
                )
                logger.warning(
                    "ai_router.provider_failed",
                    extra={**ctx, "error_kind": AIErrorKind.TIMEOUT.value,
                           "elapsed_s": round(utcnow().timestamp() - t0, 2),
                           "will_fallback": has_next and not output_fallback_used},
                )
                if output_fallback_used:
                    break
                continue
            except ProviderError as pe:
                elapsed = round(utcnow().timestamp() - t0, 2)
                if is_terminal(pe.kind):
                    logger.warning(
                        "ai_router.provider_terminal",
                        extra={**ctx, "error_kind": pe.kind.value, "elapsed_s": elapsed,
                               "will_fallback": False},
                    )
                    raise
                last_error = pe
                logger.warning(
                    "ai_router.provider_failed",
                    extra={**ctx, "error_kind": pe.kind.value, "elapsed_s": elapsed,
                           "will_fallback": has_next and not output_fallback_used},
                )
                if output_fallback_used:
                    break
                continue

            # --- got a shaped result; run the domain validator ---
            if validate is not None:
                try:
                    validate(result)
                except AIOutputRejected as rej:
                    kind = AIErrorKind.MALFORMED_OUTPUT if rej.malformed else AIErrorKind.VALIDATION_ERROR
                    last_error = ProviderError(
                        kind, provider=plan.provider, model=plan.model, detail=rej.reason[:64]
                    )
                    if getattr(rej, "terminal", False):
                        # input-caused: no other provider can do better with the same input
                        logger.warning(
                            "ai_router.output_rejected_terminal",
                            extra={**ctx, "error_kind": kind.value, "will_fallback": False},
                        )
                        break
                    if output_fallback_used:
                        logger.warning(
                            "ai_router.output_rejected_final",
                            extra={**ctx, "error_kind": kind.value},
                        )
                        break
                    output_fallback_used = True
                    logger.warning(
                        "ai_router.output_rejected",
                        extra={**ctx, "error_kind": kind.value, "will_fallback": has_next},
                    )
                    continue

            logger.info(
                "ai_router.provider_succeeded",
                extra={**ctx, "elapsed_s": round(utcnow().timestamp() - t0, 2),
                       "fallback_occurred": attempts > 1},
            )
            return RouterResult(
                result=result, provider=plan.provider, model=plan.model, attempts=attempts
            )

        assert last_error is not None  # loop always sets it before breaking / exhausting
        logger.warning(
            "ai_router.chain_exhausted",
            extra={**base_ctx, "attempts": attempts, "final_error_kind": last_error.kind.value},
        )
        raise last_error
