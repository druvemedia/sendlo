"""Audit PH-01: `MinioObjectStorage.download_strict` tells "the object does not exist" from "the store could not be
read". Only MinIO's own NoSuchKey/NoSuchObject answer is `None`; everything else raises, so a caller never turns an
outage into a permanent "missing" verdict. The MinIO client is replaced on the instance, as in `test_storage.py`."""

import pytest
from minio.error import S3Error

from sendlo_shared.storage import MinioObjectStorage, StorageOperationError, StoredObjectTooLargeError

pytestmark = pytest.mark.asyncio


def _s3(code: str) -> S3Error:
    return S3Error(None, code, "msg", "res", "req", "host")


class _Response:
    def __init__(self, data: bytes, *, content_length: int | None = None):
        self._data = data
        self.headers = {} if content_length is None else {"Content-Length": str(content_length)}
        self.closed = self.released = False

    def read(self, n):
        return self._data[:n]

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


def _storage(answer) -> MinioObjectStorage:
    storage = MinioObjectStorage(endpoint="minio:9000", access_key="k", secret_key="secret-should-not-leak",
                                 secure=False, bucket="photos", public_base_url="http://x/photos")

    class _Client:
        calls: list[str] = []

        def get_object(self, bucket, key):
            self.calls.append("get_object")
            if isinstance(answer, BaseException):
                raise answer
            return answer

        def stat_object(self, bucket, key):  # pragma: no cover - must not be used
            raise AssertionError("download_strict must not rely on HEAD")

    storage._client = _Client()  # noqa: SLF001 - test seam
    return storage


async def test_bytes_are_returned_and_the_connection_released():
    resp = _Response(b"jpeg", content_length=4)
    assert await _storage(resp).download_strict(key="k", max_bytes=10) == b"jpeg"
    assert resp.closed and resp.released


@pytest.mark.parametrize("code", ["NoSuchKey", "NoSuchObject"])
async def test_only_a_confirmed_missing_object_is_none(code):
    assert await _storage(_s3(code)).download_strict(key="k", max_bytes=10) is None


@pytest.mark.parametrize(
    "error",
    [
        _s3("NoSuchBucket"),  # a wrong or unrestored store says nothing about one object
        _s3("AccessDenied"),
        _s3("InternalError"),
        ConnectionError("connection refused"),
        TimeoutError("read timed out"),
        OSError("network unreachable"),
    ],
)
async def test_every_other_failure_raises_a_storage_error(error, caplog):
    with pytest.raises(StorageOperationError) as raised:
        await _storage(error).download_strict(key="k", max_bytes=10)
    assert not isinstance(raised.value, StoredObjectTooLargeError)
    assert "secret-should-not-leak" not in str(raised.value) + caplog.text


async def test_an_object_above_the_limit_is_too_large_not_missing():
    resp = _Response(b"x" * 11, content_length=11)
    with pytest.raises(StoredObjectTooLargeError):
        await _storage(resp).download_strict(key="k", max_bytes=10)
    assert resp.closed and resp.released


async def test_a_body_shorter_than_announced_is_a_storage_error():
    with pytest.raises(StorageOperationError):
        await _storage(_Response(b"jp", content_length=4)).download_strict(key="k", max_bytes=10)
