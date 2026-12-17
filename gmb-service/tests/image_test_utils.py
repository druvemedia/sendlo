"""Shared helpers for GMB-10D tests: real (small) images built with Pillow,
an in-memory MinIO stand-in, a fake Redis, and stub generators. No network."""

from __future__ import annotations

import io
import uuid

from PIL import Image

from app.core.config import Settings, get_settings
from app.services.image.image_generators import GeneratedImage
from app.services.image.image_storage import MinioPostImageStore


def make_image(w=1536, h=1024, *, fmt="JPEG", color=None, noise=True) -> bytes:
    """A decodable image. `noise=True` gives it texture so it is not 'blank'."""
    if noise:
        img = Image.effect_noise((w, h), 60).convert("RGB")
    else:
        img = Image.new("RGB", (w, h), color or (120, 40, 200))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def make_logo(w=400, h=200, *, color=(220, 0, 0, 255), fmt="PNG") -> bytes:
    img = Image.new("RGBA", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def settings_with(**overrides) -> Settings:
    return get_settings().model_copy(update=overrides)


class FakeMinio:
    """Stands in for `sendlo_shared.storage.MinioObjectStorage`."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.content_types: dict[str, str] = {}
        self.uploads = 0
        self.deleted: list[str] = []
        self.fail_upload = False
        # GMB-PHOTOS-1 delete-confirmation knobs (default: a real delete).
        self.delete_raises = False  # the delete call itself errors
        self.delete_is_noop = False  # returns normally but the object stays
        self.exists_answer = "real"  # "real" | None (undetermined) | Exception | "hang"
        self.read_error: Exception | None = None  # PH-01: what `download_strict` raises while storage is down

    async def upload(self, *, key, data, content_type):
        await self.store(key=key, data=data, content_type=content_type)
        return f"http://x/{key}"

    async def store(self, *, key, data, content_type):
        if self.fail_upload:
            raise RuntimeError("minio down: secret-credential-should-not-leak")
        self.uploads += 1
        self.objects[key] = data
        self.content_types[key] = content_type

    async def download(self, *, key, max_bytes):
        data = self.objects.get(key)
        return data if data is not None and len(data) <= max_bytes else None

    async def download_strict(self, *, key, max_bytes):
        """Mirrors `MinioObjectStorage.download_strict`: None only when the object is confirmed absent."""
        from sendlo_shared.storage import StoredObjectTooLargeError

        if self.read_error is not None:
            raise self.read_error
        data = self.objects.get(key)
        if data is not None and len(data) > max_bytes:
            raise StoredObjectTooLargeError("too large")
        return data

    async def stat(self, *, key):
        """GMB-10E: mirrors `MinioObjectStorage.stat` (None when absent)."""
        from sendlo_shared.storage import ObjectInfo

        data = self.objects.get(key)
        if data is None:
            return None
        return ObjectInfo(size=len(data), content_type=self.content_types.get(key))

    async def delete(self, *, key):
        self.deleted.append(key)
        if self.delete_raises:
            raise RuntimeError("minio down: secret-credential-should-not-leak")
        if not self.delete_is_noop:
            self.objects.pop(key, None)

    async def exists(self, *, key):
        """Mirrors `MinioObjectStorage.exists`: True / False / None (undetermined)."""
        answer = self.exists_answer
        if answer == "real":
            return key in self.objects
        if answer == "hang":
            import asyncio

            await asyncio.sleep(3600)
        if isinstance(answer, Exception):
            raise answer
        return answer


def make_store(settings: Settings | None = None) -> tuple[MinioPostImageStore, FakeMinio]:
    """`fake` is the PUBLIC thumbnail bucket; `fake.logos` is the separate
    PRIVATE logo bucket (a second in-memory bucket)."""
    fake = FakeMinio()
    fake.logos = FakeMinio()
    return MinioPostImageStore(settings or get_settings(), storage=fake, logo_storage=fake.logos), fake


def new_logo_key(location_id=None) -> str:
    return f"{location_id or uuid.uuid4()}/{uuid.uuid4()}.png"


class FakeRedis:
    def __init__(self, *, allow=True, explode=False):
        self.allow, self.explode = allow, explode
        self.acquired: list[str] = []
        self.released: list[str] = []

    async def acquire_idempotency_lock(self, key, *, ttl_seconds):
        if self.explode:
            raise ConnectionError("redis down")
        self.acquired.append(key)
        return self.allow

    async def release_idempotency_lock(self, key):
        self.released.append(key)


class StubImageGenerator:
    def __init__(self, *, data: bytes | None = None, exc: Exception | None = None,
                 provider="OPENAI", model="gpt-image-1"):
        self.data = data if data is not None else make_image()
        self.exc = exc
        self.provider, self.model = provider, model
        self.calls = 0
        self.prompts: list[str] = []

    async def generate(self, prompt: str) -> GeneratedImage:
        self.calls += 1
        self.prompts.append(prompt)
        if self.exc is not None:
            raise self.exc
        return GeneratedImage(data=self.data, mime_type="image/jpeg", provider=self.provider, model=self.model)
