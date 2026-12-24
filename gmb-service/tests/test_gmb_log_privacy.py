"""Log privacy: Google resource ids, page tokens and OAuth tokens never reach a gmb log line or a Google
error message. Synthetic identifiers only."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.core.config import get_settings
from app.core.log_privacy import QUIET_LOGGERS, configure_gmb_logging, redact_google
from app.services.google_client import GoogleBusinessProfileClient, GoogleResourceNotFoundError
from sendlo_shared.logging import configure_logging

ACCOUNT, LOCATION, REVIEW, PAGE_TOKEN = "998877665544", "112233445566", "rev-SYNTH-0001", "SYNTHPAGETOKEN123"
TOKEN = "ya29.SYNTHETIC"
SECRETS = (ACCOUNT, LOCATION, REVIEW, PAGE_TOKEN, TOKEN)


@pytest.fixture
def isolated_logging():
    root = logging.getLogger()
    saved = (list(root.handlers), root.level, {n: logging.getLogger(n).level for n in QUIET_LOGGERS})
    yield
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    for name, level in saved[2].items():
        logging.getLogger(name).setLevel(level)


def _clean(text: str) -> bool:
    return not any(s in text for s in SECRETS)


@pytest.mark.parametrize("raw", [
    f"https://mybusiness.googleapis.com/v4/accounts/{ACCOUNT}/locations/{LOCATION}/reviews/{REVIEW}",
    f"GET https://mybusinessbusinessinformation.googleapis.com/v1/accounts/{ACCOUNT}/locations?pageToken={PAGE_TOKEN}&readMask=name",
    f'{{"reviews": [], "nextPageToken": "{PAGE_TOKEN}"}}',
    "Authorization: Bearer ya29.SYNTHETIC-token_value",
    f"https://oauth2.googleapis.com/token?refresh_token={PAGE_TOKEN}",
])
def test_redact_google_masks_ids_and_tokens(raw):
    out = redact_google(raw)
    assert _clean(out) and ("<id>" in out or "<redacted>" in out)


def test_redaction_keeps_non_identifying_text():
    text = "Google rejected the request (400) for https://mybusiness.googleapis.com/v4/categories:batchGet"
    assert redact_google(text) == text


def test_log_lines_messages_extras_and_tracebacks_are_redacted(isolated_logging, capsys):
    configure_gmb_logging("gmb-service.test", "INFO")
    log = logging.getLogger("gmb-service.test")
    url = f"https://mybusiness.googleapis.com/v4/accounts/{ACCOUNT}/locations/{LOCATION}/reviews?pageToken={PAGE_TOKEN}"
    log.info("fetching %s", url, extra={"url": url, "google_error": {"url": url}})
    try:
        raise RuntimeError(f"Google denied access (403) for {url}")
    except RuntimeError:
        log.exception("google_api.crashed")
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert len(lines) == 2 and "Traceback" in lines[1].get("exc_info", "")
    assert _clean(out) and "accounts/<id>/locations/<id>" in out


def test_httpx_request_lines_are_not_logged_but_warnings_are(isolated_logging, capsys):
    configure_gmb_logging("gmb-service.test", "INFO")
    logging.getLogger("httpx").info('HTTP Request: GET https://x/accounts/%s?pageToken=%s "HTTP/1.1 200 OK"', ACCOUNT, PAGE_TOKEN)
    logging.getLogger("httpx").warning("httpx warning for accounts/%s", ACCOUNT)
    out = capsys.readouterr().out
    assert "HTTP Request" not in out and "httpx warning" in out and _clean(out)


def test_debug_level_never_logs_openai_bodies_or_httpcore_traces(isolated_logging, capsys):
    configure_gmb_logging("gmb-service.test", "DEBUG")
    logging.getLogger("openai._base_client").debug("Request options: {'json_data': {'messages': 'AUDIT PROMPT'}}")
    logging.getLogger("httpcore.http11").debug("send_request_headers.started")
    logging.getLogger("gmb-service.test").debug("own debug line")
    out = capsys.readouterr().out
    assert "AUDIT PROMPT" not in out and "send_request_headers" not in out and "own debug line" in out


def test_the_shared_setup_used_by_other_services_is_unchanged(isolated_logging):
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)
    configure_logging("other-service", "INFO")  # what every non-gmb service calls
    assert all(logging.getLogger(n).level == logging.NOTSET for n in QUIET_LOGGERS)
    assert not any(type(h.formatter).__name__ == "RedactingFormatter" for h in logging.getLogger().handlers)


def test_configure_gmb_logging_is_idempotent(isolated_logging):
    configure_gmb_logging("gmb-service.test", "INFO")
    from app.core.log_privacy import install_log_privacy

    install_log_privacy()
    formatter = logging.getLogger().handlers[0].formatter
    assert type(formatter).__name__ == "RedactingFormatter" and type(formatter.inner).__name__ != "RedactingFormatter"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 429, 400, 500])
async def test_google_error_messages_carry_no_ids(status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": status, "message": "synthetic"}})

    client = GoogleBusinessProfileClient(get_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(Exception) as exc:
        await client.get_location(access_token=TOKEN, location_resource=f"locations/{LOCATION}")
    message = getattr(exc.value, "message", str(exc.value))
    assert _clean(str(exc.value)) and _clean(message) and "locations/<id>" in message


@pytest.mark.asyncio
async def test_transport_errors_carry_no_ids():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    client = GoogleBusinessProfileClient(get_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(Exception) as exc:
        await client.get_location(access_token=TOKEN, location_resource=f"locations/{LOCATION}")
    assert _clean(str(exc.value)) and "locations/<id>" in str(exc.value)


def _mock_client(status: int) -> GoogleBusinessProfileClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": status, "message": "synthetic"}})

    return GoogleBusinessProfileClient(get_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.asyncio
async def test_a_real_google_failure_logged_with_traceback_is_masked(isolated_logging, capsys):
    configure_gmb_logging("gmb-service.test", "INFO")
    try:
        await _mock_client(403).get_location(access_token=TOKEN, location_resource=f"locations/{LOCATION}")
    except Exception:
        logging.getLogger("gmb-service.test").exception("gmb.sync_failed")
    out = capsys.readouterr().out
    assert "Traceback" in out and "google_api.error" in out and "locations/<id>" in out and _clean(out)


@pytest.mark.asyncio
async def test_api_error_responses_and_the_handler_log_are_masked(isolated_logging, capsys):
    """The shared AppException handler returns the exception message to the client and logs it as `detail`."""
    from fastapi import FastAPI

    from sendlo_shared.exceptions.handlers import register_exception_handlers

    configure_gmb_logging("gmb-service.test", "INFO")
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/probe")
    async def probe():
        await _mock_client(403).get_location(access_token=TOKEN, location_resource=f"locations/{LOCATION}")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        response = await http.get("/probe")
    body = response.text
    out = capsys.readouterr().out
    assert response.status_code >= 400 and "locations/<id>" in body and _clean(body)
    assert "app_exception" in out and "locations/<id>" in out and _clean(out)


def test_paged_request_urls_in_structured_fields_are_masked(isolated_logging, capsys):
    from app.services.google_client import _redact_url

    url = f"https://mybusiness.googleapis.com/v4/accounts/{ACCOUNT}/locations/{LOCATION}/reviews?pageToken={PAGE_TOKEN}&access_token=ya29.SYNTHETIC"
    configure_gmb_logging("gmb-service.test", "INFO")
    logging.getLogger("gmb-service.test").error("google_api.error", extra={"google_error": {"url": url}, "url": _redact_url(url)})
    out = capsys.readouterr().out
    assert "accounts/<id>/locations/<id>" in out and "pageToken=<redacted>" in out and _clean(out)


def test_uvicorn_own_handlers_are_redacted_too(isolated_logging, capsys):
    """uvicorn's CLI attaches plain-text handlers to its loggers (propagate=False) before the app is imported."""
    import sys

    err = logging.getLogger("uvicorn.error")
    saved = (list(err.handlers), err.propagate)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    err.handlers[:] = [handler]
    err.propagate = False
    try:
        configure_gmb_logging("gmb-service.test", "INFO")
        try:
            raise RuntimeError(f"Exception in ASGI application for accounts/{ACCOUNT}/locations/{LOCATION}?pageToken={PAGE_TOKEN}")
        except RuntimeError:
            err.exception("Exception in ASGI application for accounts/%s/locations/%s", ACCOUNT, LOCATION)
        out = capsys.readouterr().out
        assert "Exception in ASGI application for accounts/<id>/locations/<id>" in out and _clean(out)
        assert "Traceback" in out and out.rstrip().endswith("\nRuntimeError")
    finally:
        err.handlers[:], err.propagate = saved


