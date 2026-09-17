"""OpenAI provider adapter.

Uses the official `openai` async client against OpenAI's Chat Completions
surface. `max_retries=0` — the router owns retry/fallback policy; Sendlo
never stacks its own retry loop on the SDK's.

The SAME transport class backs xAI (`XAIAdapter` sets a different
`base_url` and `name`) because xAI officially exposes an OpenAI-compatible
endpoint. The two stay separate classes so the domain never couples to
OpenAI semantics.

Extracted verbatim (AI-COMMON-1) from review-service's
`app/services/ai/providers/openai_adapter.py` (AI-1). Behavior is
unchanged; only the import path moved (`app.services.ai.*` -> `sendlo_ai.*`).
"""

from __future__ import annotations

import json

from sendlo_ai.errors import AIErrorKind, ProviderError
from sendlo_ai.providers.base import AdapterResult, ProviderAdapter

_FINISH_MAP = {
    "stop": "stop",
    "length": "length",
    "content_filter": "content_filter",
}


class OpenAIAdapter(ProviderAdapter):
    name = "OPENAI"
    _default_base_url: str | None = None  # OpenAI default

    def __init__(self, *, api_key: str, base_url: str | None = None) -> None:
        # Imported lazily so a consuming service still boots (and its test
        # suite still collects) if the optional dependency is somehow absent.
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url or self._default_base_url,
            max_retries=0,
        )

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
        kwargs: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_completion_tokens": max_output_tokens,
            "timeout": timeout_seconds,
        }
        if json_schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "sendlo_output",
                    "strict": True,
                    "schema": json_schema,
                },
            }

        try:
            resp = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 - normalised below, never re-raised raw
            raise self._map_exception(exc, model=model) from None

        return self._to_result(resp, model=model, want_json=json_schema is not None)

    # ------------------------------------------------------------------
    def _to_result(self, resp, *, model: str, want_json: bool) -> AdapterResult:
        try:
            choice = resp.choices[0]
            text = (choice.message.content or "").strip()
            raw_finish = getattr(choice, "finish_reason", None)
        except Exception:  # noqa: BLE001
            raise ProviderError(
                AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model,
                detail="no choices in response",
            ) from None

        finish = _FINISH_MAP.get(raw_finish or "", "other")
        if finish == "content_filter":
            raise ProviderError(
                AIErrorKind.SAFETY_REFUSAL, provider=self.name, model=model,
                detail="content filter",
            )

        parsed: dict | None = None
        if want_json:
            try:
                loaded = json.loads(text)
                parsed = loaded if isinstance(loaded, dict) else None
            except (ValueError, TypeError):
                parsed = None
            if parsed is None:
                raise ProviderError(
                    AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model,
                    detail="response was not a JSON object",
                )

        usage = getattr(resp, "usage", None)
        return AdapterResult(
            text=text,
            parsed=parsed,
            model=getattr(resp, "model", None) or model,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            finish_reason=finish,
            request_id=getattr(resp, "id", None) or getattr(resp, "_request_id", None),
        )

    def _map_exception(self, exc: Exception, *, model: str) -> ProviderError:
        """OpenAI SDK exception -> normalised `ProviderError`. Only the
        exception TYPE and (for status errors) the HTTP status are used —
        never `str(exc)`, which can echo the request body / key."""
        import openai

        status_phrase = ""
        status = getattr(exc, "status_code", None)
        if isinstance(status, int):
            status_phrase = f"HTTP {status}"

        if isinstance(exc, openai.APITimeoutError):
            kind = AIErrorKind.TIMEOUT
        elif isinstance(exc, openai.APIConnectionError):
            kind = AIErrorKind.CONNECTION_ERROR
        elif isinstance(exc, openai.RateLimitError):
            kind = AIErrorKind.RATE_LIMITED
        elif isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
            kind = AIErrorKind.AUTHENTICATION_ERROR
        elif isinstance(exc, openai.NotFoundError):
            # model-not-found / deprecated model for this provider
            kind = AIErrorKind.MODEL_UNAVAILABLE
        elif isinstance(exc, openai.UnprocessableEntityError):
            kind = AIErrorKind.INVALID_REQUEST
        elif isinstance(exc, openai.BadRequestError):
            # 400s are usually a bad model id / unsupported param for this
            # provider — a provider-config problem, skip-not-abort.
            kind = AIErrorKind.MODEL_UNAVAILABLE
        elif isinstance(exc, openai.InternalServerError):
            kind = AIErrorKind.SERVER_ERROR
        elif isinstance(exc, openai.APIStatusError) and isinstance(status, int):
            if status == 429:
                kind = AIErrorKind.RATE_LIMITED
            elif status in (503, 502, 504):
                kind = AIErrorKind.PROVIDER_UNAVAILABLE
            elif 500 <= status < 600:
                kind = AIErrorKind.SERVER_ERROR
            elif status in (401, 403):
                kind = AIErrorKind.AUTHENTICATION_ERROR
            elif status == 404:
                kind = AIErrorKind.MODEL_UNAVAILABLE
            elif status == 400:
                kind = AIErrorKind.MODEL_UNAVAILABLE
            else:
                kind = AIErrorKind.UNKNOWN
        elif isinstance(exc, openai.APIError):
            kind = AIErrorKind.PROVIDER_UNAVAILABLE
        else:
            kind = AIErrorKind.UNKNOWN

        return ProviderError(
            kind, provider=self.name, model=model, detail=status_phrase or type(exc).__name__
        )


class XAIAdapter(OpenAIAdapter):
    """xAI / Grok — transported through the OpenAI client against xAI's
    OpenAI-compatible endpoint. Own class so the domain never assumes xAI
    is OpenAI; the native `xai-sdk` is deferred."""

    name = "XAI"
    _default_base_url = "https://api.x.ai/v1"

    def __init__(self, *, api_key: str, base_url: str | None = None) -> None:
        super().__init__(api_key=api_key, base_url=base_url or self._default_base_url)
