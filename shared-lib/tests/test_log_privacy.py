"""One-time codes, phone numbers and credentials never reach a log line.

The HTTP tests talk to a real local server through the real `httpx` client:
the point is what the HTTP library logs by itself, which a mocked transport
would not fully show.
"""

import asyncio
import io
import json
import logging
import subprocess
import sys

import httpx
import pytest

from sendlo_shared.logging import configure_logging
from sendlo_shared.logging.privacy import REDACTED, RedactingFormatter, install_log_privacy, redact

PHONE = "+919876543210"
DIGITS = "9876543210"
CODE = "482913"
HASH = "0123456789abcdef" * 4
TOUCHED = ("", "httpx", "httpcore", "h2", "hpack", "uvicorn", "uvicorn.error", "uvicorn.access", "aio_pika", "aiormq")


@pytest.fixture
def isolated_logging():
    loggers = [logging.getLogger(name) for name in TOUCHED]
    saved = [(list(log.handlers), log.level, log.propagate) for log in loggers]
    excepthook = sys.excepthook
    yield
    sys.excepthook = excepthook
    for log, (handlers, level, propagate) in zip(loggers, saved):
        log.handlers[:], log.propagate = handlers, propagate
        log.setLevel(level)


async def _request_with_secrets_in_the_url() -> None:
    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 400 Bad Request\r\ncontent-length: 2\r\nconnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/otp"
    async with server, httpx.AsyncClient(trust_env=False) as client:
        response = await client.post(url, params={"otp": CODE, "mobile": PHONE.lstrip("+")})
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            logging.getLogger("some.service").exception("request.failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_http_client_logging_and_tracebacks_do_not_expose_the_url(isolated_logging, capsys, level):
    configure_logging("test", level, protect_credentials=True)
    await _request_with_secrets_in_the_url()

    out = capsys.readouterr().out
    assert "request.failed" in out and "HTTPStatusError" in out  # still useful
    assert "HTTP Request" not in out and "send_request_headers" not in out
    assert CODE not in out and DIGITS not in out
    for line in out.splitlines():
        json.loads(line)


@pytest.mark.asyncio
async def test_the_same_request_does_leak_without_protection(isolated_logging, capsys):
    """Keeps the test above honest: httpx really logs the URL by itself."""
    configure_logging("test", "INFO")
    await _request_with_secrets_in_the_url()

    out = capsys.readouterr().out
    assert "HTTP Request" in out and CODE in out and DIGITS in out


def test_uvicorn_handlers_are_covered_although_they_bypass_the_root_logger(isolated_logging):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    uvicorn = logging.getLogger("uvicorn")
    uvicorn.handlers[:], uvicorn.propagate = [handler], False
    configure_logging("test", "INFO", protect_credentials=True)

    try:
        raise RuntimeError(f"https://sms.example/otp?otp={CODE}&mobile={DIGITS}")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")

    assert "Exception in ASGI application" in stream.getvalue()
    assert CODE not in stream.getvalue() and DIGITS not in stream.getvalue()


@pytest.mark.parametrize("logging_setup", ["configure_logging('test', protect_credentials=True)", "install_log_privacy()"])
def test_a_crash_is_reported_without_the_secret(logging_setup):
    code = (
        "from sendlo_shared.logging import configure_logging\n"
        "from sendlo_shared.logging.privacy import install_log_privacy\n"
        f"{logging_setup}\n"
        f"raise RuntimeError('https://graph.example/me?access_token=opaque-value&mobile={DIGITS}')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "RuntimeError" in output and REDACTED in output
    assert "opaque-value" not in output and DIGITS not in output


def test_installing_twice_wraps_once(isolated_logging):
    configure_logging("test", "INFO", protect_credentials=True)
    install_log_privacy()
    formatter = logging.getLogger().handlers[0].formatter
    assert isinstance(formatter, RedactingFormatter) and not isinstance(formatter.inner, RedactingFormatter)


@pytest.mark.parametrize(
    "text",
    [
        f"POST https://control.msg91.com/api/v5/otp?otp={CODE}&mobile=91{DIGITS}&sender=SENDLO",
        f"GET /api/v1/internal/users?page=1&search=%2B91{DIGITS}",
        f"GET /api/v1/internal/users?search={DIGITS}&page=1",
        # redis-py quoting a failing command, whole and cut short
        f"Command # 2 (HSET otp:v2:login_phone:{PHONE} hash {HASH} attempts 0) of pipeline caused error: READONLY",
        f"Command # 2 (HSET otp:v2:login_phone:{PHONE} hash {HASH[:30]}...) of pipeline caused error: READONLY",
        # database errors
        f"DETAIL:  Key (phone)=({PHONE}) already exists.",
        f"[parameters: ('Ada', '{PHONE}', None)]",
        # JSON, JSON inside JSON, and reprs
        json.dumps({"phone": PHONE, "code": CODE, "otp_code": CODE, "hash": HASH}),
        json.dumps({"detail": json.dumps({"code": CODE, "new_phone": PHONE, "hash": HASH})}),
        str({"otp": CODE, "mobile": DIGITS}),
        "unexpected number 0" + DIGITS,
    ],
)
def test_redact_removes_codes_hashes_and_numbers(text):
    out = redact(text)
    assert REDACTED in out
    for secret in (CODE, DIGITS, HASH[:12]):
        assert secret not in out


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer abc.DEF-123",
        "eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl",
        '{"refresh_token": "opaque-value"}',
        "https://graph.example/me?access_token=opaque-value",
        "https://graph.example/x?fb_exchange_token=opaque-value&hub.verify_token=opaque-value&client_secret=opaque-value",
        str({"page_access_token": "opaque-value", "meta_app_secret": "opaque-value"}),
        json.dumps({"a": json.dumps({"b": json.dumps({"access_token": "opaque-value"})})}),
        "Authorization: OAuth opaque-value",
        "authorization=opaque-value",
        str({"Authorization": "OAuth opaque-value"}),
        str([(b"host", b"x"), (b"Authorization", b"Bearer opaque|value"), (b"authorization", b"OAuth opaque-value")]),
        # tokens with nothing next to them that says so
        "Malformed access token IGAAFakeTokenForTests0123456789",
        "Malformed access token EAAFakeTokenForTests0123456789.",
        "app token 1234567890123456|FakeTokenForTests01234",
        "[parameters: ('gAAAAABFakeTokenForTests0123456789==', 1)]",
    ],
)
def test_redact_removes_tokens(text):
    out = redact(text)
    assert REDACTED in out
    assert not any(s in out for s in ("DEF-123", "c2lnbmF0dXJl", "opaque", "FakeTokenForTests"))


@pytest.mark.parametrize(
    "text",
    [
        '{"phone": "+91********10", "status_code": 200, "latency_ms": 153.27}',
        '{"code": "OTP_INVALID", "error_code": "RATE_LIMITED"}',
        '{"request_id": "0f8fad5b-d9cb-469f-a165-919876543210", "timestamp": "2026-12-15T10:00:00.123456+00:00"}',
        '{"provider_request_id": "34676b6d426b303131363537"}',
        "took 9876543210.55 units",
        '{"path": "/17841443305397382/messages", "error_code": 190, "fbtrace_id": "AbCdEfGhIjK"}',
        "Authorization header missing",
        '{"message": "token_refresh.succeeded", "expires_in": 5184000}',
    ],
)
def test_redact_keeps_operational_details(text):
    assert redact(text) == text


def test_a_number_logged_as_a_json_integer_leaves_valid_json():
    assert json.loads(redact(json.dumps({"value": int(DIGITS)}))) == {"value": REDACTED}