# ----------------------------------------------------------------------
# GMB invalid_grant fix: the OAuth token path, end to end through the real
# client (respx-mocked token endpoint), the real `GmbOAuthService`
# retirement, and the real JSON logging pipeline. Asserts BOTH that the
# diagnostics operators need are present (Google's error code + description,
# the Sendlo account id) and that no credential is emitted — checked on the
# raw records (so the guarantee never depends on the output redactor) and on
# the final output.
# ----------------------------------------------------------------------
_OAUTH_SECRETS = (
    "GOCSPX-SYNTH-PRIVACY-SECRET",
    "1//0SYNTH-PRIVACY-REFRESH",
    "ya29.SYNTH-PRIVACY-ACCESS",
    "4/0SYNTH-PRIVACY-CODE",
)


@pytest.mark.asyncio
async def test_oauth_token_failures_log_diagnostics_but_never_credentials(isolated_logging, capsys, caplog, db_session):
    import uuid
    from datetime import datetime, timedelta, timezone

    import respx

    from app.core.config import Settings
    from app.repositories.gmb_account_repository import GmbAccountRepository
    from app.repositories.oauth_state_repository import OAuthStateRepository
    from app.services.google_client import GoogleOAuthError, GoogleOAuthGrantInvalidError
    from app.services.oauth_service import GmbOAuthService

    client_secret, refresh_token, access_token, auth_code = _OAUTH_SECRETS
    token_url = "https://oauth2.googleapis.com/token"
    configure_gmb_logging("gmb-service.test", "DEBUG")
    # `configure_gmb_logging` replaces the root handlers; re-attach pytest's
    # capture handler so the RAW records (before any output redaction) are
    # inspected too.
    logging.getLogger().addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG)
    client = GoogleBusinessProfileClient(
        Settings(GMB_OAUTH_TOKEN_URL=token_url, GMB_CLIENT_ID="synth.apps.googleusercontent.com", GMB_CLIENT_SECRET=client_secret)
    )
    accounts = GmbAccountRepository(db_session)
    account = await accounts.upsert_by_google_user_id(
        user_id=uuid.uuid4(), google_user_id=f"privacy-{uuid.uuid4().hex}", access_token=access_token,
        refresh_token=refresh_token, token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        scope="openid", email=None,
    )
    service = GmbOAuthService(
        settings=get_settings(), oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=accounts, google_client=client,
    )

    with respx.mock:
        respx.post(token_url).mock(return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."}))
        with pytest.raises(GoogleOAuthGrantInvalidError):
            await service.get_valid_access_token(account)
        respx.post(token_url).mock(return_value=httpx.Response(
            401, json={"error": "invalid_client", "error_description": "The OAuth client was not found."}))
        with pytest.raises(GoogleOAuthError):
            await client.exchange_code_for_tokens(code=auth_code)
        respx.post(token_url).mock(side_effect=httpx.ReadTimeout("timed out"))
        with pytest.raises(GoogleOAuthError):
            await client.refresh_access_token(refresh_token=refresh_token)
        respx.post(token_url).mock(return_value=httpx.Response(
            200, json={"access_token": access_token, "refresh_token": refresh_token, "expires_in": 3599,
                       "refresh_token_expires_in": 604799}))
        await client.exchange_code_for_tokens(code=auth_code)

    raw = "\n".join(json.dumps(r.__dict__, default=str) for r in caplog.records)
    out = capsys.readouterr().out
    for text in (raw, out):
        for secret in _OAUTH_SECRETS:
            assert secret not in text, f"credential leaked: {secret[:8]}..."
        assert "invalid_grant" in text and "Token has been expired or revoked." in text
        assert "invalid_client" in text and "The OAuth client was not found." in text
        assert str(account.id) in text  # the Sendlo account id is on the retirement line
        assert "604799" in text  # refresh_token_expires_in is visible
    lines = [json.loads(line) for line in out.splitlines() if line.strip()]
    retired = [line for line in lines if line.get("message") == "gmb_account.grant_invalid"]
    assert len(retired) == 1
    assert retired[0]["gmb_account_id"] == str(account.id)
    assert retired[0]["retirement_outcome"] == "retired"
    assert retired[0]["oauth_error"] == "invalid_grant"
    assert retired[0]["oauth_error_description"] == "Token has been expired or revoked."


# --- Together with the shared filter ---


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [["gmb"], ["gmb", "gmb"], ["shared", "gmb"], ["gmb", "shared"]])
async def test_google_and_database_redaction_apply_together(isolated_logging, capsys, db_session, order):
    """A real PostgreSQL error that quotes a row, raised while talking to Google, in one traceback."""
    from sqlalchemy import text

    from app.core import log_privacy
    from sendlo_shared.logging import privacy as shared

    configure_gmb_logging("gmb-service.test", "INFO")
    for step in order:
        (log_privacy if step == "gmb" else shared).install_log_privacy()

    url = f"https://mybusiness.googleapis.com/v4/accounts/{ACCOUNT}/locations/{LOCATION}/reviews/{REVIEW}?pageToken={PAGE_TOKEN}"
    # Built here: a traceback shows the source of the line that raises.
    review = {"body": f"Meera was rude, accounts/{ACCOUNT}"}
    denied = GoogleResourceNotFoundError(f"Google denied {url} (Authorization: Bearer {TOKEN}, call +919876543210)")
    with pytest.raises(GoogleResourceNotFoundError) as caught:
        try:
            async with db_session.begin_nested():
                await db_session.execute(text("SELECT CAST(CAST(:body AS text) AS uuid)"), review)
        except Exception as exc:
            raise denied from exc
    logging.getLogger("gmb-service.test").error(
        "sync.failed", exc_info=caught.value, extra={"contact": "+919876543210", "api_key": "AIza" + "x" * 35}
    )

    [line] = capsys.readouterr().out.splitlines()  # written once
    assert _clean(line) and not any(value in line for value in ("Meera", "9876543210", "AIza"))
    logged = json.loads(line)
    assert "sqlstate=22P02" in logged["exc_info"] and "accounts/<id>/locations/<id>/reviews/<id>" in logged["exc_info"] and "Traceback" in logged["exc_info"]
    [handler] = logging.getLogger().handlers
    assert type(handler.formatter) is log_privacy.RedactingFormatter
    assert not isinstance(handler.formatter.inner, shared.RedactingFormatter)
    assert logging.getLogger("openai").level == logging.INFO


