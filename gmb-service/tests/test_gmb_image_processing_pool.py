"""Audit PH-05: photo and logo decoding no longer runs on the API's event loop.

Before the fix `normalize_photo` / `normalize_logo` / `process_logo` ran synchronously inside the request handler: while
one batch was decoded the whole gmb-service API stopped answering. Now they run in a small, bounded thread pool
(`GMB_IMAGE_PROCESSING_CONCURRENCY`), and a request waits for a slot before it reads its image into memory.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from PIL import Image

import app.services.gmb_logo_service as logo_module
import app.services.location_photo_service as photo_module
from app.core.config import get_settings
from app.services.image.photo_normalizer import PhotoValidationError, normalize_photo
from tests.image_test_utils import make_image, make_logo
from tests.test_gmb_location_photo_api import _client, _jpeg, _owned, _upload, env  # noqa: F401
from tests.test_gmb_logo_api import _post, wired  # noqa: F401
from tests.test_gmb_post_image_service import _location

pytestmark = pytest.mark.asyncio


class _Probe:
    """A blocking job that records how many run at the same time."""

    def __init__(self, seconds: float = 0.15):
        self.seconds, self.lock = seconds, threading.Lock()
        self.running = self.peak = self.calls = 0
        self.started = threading.Event()
        self.threads: set[str] = set()

    def __call__(self, value):
        with self.lock:
            self.running += 1
            self.calls += 1
            self.peak = max(self.peak, self.running)
            self.threads.add(threading.current_thread().name)
        self.started.set()
        time.sleep(self.seconds)
        with self.lock:
            self.running -= 1
        return value * 2


def ImageProcessingPool(workers):  # noqa: N802 - imported late, so the API tests below also run on older code
    from app.services.image.processing_pool import ImageProcessingPool as Pool

    return Pool(workers)


async def _in_slot(pool, fn, *args):
    async with pool.slot() as run:
        return await run(fn, *args)


async def test_no_more_than_the_configured_number_run_at_once():
    pool, probe = ImageProcessingPool(2), _Probe()
    results = await asyncio.gather(*(_in_slot(pool, probe, i) for i in range(7)))
    assert results == [i * 2 for i in range(7)]
    assert probe.peak == 2 and probe.calls == 7
    assert len(probe.threads) <= 2 and all(name.startswith("gmb-image") for name in probe.threads)


async def test_the_event_loop_keeps_running_while_images_are_processed():
    pool, probe = ImageProcessingPool(2), _Probe(seconds=0.5)
    work = asyncio.gather(*(_in_slot(pool, probe, i) for i in range(4)))
    ticks, started = 0, time.monotonic()
    while not work.done():
        await asyncio.sleep(0.01)
        ticks += 1
    await work
    assert time.monotonic() - started >= 0.9  # two rounds of 0.5 s ran in the pool...
    assert ticks >= 40  # ...while the loop kept serving other tasks


async def test_an_error_reaches_the_caller_and_frees_the_slot():
    pool = ImageProcessingPool(1)

    def boom(_):
        raise PhotoValidationError("corrupt_image")

    with pytest.raises(PhotoValidationError):
        await _in_slot(pool, boom, 1)
    assert await asyncio.wait_for(_in_slot(pool, _Probe(0), 21), 2) == 42  # the only slot is free again


async def test_the_process_pool_uses_the_setting():
    from app.services.image import processing_pool

    processing_pool._pool.cache_clear()
    try:
        assert processing_pool._pool()._workers == get_settings().gmb_image_processing_concurrency  # noqa: SLF001
    finally:
        processing_pool._pool.cache_clear()


async def test_the_pixel_limit_is_enforced_in_the_worker_threads(monkeypatch):
    """The decompression-bomb guard no longer relies on `warnings` (process-global, not thread-safe)."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 500 * 500)
    pool = ImageProcessingPool(2)

    def check(_):
        try:
            normalize_photo(make_image(800, 600), max_input_dimension=10_000, max_dimension=2000,
                            min_dimension=250, min_bytes=1, max_bytes=10_000_000)
        except PhotoValidationError as exc:
            return exc.reason
        return "accepted"

    assert await asyncio.gather(*(_in_slot(pool, check, i) for i in range(4))) == ["too_many_pixels"] * 4


# ------------------------------------------------------------------------------------- through the real API
def _slow(real, probe: _Probe):
    def slow(*args, **kwargs):
        probe(1)  # blocks its thread like a large decode
        return real(*args, **kwargs)
    return slow


async def _latency_of_an_unrelated_request() -> float:
    async with _client() as c:
        started = time.monotonic()
        assert (await c.get("/openapi.json")).status_code == 200
        return time.monotonic() - started


async def _while_started(probe: _Probe, upload) -> tuple[float, float]:
    """Runs the upload; returns (the longest the event loop stood still meanwhile, the latency of an unrelated
    request sent while an image was being processed)."""
    task = asyncio.create_task(upload)
    worst, last, latency = 0.0, time.monotonic(), None
    while not task.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
        if latency is None and probe.started.is_set() and probe.running:
            latency = await _latency_of_an_unrelated_request()
            last = time.monotonic()
    resp = await task
    assert resp.status_code in (200, 202), resp.text
    assert probe.started.is_set(), "the image job never started"
    return worst, latency if latency is not None else float("inf")


async def test_the_api_answers_other_requests_during_a_photo_batch(env, monkeypatch):
    await _latency_of_an_unrelated_request()  # builds and caches the schema first
    probe = _Probe(seconds=0.8)
    monkeypatch.setattr(photo_module, "normalize_photo", _slow(photo_module.normalize_photo, probe))
    owner, loc = await _owned(env)
    stall, latency = await _while_started(probe, _upload(owner, loc.id, [_jpeg(), _jpeg(810, 600), _jpeg(820, 600)]))
    assert stall < 0.5, f"the event loop stood still for {stall:.2f}s during the batch"
    assert latency < 0.5, f"an unrelated request waited {latency:.2f}s for the batch"
    assert probe.calls == 3


async def test_the_api_answers_other_requests_during_a_logo_upload(db_session, wired, monkeypatch):
    await _latency_of_an_unrelated_request()
    probe = _Probe(seconds=0.8)
    monkeypatch.setattr(logo_module, "normalize_logo", _slow(logo_module.normalize_logo, probe))
    owner, loc = await _location(db_session)
    stall, latency = await _while_started(probe, _post(owner, loc.id, make_logo(300, 150)))
    assert stall < 0.5, f"the event loop stood still for {stall:.2f}s during the logo upload"
    assert latency < 0.5, f"an unrelated request waited {latency:.2f}s for the logo"
