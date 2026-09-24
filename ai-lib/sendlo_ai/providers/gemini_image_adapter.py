"""Gemini image adapter (`client.aio.models.generate_content` with
`response_modalities=["IMAGE"]`).

Google's Imagen endpoint (`generate_images`) is documented as shut down in
favour of Gemini image models (e.g. `gemini-2.5-flash-image`), which return
the image as an `inline_data` part of a normal `generate_content` response.
Verified against Google's current image-generation guide and the installed
`google-genai` SDK types (`GenerateContentConfig.response_modalities` /
`image_config`, `Part.inline_data`). SDK retry disabled per request, exactly
like `GeminiAdapter`. Generated images carry Google's SynthID watermark
(provider-side, not something Sendlo adds or removes).
"""

from __future__ import annotations

from sendlo_ai.errors import AIErrorKind, ProviderError
from sendlo_ai.image_catalog import MODEL_ID_RE
from sendlo_ai.providers.gemini_adapter import GeminiAdapter, _FINISH_MAP
from sendlo_ai.providers.image_base import ImageAdapter, ImageAspect, ImageResult

_ASPECT = {"square": "1:1", "landscape": "3:2"}


class GeminiImageAdapter(ImageAdapter):
    name = "GEMINI"

    def __init__(self, *, api_key: str) -> None:
        from google import genai

        self._client = genai.Client(api_key=api_key)
        self._mapper = GeminiAdapter.__new__(GeminiAdapter)

    async def generate(
        self, *, model: str, prompt: str, aspect: ImageAspect, timeout_seconds: float
    ) -> ImageResult:
        from google.genai import types

        # The SDK interpolates the model id into the request path; only a
        # short, plain `gemini-…` token is ever allowed through.
        if not (isinstance(model, str) and model.startswith("gemini-") and MODEL_ID_RE.fullmatch(model)):
            raise ProviderError(
                AIErrorKind.MODEL_UNAVAILABLE, provider=self.name, model=None,
                detail="unsupported image model id",
            )
        config = types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=types.ImageConfig(aspect_ratio=_ASPECT[aspect]),
            http_options=types.HttpOptions(
                timeout=int(timeout_seconds * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        try:
            resp = await self._client.aio.models.generate_content(
                model=model, contents=prompt, config=config
            )
        except Exception as exc:  # noqa: BLE001 - normalised, never re-raised raw
            raise self._mapper._map_exception(exc, model=model) from None
        return self._to_result(resp, model=model)

    def _to_result(self, resp, *, model: str) -> ImageResult:
        # A prompt blocked before generation has no candidates.
        feedback = getattr(resp, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise ProviderError(
                AIErrorKind.SAFETY_REFUSAL, provider=self.name, model=model, detail="prompt blocked"
            )
        candidates = getattr(resp, "candidates", None) or []
        if not candidates:
            raise ProviderError(
                AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model, detail="no candidates"
            )
        raw_finish = getattr(candidates[0], "finish_reason", None)
        raw_finish = getattr(raw_finish, "name", raw_finish)
        if _FINISH_MAP.get(str(raw_finish or ""), "other") == "content_filter":
            raise ProviderError(
                AIErrorKind.SAFETY_REFUSAL, provider=self.name, model=model, detail="safety block"
            )
        parts = getattr(getattr(candidates[0], "content", None), "parts", None) or []
        for part in parts:  # text parts may be interleaved; take the first image
            blob = getattr(part, "inline_data", None)
            data = getattr(blob, "data", None) if blob is not None else None
            if data:
                mime = getattr(blob, "mime_type", None) or "image/png"
                return ImageResult(
                    data=bytes(data), mime_type=mime, model=model,
                    request_id=getattr(resp, "response_id", None),
                )
        raise ProviderError(
            AIErrorKind.MALFORMED_OUTPUT, provider=self.name, model=model, detail="no image part"
        )
