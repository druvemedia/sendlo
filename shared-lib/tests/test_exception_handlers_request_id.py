"""Tests for the shared exception handlers' Phase 0C Stage 4 fix:
`ResponseMetadata.request_id` must be populated with the same X-Request-ID
the request carried (or was assigned by `RequestContextLogMiddleware`),
matching what the response header already carries — for clients reading
only the JSON body. No real infra needed: pure in-process FastAPI
`TestClient` against a minimal app wiring the real middleware + handlers.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from sendlo_shared.constants import REQUEST_ID_HEADER
from sendlo_shared.exceptions import NotFoundException, register_exception_handlers
from sendlo_shared.middleware import RequestContextLogMiddleware


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestContextLogMiddleware)
    register_exception_handlers(app)

    @app.get("/not-found")
    async def _not_found():
        raise NotFoundException("nope")

    @app.get("/unhandled")
    async def _unhandled():
        raise RuntimeError("kaboom")

    @app.get("/teapot")
    async def _teapot():
        raise HTTPException(status_code=418, detail="teapot")

    @app.post("/validated")
    async def _validated(payload: dict):
        return payload

    return app


def test_app_exception_response_includes_the_sent_request_id():
    client = TestClient(_make_app(), raise_server_exceptions=False)

    response = client.get("/not-found", headers={REQUEST_ID_HEADER: "test-request-id-1"})

    assert response.status_code == 404
    assert response.json()["metadata"]["request_id"] == "test-request-id-1"
    assert response.headers[REQUEST_ID_HEADER] == "test-request-id-1"


def test_app_exception_response_includes_an_auto_generated_request_id():
    client = TestClient(_make_app(), raise_server_exceptions=False)

    response = client.get("/not-found")

    body_request_id = response.json()["metadata"]["request_id"]
    assert body_request_id
    assert body_request_id == response.headers[REQUEST_ID_HEADER]


def test_unhandled_exception_response_has_the_standard_envelope_shape():
    """A truly-unregistered exception is caught by Starlette's
    `ServerErrorMiddleware`, which sits *outside* `RequestContextLogMiddleware`
    — by the time this handler runs, that middleware's own exception path
    has already cleared the request-scoped context (see the comment on
    `handle_unhandled_exception`). `metadata.request_id` is therefore
    verified here as legitimately absent for this one path — the same is
    already true of the `X-Request-ID` response header, unrelated to this
    change — while confirming the rest of the envelope is still correct.
    """
    client = TestClient(_make_app(), raise_server_exceptions=False)

    response = client.get("/unhandled", headers={REQUEST_ID_HEADER: "test-request-id-2"})

    assert response.status_code == 500
    body = response.json()
    assert body["success"] is False
    assert body["message"] == "An unexpected error occurred"
    assert body["metadata"] is None


def test_http_exception_response_includes_the_sent_request_id():
    client = TestClient(_make_app(), raise_server_exceptions=False)

    response = client.get("/teapot", headers={REQUEST_ID_HEADER: "test-request-id-3"})

    assert response.status_code == 418
    assert response.json()["metadata"]["request_id"] == "test-request-id-3"


def test_validation_error_response_includes_the_sent_request_id():
    client = TestClient(_make_app(), raise_server_exceptions=False)

    response = client.post(
        "/validated",
        content=b"not-json",
        headers={REQUEST_ID_HEADER: "test-request-id-4", "Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["metadata"]["request_id"] == "test-request-id-4"


def test_status_code_and_error_shape_are_unchanged():
    """Confirms adding metadata didn't touch status codes or the existing
    success/errors envelope shape."""
    client = TestClient(_make_app(), raise_server_exceptions=False)

    response = client.get("/not-found", headers={REQUEST_ID_HEADER: "test-request-id-5"})
    body = response.json()

    assert response.status_code == 404
    assert body["success"] is False
    assert body["errors"]
    assert body["message"] == "nope"
