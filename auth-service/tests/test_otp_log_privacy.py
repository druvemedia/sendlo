"""A one-time code or a full phone number never reaches the logs, whatever
the SMS provider does.

MSG91 is replaced by a real local HTTP server and the real `httpx` client
talks to it, with the production logging setup at DEBUG: the URL carries the
code and the number, and it is the HTTP library that used to log it. No SMS
is ever sent.
"""

import asyncio
import io
import json
import logging
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from app.api import deps
from app.core.config import Settings, get_settings
from app.main import app
from app.services import sms_sender as sms_module
from app.services.email_sender import EmailSender
from app.services.sms_sender import SmsSender
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import configure_logging
from sendlo_shared.logging.privacy import install_log_privacy

PHONE = "+919876543210"
DIGITS = "9876543210"
CODE = "482913"
EMAIL = "asha@example.com"
TOUCHED = ("", "httpx", "httpcore", "h2", "hpack", "uvicorn", "uvicorn.error", "uvicorn.access", "aio_pika", "aiormq")


@pytest.fixture
def logs():
    """Everything the service writes, including uvicorn's own handler."""
    loggers = [logging.getLogger(name) for name in TOUCHED]
    saved = [(list(log.handlers), log.level, log.propagate) for log in loggers]
    stream = io.StringIO()
    uvicorn = logging.getLogger("uvicorn")
    uvicorn.handlers[:], uvicorn.propagate = [logging.StreamHandler(stream)], False
    configure_logging("auth-service", "DEBUG", protect_credentials=True)
    logging.getLogger().handlers[0].setStream(stream)
    yield stream
    for log, (handlers, level, propagate) in zip(loggers, saved):
        log.handlers[:], log.propagate = handlers, propagate
        log.setLevel(level)


def _events(logs: io.StringIO, name: str) -> list[dict]:
    lines = [json.loads(line) for line in logs.getvalue().splitlines() if line.startswith("{")]
    return [line for line in lines if line["message"] == name]


@asynccontextmanager
async def _msg91(monkeypatch, *, status: int = 200, body: str = "{}", hang_up: bool = False):
    """A stand-in for MSG91. Yields the request lines it received. `{query}`
    in `body` is replaced by the query string, i.e. it echoes our secrets."""
    received: list[str] = []

    async def answer(reader, writer):
        request_line = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0].decode()
        received.append(request_line)
        if not hang_up:
            payload = body.replace("{query}", request_line.split("?", 1)[1].split(" ")[0]).encode()
            head = f"HTTP/1.1 {status} X\r\ncontent-length: {len(payload)}\r\nconnection: close\r\n\r\n"
            writer.write(head.encode() + payload)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    monkeypatch.setattr(sms_module, "_MSG91_OTP_URL", f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/v5/otp")
    async with server:
        yield received


def _sender() -> SmsSender:
    settings = Settings(MSG91_API_KEY="test-auth-key-123", MSG91_SENDER_ID="SENDLO", MSG91_TEMPLATE_ID="tmpl")
    return SmsSender(settings, http_client=httpx.AsyncClient(trust_env=False, timeout=5))


def _assert_clean(text: str) -> None:
    for secret in (CODE, DIGITS, "test-auth-key-123", "/api/v5/otp"):
        assert secret not in text


@pytest.mark.asyncio
async def test_successful_send_logs_the_outcome_only(logs, monkeypatch):
    async with _msg91(monkeypatch, body='{"type": "success", "request_id": "34676b6d426b303131363537"}') as received:
        await _sender().send_otp_sms(phone=PHONE, code=CODE)

    assert f"otp={CODE}" in received[0] and f"mobile=91{DIGITS}" in received[0]  # it really was in the URL
    (event,) = _events(logs, "sms_sender.accepted")
    assert event["status_code"] == 200 and event["latency_ms"] >= 0
    assert event["provider_request_id"] == "34676b6d426b303131363537"
    assert event["phone"] == "+91********10"
    _assert_clean(logs.getvalue())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "event_name"),
    [
        ({"status": 400, "body": '{"type": "error", "message": "bad request {query}"}'}, "sms_sender.http_error"),
        ({"status": 401, "body": f'{{"type": "error", "message": "{DIGITS} {CODE}"}}'}, "sms_sender.http_error"),
        ({"status": 500, "body": "<html>{query}</html>"}, "sms_sender.http_error"),
        ({"hang_up": True}, "sms_sender.transport_error"),
    ],
)
async def test_failed_sends_log_the_failure_but_no_secrets(logs, monkeypatch, provider, event_name):
    async with _msg91(monkeypatch, **provider) as received:
        with pytest.raises(ExternalServiceException) as excinfo:
            await _sender().send_otp_sms(phone=PHONE, code=CODE)
    assert CODE in received[0]

    (event,) = _events(logs, event_name)
    assert event["latency_ms"] >= 0 and ("status_code" in event or "error_type" in event)
    # The message is also returned to the API caller, and without the log
    # formatter nothing would redact the traceback.
    error = excinfo.value
    _assert_clean(error.message)
    _assert_clean("".join(traceback.format_exception(error)))
    assert error.__cause__ is None and error.__context__ is None
    _assert_clean(logs.getvalue())


