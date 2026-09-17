"""Google Gemini provider adapter.

Uses the official `google-genai` async client (`client.aio.models.generate_content`).

The SDK's internal retry is disabled explicitly per request via
`http_options.retry_options = HttpRetryOptions(attempts=1)` — one HTTP call
per logical attempt, exactly like `OpenAIAdapter(max_retries=0)`. This does
not depend on the resolved `google-genai` minor (whose *default* retry
policy has varied). The router alone owns fallback; there is no retry loop
anywhere in Sendlo. The per-request `http_options.timeout` (the provider
budget) and the router's `asyncio.wait_for` deadline still bound latency.

Extracted verbatim (AI-COMMON-1) from review-service's
`app/services/ai/providers/gemini_adapter.py` (AI-1). Behavior is
unchanged; only the import path moved (`app.services.ai.*` -> `sendlo_ai.*`).
"""

from __future__ import annotations

from sendlo_ai.errors import AIErrorKind, ProviderError
from sendlo_ai.providers.base import AdapterResult, ProviderAdapter

_FINISH_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}


class GeminiAdapter(ProviderAdapter):
    name = "GEMINI"

    def __init__(self, *, api_key: str) -> None:
        from google import genai

        self._genai = genai
        self._client = genai.Client(api_key=api_key)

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
        from google.genai import types

        config_kwargs: dict = {
            "system_instruction": system,
            "max_output_tokens": max_output_tokens,
            "http_options": types.HttpOptions(
                timeout=int(timeout_seconds * 1000),
                # One attempt, no SDK-level retry (see module docstring).
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        }
        if json_schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_json_schema"] = json_schema

        try:
            resp = await self._client.aio.models.generate_content(
                model=model,
                contents=user,
                config=types.GenerateContentConfig(**config_kwargs),
            )
        except Exception as exc:  # noqa: BLE001 - normalised below, never re-raised raw
            raise self._map_exception(exc, model=model) from None

        return self._to_result(resp, model=model, want_json=json_schema is not None)

    # ------------------------------------------------------------------
    def _to_result(self, resp, *, model: str, want_json: bool) -> AdapterResult:
        candidates = getattr(resp, "candidates", None) or []
        raw_finish = None
        if candidates:
            raw_finish = getattr(candidates[0], "finish_reason", None)
            raw_finish = getattr(raw_finish, "name", raw_finish)  # enum -> str
        finish = _FINISH_MAP.get(str(raw_finish or ""), "other")
        if finish == "content_filter":
            raise ProviderError(
                AIErrorKind.SAFETY_REFUSAL, provider=self.name, model=model,
                detail="safety/recitation block",
            )

        text = ""
        try:
            text = (resp.text or "").strip()
        except Exception:  # noqa: BLE001 - `.text` raises if the response has no parts
            text = ""
        if not text:
            raise ProviderError(
                AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model,
                detail="empty response",
            )

        parsed: dict | None = None
        if want_json:
            import json as _json

            try:
                loaded = _json.loads(text)
                parsed = loaded if isinstance(loaded, dict) else None
            except (ValueError, TypeError):
                parsed = None
            if parsed is None:
                raise ProviderError(
                    AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model,
                    detail="response was not a JSON object",
                )

        usage = getattr(resp, "usage_metadata", None)
        return AdapterResult(
            text=text,
            parsed=parsed,
            model=getattr(resp, "model_version", None) or model,
            prompt_tokens=getattr(usage, "prompt_token_count", None),
            completion_tokens=getattr(usage, "candidates_token_count", None),
            finish_reason=finish,
            request_id=getattr(resp, "response_id", None),
        )

    def _map_exception(self, exc: Exception, *, model: str) -> ProviderError:
        from google.genai import errors

        detail = ""
        code = getattr(exc, "code", None)
        if isinstance(code, int):
            detail = f"HTTP {code}"

        if isinstance(exc, (TimeoutError, __import__("asyncio").TimeoutError)):
            kind = AIErrorKind.TIMEOUT
        elif isinstance(exc, errors.ServerError):
            kind = AIErrorKind.SERVER_ERROR if code not in (503, 502, 504) else AIErrorKind.PROVIDER_UNAVAILABLE
        elif isinstance(exc, errors.ClientError):
            if code == 429:
                kind = AIErrorKind.RATE_LIMITED
            elif code in (401, 403):
                kind = AIErrorKind.AUTHENTICATION_ERROR
            elif code == 404:
                kind = AIErrorKind.MODEL_UNAVAILABLE
            elif code == 400:
                # bad model id / unsupported config for this provider
                kind = AIErrorKind.MODEL_UNAVAILABLE
            else:
                kind = AIErrorKind.INVALID_REQUEST
        elif isinstance(exc, errors.APIError):
            kind = AIErrorKind.PROVIDER_UNAVAILABLE
        elif isinstance(exc, (ConnectionError, OSError)):
            kind = AIErrorKind.CONNECTION_ERROR
        else:
            kind = AIErrorKind.UNKNOWN

        return ProviderError(
            kind, provider=self.name, model=model, detail=detail or type(exc).__name__
        )
