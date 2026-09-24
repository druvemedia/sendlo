"""Image-generation adapter base — the provider-neutral contract.

GMB-10D. Mirrors `base.py` (text) deliberately, but is a SEPARATE contract:
a provider is not assumed to offer both capabilities, and a text-only
adapter is never faked into an image one. An image adapter wraps exactly one
provider's image API, exposes one `generate()` call, never retries, and
translates every SDK failure/refusal into a `ProviderError`. Provider SDK
objects never leave this module tree.

No domain logic lives here — no prompts, no logo/brand handling, no
storage. The caller owns the prompt; this only turns (model, prompt,
aspect) into image bytes.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Literal

#: Provider-neutral aspect request. Each adapter maps it to its provider's
#: nearest supported size/ratio ("landscape" = 3:2).
ImageAspect = Literal["square", "landscape"]


@dataclass(frozen=True)
class ImageResult:
    """One generated image, exactly as the provider returned it (no
    re-encoding). `mime_type` is what the provider declared — callers must
    still decode/validate before trusting it. `request_id` is best-effort."""

    data: bytes
    mime_type: str
    model: str
    request_id: str | None


class ImageAdapter(abc.ABC):
    """One real provider's image capability."""

    #: stable, uppercase provider identifier — matches `AIProvider`
    name: str

    @abc.abstractmethod
    async def generate(
        self,
        *,
        model: str,
        prompt: str,
        aspect: ImageAspect,
        timeout_seconds: float,
    ) -> ImageResult:
        """Generate ONE image. Raise `ProviderError` on any failure,
        including a provider-native safety refusal
        (`AIErrorKind.SAFETY_REFUSAL`)."""
        raise NotImplementedError