@pytest.mark.asyncio
async def test_unreachable_provider(logs, monkeypatch):
    monkeypatch.setattr(sms_module, "_MSG91_OTP_URL", "http://127.0.0.1:9/api/v5/otp")
    with pytest.raises(ExternalServiceException) as excinfo:
        await _sender().send_otp_sms(phone=PHONE, code=CODE)
    assert excinfo.value.__context__ is None
    (event,) = _events(logs, "sms_sender.transport_error")
    assert event["error_type"] == "ConnectError"
    _assert_clean(logs.getvalue())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "event_name"),
    [
        ('{"type": "error", "message": "The provided template ID is invalid. {query}"}', "sms_sender.provider_rejected"),
        ('{"type": "error", "message": "Invalid authkey test-auth-key-123", "code": "201"}', "sms_sender.provider_rejected"),
        ('{"type": "error"}', "sms_sender.provider_rejected"),
        ('{"type": "error", "message": {"sent": "{query}"}}', "sms_sender.provider_rejected"),
        ("", "sms_sender.unexpected_response"),
        ("{}", "sms_sender.unexpected_response"),
        ("null", "sms_sender.unexpected_response"),
        ("[]", "sms_sender.unexpected_response"),
        ('"success"', "sms_sender.unexpected_response"),
        ("<html>{query}</html>", "sms_sender.unexpected_response"),
        ('{"type": "success", "request_id": "3467', "sms_sender.unexpected_response"),  # cut off
        ('{"message": "{query}"}', "sms_sender.unexpected_response"),
        ('{"request_id": "34676b6d426b303131363537"}', "sms_sender.unexpected_response"),
        ('{"type": null}', "sms_sender.unexpected_response"),
        ('{"type": true}', "sms_sender.unexpected_response"),
        ('{"type": ["success"]}', "sms_sender.unexpected_response"),
        ('{"type": {"{query}": 1}}', "sms_sender.unexpected_response"),
        ('{"type": "queued {query}"}', "sms_sender.unexpected_response"),
    ],
)
async def test_http_200_without_an_explicit_success_is_a_failure(logs, monkeypatch, body, event_name):
    async with _msg91(monkeypatch, body=body) as received:
        with pytest.raises(ExternalServiceException) as excinfo:
            await _sender().send_otp_sms(phone=PHONE, code=CODE)
    assert len(received) == 1  # not sent a second time

    (event,) = _events(logs, event_name)
    assert event["status_code"] == 200 and event["phone"] == "+91********10"
    if "template ID" in body:
        assert "template ID is invalid" in event["provider_detail"]
    assert not _events(logs, "sms_sender.accepted")
    _assert_clean(excinfo.value.message)
    _assert_clean("".join(traceback.format_exception(excinfo.value)))
    _assert_clean(logs.getvalue())


@pytest.mark.asyncio
async def test_email_code_failure_exposes_neither_code_nor_recipient(logs, monkeypatch):
    import aiosmtplib

    async def refuse(message, **kwargs):
        raise aiosmtplib.SMTPRecipientRefused(550, f"rejected: {message.get_content()}", EMAIL)

    monkeypatch.setattr("app.services.email_sender.aiosmtplib.send", refuse)
    with pytest.raises(ExternalServiceException) as excinfo:
        await EmailSender(Settings()).send_otp_email(to=EMAIL, code=CODE)
    logging.getLogger("x").error("failed", exc_info=excinfo.value)
    assert excinfo.value.__context__ is None
    for text in (excinfo.value.message, logs.getvalue()):
        assert CODE not in text and EMAIL not in text


