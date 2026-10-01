"""GMB-10D: the GMB-side image generator seam. Mirrors the text
`GMBPostGenerator` pattern: a small Protocol, a router-backed
implementation (real providers via `sendlo_ai`), and a deterministic
`template` stand-in for dev/CI that is NEVER conflated with genuine AI
(`provider="template"`). Provider-specific request construction lives in
`sendlo_ai` adapters; nothing here imports a provider SDK."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from typing import Protocol

from PIL import Image

from app.core.config import Settings
from app.services.ai.remote_provider_config import shared_image_provider_config_cache
from app.services.image.image_validation import ImageValidationError, inspect_image
from sendlo_ai import (
    AIOutputRejected,
    ImageResult,
    ImageRouter,
    build_image_router,
    has_usable_image_provider,
)


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes
    mime_type: str
    provider: str
    model: str
    # GMB-12C: providers the router tried for this image (> 1 = fallback);
    # None when not router-backed (template / test stubs).
    attempts: int | None = None


class GMBPostImageGenerator(Protocol):
    async def generate(self, prompt: str) -> GeneratedImage: ...


def _source_validator(settings: Settings):
    def _validate(res: ImageResult) -> None:
        try:
            inspect_image(
                res.data,
                max_bytes=settings.gmb_post_image_max_source_bytes,
                min_dimension=settings.gmb_post_image_min_dimension,
                max_dimension=settings.gmb_post_image_max_dimension,
            )
        except ImageValidationError as exc:
            raise AIOutputRejected(reason=exc.reason) from None

    return _validate


class RouterImageGenerator:
    def __init__(self, *, router: ImageRouter, settings: Settings) -> None:
        self._router = router
        self._settings = settings

    async def generate(self, prompt: str) -> GeneratedImage:
        rr = await self._router.run(
            prompt=prompt,
            aspect="landscape",
            validate=_source_validator(self._settings),
            log_context={"capability": "gmb_post_image"},
        )
        return GeneratedImage(
            data=rr.result.data, mime_type=rr.result.mime_type, provider=rr.provider, model=rr.model,
            attempts=rr.attempts,
        )


class TemplateImageGenerator:
    """Deterministic, text-free placeholder (a soft colour gradient seeded
    from the prompt). Exists so dev/CI can exercise the whole pipeline
    (validation, composition, storage, provenance) offline. Never production
    truth: it is labelled `template`/`gradient-v1`, not AI."""

    async def generate(self, prompt: str) -> GeneratedImage:
        seed = hashlib.sha256(prompt.encode("utf-8")).digest()
        # GMB-12C: always dark -> light, so no prompt can hash to a near-flat
        # gradient that the (correct) blank-image check would reject.
        top = tuple(c // 3 for c in seed[0:3])
        bottom = tuple(170 + c // 3 for c in seed[3:6])
        w, h = 1536, 1024
        column = Image.new("RGB", (1, h))
        for y in range(h):
            t = y / (h - 1)
            column.putpixel((0, y), tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3)))
        img = column.resize((w, h))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return GeneratedImage(data=buf.getvalue(), mime_type="image/jpeg", provider="template", model="gradient-v1")


class ImageGeneratorUnavailable(Exception):
    """No image-capable provider is usable (mode off aside). `reason` is a
    short stable code recorded as `image_error_kind`."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


async def get_image_generator(settings: Settings) -> GMBPostImageGenerator:
    """Resolves the generator for the current mode. Raises
    `ImageGeneratorUnavailable` for a non-usable configuration — the caller
    records that as `SKIPPED`; it must never fail a post.

    GMB-10D.3: in `remote` mode the provider chain AND the model per provider
    come from Review Service's central IMAGE configuration (Super Admin,
    independent of the text chain) via `shared_image_provider_config_cache`;
    only the API keys are local (`GMB_OPENAI_API_KEY` / `GMB_GEMINI_API_KEY`).
    There is no local image-model setting. `GMB_POST_IMAGE_MODE` stays the
    deployment-level on/off switch."""
    mode = settings.gmb_post_image_mode
    if mode == "template":
        return TemplateImageGenerator()
    if mode != "remote":
        raise ImageGeneratorUnavailable("DISABLED")
    try:
        entries = await shared_image_provider_config_cache.get_entries(settings)
    except Exception:  # noqa: BLE001 - config bridge down must not break generation
        raise ImageGeneratorUnavailable("CONFIG_UNAVAILABLE") from None
    models = {e.provider: e.model for e in entries}
    if not has_usable_image_provider(entries, models):
        raise ImageGeneratorUnavailable("NO_PROVIDER")
    router = build_image_router(
        entries,
        models=models,
        per_provider_seconds=settings.gmb_post_image_provider_timeout_seconds,
        chain_seconds=settings.gmb_post_image_chain_timeout_seconds,
    )
    return RouterImageGenerator(router=router, settings=settings)
