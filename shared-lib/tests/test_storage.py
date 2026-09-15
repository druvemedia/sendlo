"""Tests for `sendlo_shared.storage.MinioObjectStorage` — the thin,
generic MinIO wrapper extracted from auth-service's `MinioAvatarStorage`
for review-service's business branding images (the second real consumer).

No real MinIO connection is made: the underlying `minio.Minio` client is
monkeypatched onto the instance after construction (its `__init__` only
builds an HTTP client, it doesn't connect), so every test here is a pure
unit test of this class's own logic — key/URL round-tripping and the
best-effort delete contract every caller (`AvatarService`-style
`delete_previous`) depends on.
"""

import json

import pytest

from sendlo_shared.storage import MinioObjectStorage, bucket_read_only_policy


def _storage(**overrides) -> MinioObjectStorage:
    defaults = dict(
        endpoint="minio:9000",
        access_key="sendlo",
        secret_key="secret",
        secure=False,
        bucket="business-images",
        public_base_url="http://localhost/business-images",
    )
    defaults.update(overrides)
    return MinioObjectStorage(**defaults)


def test_bucket_read_only_policy_scopes_to_exactly_one_bucket():
    policy = json.loads(bucket_read_only_policy("business-images"))
    statement = policy["Statement"][0]
    assert statement["Action"] == ["s3:GetObject"]
    assert statement["Resource"] == ["arn:aws:s3:::business-images/*"]
    # No write/list/delete/account-wide grant, and no other bucket named.
    assert "avatars" not in json.dumps(policy)


def test_key_from_url_recovers_the_key_for_a_matching_url():
    storage = _storage()
    url = "http://localhost/business-images/biz-1/logo/abc.webp"

    assert storage.key_from_url(url) == "biz-1/logo/abc.webp"


def test_key_from_url_returns_none_for_a_foreign_url():
    storage = _storage()

    assert storage.key_from_url("https://example.com/some/other/image.jpg") is None


def test_key_from_url_returns_none_for_none():
    storage = _storage()

    assert storage.key_from_url(None) is None


@pytest.mark.asyncio
async def test_upload_returns_a_url_under_the_public_base_url(monkeypatch):
    storage = _storage()

    async def _noop_ensure_bucket() -> None:
        return None

    calls: list[tuple] = []
    monkeypatch.setattr(storage, "ensure_bucket", _noop_ensure_bucket)
    monkeypatch.setattr(storage, "_upload_sync", lambda *a, **k: calls.append((a, k)))

    url = await storage.upload(key="biz-1/logo/abc.webp", data=b"x", content_type="image/webp")

    assert url == "http://localhost/business-images/biz-1/logo/abc.webp"
    assert calls  # the sync put_object path was invoked


@pytest.mark.asyncio
async def test_delete_swallows_and_logs_a_failure_instead_of_raising():
    """The contract every `delete_previous`-style caller (business image
    replace/remove, avatar replace) depends on: a MinIO outage during
    best-effort cleanup must never surface to — or fail — the caller's
    request. Proven by making the underlying client's `remove_object`
    raise, then asserting `delete()` still returns normally.
    """
    storage = _storage()

    class ExplodingClient:
        def remove_object(self, *_args, **_kwargs):
            raise RuntimeError("simulated MinIO outage")

    storage._client = ExplodingClient()  # noqa: SLF001 - test seam, no public API for this

    await storage.delete(key="biz-1/logo/abc.webp")  # must not raise


@pytest.mark.asyncio
async def test_delete_many_swallows_and_logs_a_failure_instead_of_raising():
    storage = _storage()

    class ExplodingClient:
        def remove_objects(self, *_args, **_kwargs):
            raise RuntimeError("simulated MinIO outage")

    storage._client = ExplodingClient()  # noqa: SLF001 - test seam, no public API for this

    await storage.delete_many(keys=["biz-1/logo/abc.webp"])  # must not raise


@pytest.mark.asyncio
async def test_delete_many_is_a_noop_for_an_empty_list():
    storage = _storage()

    class ClientThatMustNotBeCalled:
        def remove_objects(self, *_args, **_kwargs):  # pragma: no cover - must not be reached
            raise AssertionError("remove_objects should not be called for an empty key list")

    storage._client = ClientThatMustNotBeCalled()  # noqa: SLF001

    await storage.delete_many(keys=[])  # must not raise, must not call the client
