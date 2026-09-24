"""OpenAI image adapter (`client.images.generate`).

Contract verified against the installed `openai` SDK's own API docstrings
(3.16.x): the GPT image models (`gpt-image-*`) ALWAYS return base64 and do
not accept `response_format`; they take `output_format`. The DALL-E family
returns a URL unless `response_format="b64_json"` is passed, and does not
accept `output_format`. Both are handled here so the caller never sees the
difference. `max_retries=0` — the router owns fallback, never the SDK.

The prompt is passed through untouched; no domain text is added here.
"""

from __future__ import annotations

import base64

from sendlo_ai.errors import AIErrorKind, ProviderError
from sendlo_ai.providers.image_base import ImageAdapter, ImageAspect, ImageResult
from sendlo_ai.providers.openai_adapter import OpenAIAdapter

_GPT_IMAGE_SIZES = {"square": "1024x1024", "landscape": "1536x1024"}
_DALLE3_SIZES = {"square": "1024x1024", "landscape": "1792x1024"}


class OpenAIImageAdapter(ImageAdapter):
    name = "OPENAI"

    def __init__(self, *, api_key: str) -> None:
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, max_retries=0)
        # Reuse the text adapter's SDK-exception -> ProviderError mapping
        # (same SDK, same exception classes); never `str(exc)`.
        self._mapper = OpenAIAdapter.__new__(OpenAIAdapter)

    @staticmethod
    def _family(model: str) -> str | None:
        """The request family this adapter can build for `model`, else None.
        `gpt-image-*` (the catalog's family) and the legacy DALL-E models are
        the only shapes implemented; anything else is refused BEFORE a network
        call rather than being sent with another family's parameters."""
        if model.startswith("gpt-image-"):
            return "gpt-image"
        if model.startswith("dall-e-3"):
            return "dall-e-3"
        if model.startswith("dall-e-2"):
            return "dall-e-2"
        return None

    def _request_kwargs(self, *, model: str, prompt: str, aspect: ImageAspect, timeout_seconds: float) -> dict:
        family = self._family(model)
        if family is None:
            raise ProviderError(
                AIErrorKind.MODEL_UNAVAILABLE, provider=self.name, model=model,
                detail="unsupported image model family",
            )
        kwargs: dict = {"model": model, "prompt": prompt, "n": 1, "timeout": timeout_seconds}
        if family == "dall-e-3":
            kwargs["size"] = _DALLE3_SIZES[aspect]
            kwargs["response_format"] = "b64_json"
        elif family == "dall-e-2":
            kwargs["size"] = "1024x1024"  # dall-e-2 has no landscape size
            kwargs["response_format"] = "b64_json"
        else:  # GPT image models: base64 always; no response_format; output_format instead
            kwargs["size"] = _GPT_IMAGE_SIZES[aspect]
            kwargs["output_format"] = "jpeg"
        return kwargs

    async def generate(
        self, *, model: str, prompt: str, aspect: ImageAspect, timeout_seconds: float
    ) -> ImageResult:
        kwargs = self._request_kwargs(  # raises MODEL_UNAVAILABLE for an unsupported family
            model=model, prompt=prompt, aspect=aspect, timeout_seconds=timeout_seconds
        )
        try:
            resp = await self._client.images.generate(**kwargs)
        except Exception as exc:  # noqa: BLE001 - normalised, never re-raised raw
            err = self._mapper._map_exception(exc, model=model)
            # A moderation block surfaces as a 400 `content_policy_violation`
            # / `moderation_blocked` code — a content refusal, not a bad model.
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code in ("content_policy_violation", "moderation_blocked"):
                raise ProviderError(
                    AIErrorKind.SAFETY_REFUSAL, provider=self.name, model=model, detail="moderation"
                ) from None
            raise err from None
        return self._to_result(resp, model=model, gpt_image=self._family(model) == "gpt-image")

    def _to_result(self, resp, *, model: str, gpt_image: bool) -> ImageResult:
        try:
            item = resp.data[0]
            b64 = getattr(item, "b64_json", None)
        except Exception:  # noqa: BLE001
            b64 = None
        if not b64:
            raise ProviderError(
                AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model, detail="no image data"
            )
        try:
            data = base64.b64decode(b64, validate=True)
        except Exception:  # noqa: BLE001
            raise ProviderError(
                AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model, detail="bad base64"
            ) from None
        declared = getattr(resp, "output_format", None) if gpt_image else "png"
        mime = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(
            str(declared or "png").lower(), "image/png"
        )
        return ImageResult(
            data=data, mime_type=mime, model=model,
            request_id=getattr(resp, "_request_id", None),
        )
