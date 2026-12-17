"""Audit PH-05: decodes uploaded images in a few threads of their own, so the API's event loop keeps serving
everyone else while a photo or logo is processed (Pillow releases the GIL for its heavy work).

Two limits with the same size:
  * a slot, taken BEFORE an upload's bytes are read into memory, so waiting requests hold no image;
  * the thread pool, which still holds when a request is cancelled: its thread can't be stopped and finishes first.
"""

from __future__ import annotations

import asyncio
import functools
import weakref
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from app.core.config import get_settings


class ImageProcessingPool:
    def __init__(self, workers: int) -> None:
        self._workers = workers
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gmb-image")
        # An asyncio.Semaphore belongs to one event loop; a process has one, the test suite one per test.
        self._slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            weakref.WeakKeyDictionary()
        )

    @asynccontextmanager
    async def slot(self) -> AsyncIterator:
        """Waits for a free slot, then yields `run(fn, *args, **kwargs)`, which awaits `fn` in a pool thread and
        raises whatever it raises."""
        loop = asyncio.get_running_loop()
        async with self._slots.setdefault(loop, asyncio.Semaphore(self._workers)):

            async def run(fn, /, *args, **kwargs):
                return await loop.run_in_executor(self._executor, functools.partial(fn, *args, **kwargs))

            yield run


@functools.cache
def _pool() -> ImageProcessingPool:
    return ImageProcessingPool(get_settings().gmb_image_processing_concurrency)


def image_processing_slot():
    """A slot of this process's one pool."""
    return _pool().slot()
