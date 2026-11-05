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


# --- GMB-10D: bounded download -------------------------------------------
class _FakeResponse:
    def __init__(self, data):
        self._data = data
        self.closed = self.released = False

    def read(self, n):
        return self._data[:n]

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


def _dl_storage(data, *, size=None, stat_exc=None):
    storage = _storage()
    resp = _FakeResponse(data)

    def stat_object(bucket, key):
        if stat_exc:
            raise stat_exc
        return type("S", (), {"size": len(data) if size is None else size})()

    storage._client = type(
        "C", (), {"stat_object": staticmethod(stat_object), "get_object": staticmethod(lambda b, k: resp)}
    )()
    return storage, resp


@pytest.mark.asyncio
async def test_download_returns_bytes_and_releases_the_connection():
    storage, resp = _dl_storage(b"abc")
    assert await storage.download(key="k", max_bytes=10) == b"abc"
    assert resp.closed and resp.released


@pytest.mark.asyncio
async def test_download_refuses_oversized_object_by_stat_and_by_bytes_read():
    storage, _ = _dl_storage(b"x" * 50)
    assert await storage.download(key="k", max_bytes=10) is None
    lying, _ = _dl_storage(b"x" * 50, size=3)  # stat lies; the read is still bounded
    assert await lying.download(key="k", max_bytes=10) is None


@pytest.mark.asyncio
async def test_download_never_raises_for_a_missing_object():
    storage, _ = _dl_storage(b"", stat_exc=RuntimeError("NoSuchKey"))
    assert await storage.download(key="missing", max_bytes=10) is None


# --- GMB-10D.2: explicit public/private buckets ---------------------------
class _PolicyClient:
    """Records bucket/policy calls; stands in for `minio.Minio`."""

    def __init__(self, *, exists=True, policy=None):
        self.exists = exists
        self.calls: list[str] = []
        self.policy = policy
        self.put: list[tuple] = []

    def bucket_exists(self, bucket):
        return self.exists

    def make_bucket(self, bucket):
        self.calls.append("make_bucket")

    def set_bucket_policy(self, bucket, policy):
        self.calls.append("set_bucket_policy")
        self.policy = policy

    def delete_bucket_policy(self, bucket):
        self.calls.append("delete_bucket_policy")
        self.policy = None

    def get_bucket_policy(self, bucket):
        if self.policy is None:
            raise RuntimeError("NoSuchBucketPolicy")
        return self.policy

    def put_object(self, bucket, key, stream, length, content_type):
        self.put.append((bucket, key, length, content_type))


def _private(client=None, **overrides) -> MinioObjectStorage:
    kwargs = dict(
        endpoint="minio:9000", access_key="k", secret_key="s", secure=False,
        bucket="gmb-logos", public_read=False,
    )
    kwargs.update(overrides)
    storage = MinioObjectStorage(**kwargs)
    storage._client = client or _PolicyClient()
    return storage


@pytest.mark.asyncio
async def test_public_bucket_behaviour_is_unchanged_default_still_public_read():
    client = _PolicyClient()
    storage = _storage()
    storage._client = client
    assert storage.public_read is True

    await storage.ensure_bucket()
    url = await storage.upload(key="a/b.webp", data=b"x", content_type="image/webp")

    assert client.calls == ["set_bucket_policy"]  # exactly what every existing consumer got before
    assert url == "http://localhost/business-images/a/b.webp"
    assert await storage.is_publicly_readable() is True


@pytest.mark.asyncio
async def test_private_bucket_never_gets_an_anonymous_policy_and_clears_any_existing_one():
    client = _PolicyClient(policy=bucket_read_only_policy("gmb-logos"))  # was mistakenly made public
    storage = _private(client)
    assert await storage.is_publicly_readable() is True

    await storage.ensure_bucket()

    assert "set_bucket_policy" not in client.calls
    assert "delete_bucket_policy" in client.calls
    assert await storage.is_publicly_readable() is False


@pytest.mark.asyncio
async def test_private_bucket_stores_without_a_url_and_refuses_upload():
    client = _PolicyClient()
    storage = _private(client)

    await storage.store(key="loc/logo.png", data=b"abc", content_type="image/png")

    assert client.put == [("gmb-logos", "loc/logo.png", 3, "image/png")]
    with pytest.raises(RuntimeError):
        await storage.upload(key="loc/logo.png", data=b"abc", content_type="image/png")


def test_bucket_privacy_and_public_url_must_agree():
    with pytest.raises(ValueError):
        MinioObjectStorage(endpoint="m:9000", access_key="k", secret_key="s", secure=False,
                           bucket="b", public_read=True)  # public needs a URL
    with pytest.raises(ValueError):
        MinioObjectStorage(endpoint="m:9000", access_key="k", secret_key="s", secure=False,
                           bucket="b", public_read=False, public_base_url="http://x/b")


@pytest.mark.asyncio
async def test_is_publicly_readable_is_false_without_a_policy_and_for_non_anonymous_grants():
    storage = _private(_PolicyClient(policy=None))
    assert await storage.is_publicly_readable() is False
    owner_only = json.dumps({"Statement": [
        {"Effect": "Allow", "Principal": {"AWS": ["arn:aws:iam::123:user/svc"]}, "Action": ["s3:GetObject"]}
    ]})
    assert await _private(_PolicyClient(policy=owner_only)).is_publicly_readable() is False