# ---------------------------------------------------------------------------
# The whole service: every flow that sends or checks a code by SMS
# ---------------------------------------------------------------------------
@pytest.fixture
def client(logs, monkeypatch):
    sync_redis.Redis.from_url(get_settings().redis_url).flushdb()
    # Each app shutdown closes the shared client for good.
    monkeypatch.setattr(deps.sms_sender, "_http", httpx.AsyncClient(trust_env=False, timeout=5))
    with TestClient(app, raise_server_exceptions=False) as test_client:
        # Handlers added while the app started are covered too.
        install_log_privacy()
        yield test_client


@pytest.fixture
def provider(monkeypatch):
    """MSG91 in a thread of its own (the app runs on the TestClient's loop).
    `provider["status"]` and `["reject"]` decide its answer; `sent` is what
    it was asked."""
    import http.server
    import threading

    state = {"status": 200, "reject": False, "sent": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            query = self.path.split("?", 1)[1]
            state["sent"].append(dict(httpx.QueryParams(query)))
            accepted = state["status"] == 200 and not state["reject"]
            payload = json.dumps({"type": "success" if accepted else "error", "message": query}).encode()
            self.send_response(state["status"])
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(sms_module, "_MSG91_OTP_URL", f"http://127.0.0.1:{server.server_port}/api/v5/otp")
    yield state
    server.shutdown()
    server.server_close()


def _wait_for_sends(provider: dict, count: int) -> None:
    deadline = time.monotonic() + 5
    while len(provider["sent"]) < count and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)  # let the service log the answer
    assert len(provider["sent"]) == count


def _assert_nothing_leaked(text: str, provider: dict, *more: str) -> None:
    for request in provider["sent"]:
        assert request["otp"] not in re.sub(r"\d{2}:\d{2}:\d{2}[.,]\d+|\d+\.\d+", "", text)  # not a timestamp or latency
        assert request["mobile"][-10:] not in text
    for secret in more:
        assert secret not in text


def test_sign_up_and_sign_in_over_the_real_http_client(client, logs, provider, monkeypatch):
    emails = {}

    async def fake_email(self, *, to, code):
        emails[to] = code

    monkeypatch.setattr(EmailSender, "send_otp_email", fake_email)
    phone, email = f"+9197{uuid.uuid4().int % 10**8:08d}", f"privacy-{uuid.uuid4().hex[:10]}@example.com"

    started = client.post("/api/v1/auth/register/start", json={"name": "Asha", "phone": phone})
    rid = started.json()["data"]["registration_id"]
    _wait_for_sends(provider, 1)
    wrong = client.post("/api/v1/auth/register/verify-otp", json={"registration_id": rid, "channel": "phone", "code": "000000"})
    assert wrong.status_code == 401
    code = provider["sent"][0]["otp"]
    assert client.post(
        "/api/v1/auth/register/verify-otp", json={"registration_id": rid, "channel": "phone", "code": code}
    ).status_code == 200
    client.post("/api/v1/auth/register/add-identifier", json={"registration_id": rid, "email": email})
    client.post("/api/v1/auth/register/verify-otp", json={"registration_id": rid, "channel": "email", "code": emails[email]})
    assert client.post("/api/v1/auth/register/complete", json={"registration_id": rid}).status_code == 200

    assert client.post("/api/v1/auth/login/otp/request", json={"phone": phone}).status_code == 200
    _wait_for_sends(provider, 2)
    signed_in = client.post("/api/v1/auth/login/otp/verify", json={"phone": phone, "code": provider["sent"][1]["otp"]})
    assert signed_in.status_code == 200

    tokens = signed_in.json()["data"]
    assert len(_events(logs, "sms_sender.accepted")) == 2
    _assert_nothing_leaked(logs.getvalue(), provider, tokens["access_token"], tokens["refresh_token"], rid)


