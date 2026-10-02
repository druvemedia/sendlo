"""Fallback router for IMAGE generation (GMB-10D).

Same locked fallback matrix and deadline math as `router.ProviderRouter`
(one logical attempt per provider, no Sendlo retry loop, sequential):

  * transient / provider-unavailable        -> next provider
  * provider auth / config / bad-model /
    unsupported capability                  -> skip that provider, next one
  * output rejected by the caller's
    `validate`                              -> EXACTLY ONE more provider, then stop
  * safety refusal / invalid request        -> stop immediately

Provider-neutral: the `validate` callback (decode/size/dimension checks) is
supplied by the domain caller; nothing here knows what an image is FOR.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from sendlo_ai.errors import AIErrorKind, AIOutputRejected, ProviderError, is_terminal
from sendlo_ai.providers.image_base import ImageAdapter, ImageAspect, ImageResult
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("sendlo_ai.image_router")


@dataclass(frozen=True)
class ImagePlan:
    adapter: ImageAdapter
    model: str

    @property
    def provider(self) -> str:
        return self.adapter.name


@dataclass(frozen=True)
class ImageRouterResult:
    result: ImageResult
    provider: str
    model: str
    attempts: int


class ImageRouter:
    def __init__(self, *, plans: list[ImagePlan], per_provider_seconds: float, chain_seconds: float) -> None:
        self._plans = plans
        self._per_provider = max(1.0, float(per_provider_seconds))
        self._chain = max(self._per_provider, float(chain_seconds))

    async def run(
        self,
        *,
        prompt: str,
        aspect: ImageAspect,
        validate: Callable[[ImageResult], None] | None = None,
        log_context: dict | None = None,
    ) -> ImageRouterResult:
        base_ctx = dict(log_context or {})
        if not self._plans:
            raise ProviderError(AIErrorKind.NO_PROVIDER, detail="no image-capable provider with a key")

        deadline = utcnow().timestamp() + self._chain
        last_error: ProviderError | None = None
        output_fallback_used = False
        attempts = 0

        for plan in self._plans:
            remaining = deadline - utcnow().timestamp()
            if remaining <= 0.5:
                last_error = ProviderError(AIErrorKind.TIMEOUT, detail="chain deadline reached")
                break
            attempts += 1
            per = min(self._per_provider, remaining)
            ctx = {**base_ctx, "provider": plan.provider, "model": plan.model, "attempt_order": attempts}
            try:
                result = await asyncio.wait_for(
                    plan.adapter.generate(
                        model=plan.model, prompt=prompt, aspect=aspect, timeout_seconds=per
                    ),
                    timeout=per + 1.0,
                )
            except (TimeoutError, asyncio.TimeoutError):  # noqa: UP041
                last_error = ProviderError(
                    AIErrorKind.TIMEOUT, provider=plan.provider, model=plan.model, detail="wait_for deadline"
                )
                logger.warning("image_router.provider_failed", extra={**ctx, "error_kind": "TIMEOUT"})
                if output_fallback_used:
                    break
                continue
            except ProviderError as pe:
                if is_terminal(pe.kind):
                    logger.warning(
                        "image_router.provider_terminal", extra={**ctx, "error_kind": pe.kind.value}
                    )
                    raise
                last_error = pe
                logger.warning(
                    "image_router.provider_failed", extra={**ctx, "error_kind": pe.kind.value}
                )
                if output_fallback_used:
                    break
                continue

            if validate is not None:
                try:
                    validate(result)
                except AIOutputRejected as rej:
                    kind = AIErrorKind.MALFORMED_OUTPUT if rej.malformed else AIErrorKind.VALIDATION_ERROR
                    last_error = ProviderError(
                        kind, provider=plan.provider, model=plan.model, detail=rej.reason[:64]
                    )
                    logger.warning("image_router.output_rejected", extra={**ctx, "error_kind": kind.value})
                    if output_fallback_used or getattr(rej, "terminal", False):
                        break
                    output_fallback_used = True
                    continue

            logger.info("image_router.provider_succeeded", extra={**ctx, "fallback_occurred": attempts > 1})
            return ImageRouterResult(result=result, provider=plan.provider, model=plan.model, attempts=attempts)

        assert last_error is not None
        logger.warning(
            "image_router.chain_exhausted",
            extra={**base_ctx, "attempts": attempts, "final_error_kind": last_error.kind.value},
        )
        raise last_error
