"""A hand-written stand-in for `AvatarService` — no real MinIO/network call
in `AuthService`-level tests (that integration is covered separately, at
the pipeline level, by `test_avatar_service.py`, and end-to-end against
real MinIO by `test_auth_api.py`).
"""

import uuid


class FakeAvatarService:
    def __init__(self, *, fail_fetch: bool = False, fail_store: bool = False) -> None:
        self.fail_fetch = fail_fetch
        self.fail_store = fail_store
        self.fetch_calls: list[str] = []
        self.store_calls: list[dict] = []
        self.delete_calls: list[str | None] = []

    async def fetch_google_picture(self, url: str) -> bytes:
        self.fetch_calls.append(url)
        if self.fail_fetch:
            raise RuntimeError("simulated Google picture fetch failure")
        return b"fake-image-bytes"

    async def process_and_store(self, *, raw_bytes: bytes, user_id: uuid.UUID) -> str:
        if self.fail_store:
            raise RuntimeError("simulated store failure")
        url = f"http://localhost/avatars/{user_id}/{uuid.uuid4()}.webp"
        self.store_calls.append({"raw_bytes": raw_bytes, "user_id": user_id, "url": url})
        return url

    async def delete_previous(self, *, old_url: str | None) -> None:
        self.delete_calls.append(old_url)