@pytest.mark.parametrize("status, event_name", [(400, "sms_sender.http_error"), (200, "sms_sender.provider_rejected")])
def test_a_code_that_was_not_sent_is_not_reported_as_sent(client, logs, provider, status, event_name):
    provider.update(status=status, reject=True)
    phone = f"+9197{uuid.uuid4().int % 10**8:08d}"
    response = client.post("/api/v1/auth/register/start", json={"name": "Asha", "phone": phone})

    assert response.status_code == 502
    body = response.json()
    assert body["success"] is False and body["errors"][0]["code"] == "EXTERNAL_SERVICE_ERROR"
    assert "sent" not in body["message"].lower()
    assert _events(logs, event_name) and _events(logs, "app_exception")
    _assert_nothing_leaked(response.text, provider)
    _assert_nothing_leaked(logs.getvalue(), provider)

    # Nothing arrived, so asking again works at once.
    provider.update(status=200, reject=False)
    again = client.post("/api/v1/auth/register/start", json={"name": "Asha", "phone": phone})
    assert again.status_code == 201 and len(provider["sent"]) == 2


def test_a_rejected_sign_in_code_does_not_reveal_the_account(client, logs, provider, monkeypatch):
    """Sign-in answers before MSG91 does, and the same with or without an
    account. A failed send must not become a way to tell them apart."""
    emails = {}

    async def fake_email(self, *, to, code):
        emails[to] = code

    monkeypatch.setattr(EmailSender, "send_otp_email", fake_email)
    member, stranger = (f"+9196{uuid.uuid4().int % 10**8:08d}" for _ in range(2))
    email = f"reject-{uuid.uuid4().hex[:10]}@example.com"
    rid = client.post("/api/v1/auth/register/start", json={"name": "Asha", "phone": member}).json()["data"]["registration_id"]
    for step, payload in (
        ("verify-otp", lambda: {"channel": "phone", "code": provider["sent"][0]["otp"]}),
        ("add-identifier", lambda: {"email": email}),
        ("verify-otp", lambda: {"channel": "email", "code": emails[email]}),
        ("complete", dict),
    ):
        response = client.post(f"/api/v1/auth/register/{step}", json={"registration_id": rid, **payload()})
        assert response.status_code == 200, response.text

    provider["reject"] = True
    seen = []
    for phone in (member, stranger):
        first = client.post("/api/v1/auth/login/otp/request", json={"phone": phone})
        if phone == member:
            _wait_for_sends(provider, 2)
            assert _events(logs, "sms_sender.provider_rejected") and _events(logs, "otp.delivery_failed")
        second = client.post("/api/v1/auth/login/otp/request", json={"phone": phone})
        guess = client.post("/api/v1/auth/login/otp/verify", json={"phone": phone, "code": "000000"})
        seen.append([(r.status_code, r.json()["message"], r.json()["errors"]) for r in (first, second, guess)])
    assert seen[0] == seen[1]
    assert [status for status, *_ in seen[0]] == [200, 429, 401]
    assert "was sent" not in seen[0][0][1]
    _assert_nothing_leaked(logs.getvalue(), provider)


def test_a_crash_while_storing_the_code_does_not_log_the_number(client, logs, monkeypatch):
    """redis-py quotes the failing command, which has the number in its key,
    in the exception that the crash handlers then log."""
    seen = {}

    class ReadOnly:
        def __init__(self, pipe):
            self._pipe = pipe

        async def __aenter__(self):
            await self._pipe.__aenter__()
            return self

        async def __aexit__(self, *args):
            await self._pipe.__aexit__(*args)

        def __getattr__(self, name):
            return getattr(self._pipe, name)

        async def execute(self):
            error = sync_redis.ReadOnlyError("READONLY You can't write against a read only replica.")
            command = next(args for args, _ in self._pipe.command_stack if args[0] == "HSET")
            self._pipe.annotate_exception(error, 2, command)
            seen["error"], seen["hash"] = str(error), command[command.index("hash") + 1]
            raise error

    redis_client = deps.otp_service._redis.client
    original = redis_client.pipeline
    monkeypatch.setattr(redis_client, "pipeline", lambda *a, **k: ReadOnly(original(*a, **k)))
    response = client.post("/api/v1/auth/register/start", json={"name": "Asha", "phone": PHONE})

    assert response.status_code == 500
    assert DIGITS in seen["error"]  # the library does expose it
    text = logs.getvalue()
    assert "http.request.failed" in text and "READONLY" in text
    assert DIGITS not in text and seen["hash"][:12] not in text
    if not get_settings().debug:  # DEBUG=true returns tracebacks to the caller
        assert DIGITS not in response.text