@pytest.mark.asyncio
@pytest.mark.parametrize("error, stored", [
    (GoogleResourceNotFoundError(f"no accounts/{ACCOUNT} pageToken={PAGE_TOKEN}"), r"no accounts/<id> pageToken=<redacted>"),
    (RuntimeError(f"cannot publish 'Meera was rude' for accounts/{ACCOUNT}"), r"RuntimeError at gmb_event_publisher\.py:\d+"),
    (ConnectionError(f"no route for accounts/{ACCOUNT} pageToken={PAGE_TOKEN}"), r"ConnectionError at gmb_event_publisher\.py:\d+"),
])
@pytest.mark.parametrize("last_attempt", [False, True])
async def test_the_event_publisher_stores_a_safe_error(isolated_logging, capsys, db_session, monkeypatch, error, stored, last_attempt):
    import re
    import uuid

    from app.repositories.gmb_event_outbox_repository import GmbEventOutboxRepository
    from app.workers import gmb_event_publisher
    from sendlo_shared.event_bus import GmbPostPublishedEvent

    async def refuse(event):
        raise error

    configure_gmb_logging("gmb-service.test", "INFO")
    monkeypatch.setattr(gmb_event_publisher.event_publisher, "publish", refuse)
    repo = GmbEventOutboxRepository(db_session)
    event = GmbPostPublishedEvent(user_id=str(uuid.uuid4()), gmb_location_id="l", post_id="p", schedule_id="s")
    repo.enqueue(event)
    await db_session.flush()
    [row] = await repo.list_due(limit=1, now=gmb_event_publisher.utcnow())
    settings = get_settings().model_copy(update={"gmb_event_outbox_max_publish_attempts": 1 if last_attempt else 5})

    outcome = await gmb_event_publisher._process_row(row, repo=repo, settings=settings)

    assert outcome == (gmb_event_publisher.OUTCOME_FAILED if last_attempt else gmb_event_publisher.OUTCOME_RETRY_SCHEDULED, type(error).__name__)
    assert re.fullmatch(stored, row.last_error)
    out = capsys.readouterr().out
    assert _clean(out) and "Meera" not in out and "gmb_event_outbox." in out
