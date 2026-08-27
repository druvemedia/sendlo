"""Tests for `RequestContextLogMiddleware`'s Phase 0C Stage 4 fix: request
context must be cleared on both the success path and when the wrapped
handler raises — previously `clear_request_context()` only ran after the
success-path logging, so an unhandled exception left the request id/user id
set for whatever ran next on the same task.

Calls `.dispatch()` directly (not through a real ASGI request via
`TestClient`) so the test runs in the same coroutine/context as the
assertion — `TestClient` runs the app in a separate thread with its own
top-level `contextvars.Context`, which would make an outer-scope
`get_current_request_id()` check trivially pass regardless of whether the
fix works.
"""

import pytest
from starlette.requests import Request
from starlette.responses import Response

from sendlo_shared.logging import clear_request_context, get_current_request_id
from sendlo_shared.middleware import RequestContextLogMiddleware


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/test",
        "scheme": "http",
        "server": ("testserver", 80),
        "headers": raw_headers,
        "query_string": b"",
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_context_is_set_during_call_next_on_the_success_path():
    clear_request_context()
    middleware = RequestContextLogMiddleware(app=None)
    captured = {}

    async def fake_call_next(request):
        captured["request_id_during_request"] = get_current_request_id()
        return Response("ok", status_code=200)

    await middleware.dispatch(_make_request(), fake_call_next)

    assert captured["request_id_during_request"] is not None


@pytest.mark.asyncio
async def test_context_is_cleared_after_a_successful_response():
    clear_request_context()
    middleware = RequestContextLogMiddleware(app=None)

    async def fake_call_next(request):
        return Response("ok", status_code=200)

    await middleware.dispatch(_make_request(), fake_call_next)

    assert get_current_request_id() is None


@pytest.mark.asyncio
async def test_context_is_cleared_even_when_call_next_raises():
    clear_request_context()
    middleware = RequestContextLogMiddleware(app=None)

    async def failing_call_next(request):
        raise RuntimeError("kaboom")

    with pytest.raises(RuntimeError):
        await middleware.dispatch(_make_request(), failing_call_next)

    assert get_current_request_id() is None


@pytest.mark.asyncio
async def test_the_configured_or_generated_request_id_is_echoed_on_success():
    clear_request_context()
    middleware = RequestContextLogMiddleware(app=None)

    async def fake_call_next(request):
        return Response("ok", status_code=200)

    response = await middleware.dispatch(
        _make_request(headers={"X-Request-ID": "caller-supplied-id"}), fake_call_next
    )

    assert response.headers["X-Request-ID"] == "caller-supplied-id"