@pytest.mark.asyncio
async def test_private_bucket_object_keys_are_not_written_to_logs_but_public_behaviour_is_unchanged(caplog):
    import logging

    secret_key = "11111111-1111-1111-1111-111111111111/22222222-2222-2222-2222-222222222222.png"

    class _Boom(_PolicyClient):
        def stat_object(self, *a):
            raise RuntimeError("NoSuchKey")

        def remove_object(self, *a):
            raise RuntimeError("boom")

    private = _private(_Boom())
    public = _storage()
    public._client = _Boom()
    with caplog.at_level(logging.WARNING):
        assert await private.download(key=secret_key, max_bytes=10) is None
        await private.delete(key=secret_key)
        assert await public.download(key="business/logo.webp", max_bytes=10) is None
    private_logs = [r for r in caplog.records if getattr(r, "bucket", None) == "gmb-logos"]
    assert len(private_logs) == 2
    assert not any(hasattr(r, "key") for r in private_logs)  # no key on private-bucket records
    assert not any(secret_key in str(vars(r)) for r in caplog.records)
    public_logs = [r for r in caplog.records if getattr(r, "key", None) == "business/logo.webp"]
    assert len(public_logs) == 1  # existing public-bucket logging is unchanged


# --- GMB-10E: stat -------------------------------------------------------
@pytest.mark.asyncio
async def test_stat_reports_size_and_content_type_and_never_raises():
    from types import SimpleNamespace

    storage = _storage()

    class _C:
        def stat_object(self, bucket, key):
            if key == "boom":
                raise RuntimeError("NoSuchKey: secret internals")
            return SimpleNamespace(size=1234, content_type="image/jpeg")

    storage._client = _C()
    info = await storage.stat(key="thumbnails/x.jpg")
    assert (info.size, info.content_type) == (1234, "image/jpeg")
    assert await storage.stat(key="boom") is None  # absent/unreadable => None, nothing leaked


# --- GMB-PHOTOS-1: exists (tri-state, to CONFIRM a delete) ---------------
@pytest.mark.asyncio
async def test_exists_is_true_false_or_undetermined_and_never_raises():
    from types import SimpleNamespace

    from minio.error import S3Error

    def s3(code):
        return S3Error(None, code, "msg", "res", "req", "host")

    outcomes = {
        "present": SimpleNamespace(size=1),
        "gone": s3("NoSuchKey"),
        "no-bucket": s3("NoSuchBucket"),
        "denied": s3("AccessDenied"),
        "network": ConnectionError("timed out: secret internals"),
    }

    class _C:
        def stat_object(self, bucket, key):
            result = outcomes[key]
            if isinstance(result, Exception):
                raise result
            return result

    storage = _storage()
    storage._client = _C()
    assert await storage.exists(key="present") is True
    assert await storage.exists(key="gone") is False
    assert await storage.exists(key="no-bucket") is False
    assert await storage.exists(key="denied") is None  # an error is NOT proof of absence
    assert await storage.exists(key="network") is None


# ---------------------------------------------------------------------------
# Strict deletion (Sendlo V1.1.3 account deletion)
# ---------------------------------------------------------------------------
import asyncio as _asyncio
from types import SimpleNamespace as _NS

from sendlo_shared.storage import StorageOperationError


class _FakeMinio:
    def __init__(self, keys=(), *, exists=True, fail_list=False, per_object_errors=0, fail_remove=False):
        self.keys = set(keys)
        self._exists, self._fail_list = exists, fail_list
        self._per_object_errors, self._fail_remove = per_object_errors, fail_remove
        self.removed: list[str] = []

    def bucket_exists(self, _bucket):
        return self._exists

    def list_objects(self, _bucket, prefix, recursive):
        assert recursive is True
        if self._fail_list:
            raise RuntimeError("boom")
        return [_NS(object_name=k) for k in sorted(self.keys) if k.startswith(prefix)]

    def remove_objects(self, _bucket, delete_objects):
        if self._fail_remove:
            raise RuntimeError("boom")
        names = [d.name for d in delete_objects]
        self.removed.extend(names)
        self.keys -= set(names)
        return [object()] * self._per_object_errors


def _strict(fake):
    storage = _storage()
    storage._client = fake
    return storage


def test_delete_prefix_strict_removes_only_that_prefix_and_is_idempotent():
    fake = _FakeMinio({"u1/a.webp", "u1/b.webp", "u2/c.webp"})
    storage = _strict(fake)
    assert _asyncio.run(storage.delete_prefix_strict(prefix="u1/")) == 2
    assert fake.keys == {"u2/c.webp"}
    assert _asyncio.run(storage.delete_prefix_strict(prefix="u1/")) == 0  # repeat: nothing left, still success


def test_strict_methods_raise_instead_of_swallowing_failures():
    with pytest.raises(StorageOperationError):
        _asyncio.run(_strict(_FakeMinio({"k"}, fail_list=True)).list_keys(prefix="k"))
    with pytest.raises(StorageOperationError):
        _asyncio.run(_strict(_FakeMinio({"k"}, fail_remove=True)).delete_strict(keys=["k"]))
    with pytest.raises(StorageOperationError):
        _asyncio.run(_strict(_FakeMinio({"k"}, per_object_errors=1)).delete_strict(keys=["k"]))


def test_strict_delete_of_missing_bucket_or_keys_succeeds_and_empty_prefix_is_refused():
    assert _asyncio.run(_strict(_FakeMinio(exists=False)).delete_prefix_strict(prefix="u1/")) == 0
    assert _asyncio.run(_strict(_FakeMinio()).delete_strict(keys=[])) == 0
    with pytest.raises(ValueError):
        _asyncio.run(_strict(_FakeMinio({"k"})).list_keys(prefix=""))
    assert StorageOperationError("x").error_code == "STORAGE_ERROR"
