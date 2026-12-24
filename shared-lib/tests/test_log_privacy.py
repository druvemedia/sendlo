"""One-time codes, phone numbers, credentials and customers' messages never
reach a log line.

The HTTP tests talk to a real local server through the real `httpx` client:
the point is what the HTTP library logs by itself, which a mocked transport
would not fully show.
"""

import asyncio
import hashlib
import io
import json
import logging
import subprocess
import sys

import httpx
import pytest
import redis.exceptions
from asyncpg import exceptions as pg
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi as adapter
from sqlalchemy.exc import DBAPIError, IntegrityError, PendingRollbackError, StatementError

from sendlo_shared.account_restrictions import _DedicatedSessions
from sendlo_shared.database import Database
from sendlo_shared.logging import configure_logging
from sendlo_shared.logging.privacy import (
    REDACTED,
    RedactingFormatter,
    fingerprint_ref,
    format_exception,
    install_log_privacy,
    message_ref,
    redact,
    safe_error_text,
    scrub,
)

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


# --- Exceptions that quote customer data ---

MESSAGE = 'Order "42"\nfor (Meera), it\'s urgent'  # line breaks, quotes and brackets defeat searching the finished line
MESSAGE_PARTS = ("Order", "Meera", "urgent")
WA_ID = "447911123456"  # no "+" and not Indian: `redact` alone cannot tell it is a phone number
WAMID = "wamid.HBgMNDQ3OTExMTIzNDU2FQIAERgSM0VCMEFCQ0RFRgA="


def _postgres(cls, message, **fields):
    error = cls(message)
    error.__dict__.update(fields)
    return error


def _through_sqlalchemy(driver_error, wrapper=IntegrityError):
    """As SQLAlchemy raises it, and with the parameters shown: the worst case."""
    try:
        try:
            try:
                raise driver_error
            except Exception as exc:
                raise adapter.IntegrityError(str(exc), exc) from exc
        except Exception as exc:
            raise wrapper("INSERT INTO m VALUES ($1, $2)", (WA_ID, MESSAGE), exc) from exc
    except Exception as exc:
        return exc


def _row_error(cls=pg.CheckViolationError, **fields):
    return _postgres(
        cls,
        'new row for relation "m" violates check constraint "m_n_check"',
        detail=f"Failing row contains (4, {WA_ID}, {MESSAGE}, -1).",
        schema_name="whatsapp",
        table_name="m",
        **fields,
    )


def _duplicate_key_error():
    return _postgres(
        pg.UniqueViolationError,
        'duplicate key value violates unique constraint "uq_contact"',
        detail=f"Key (contact_wa_id, body)=({WA_ID}, {MESSAGE}) already exists.",
        schema_name="whatsapp",
        table_name="conversations",
        constraint_name="uq_contact",
    )


class _Event(BaseModel):
    text: int


def _validation_error():
    try:
        _Event.model_validate({"text": f"{MESSAGE} {WA_ID}"})
    except ValidationError as exc:
        return exc


LEAKING_ERRORS = {
    "duplicate key": (_through_sqlalchemy(_duplicate_key_error()), ("23505", "whatsapp", "conversations", "uq_contact")),
    "check constraint": (
        _through_sqlalchemy(_row_error(constraint_name="m_n_check")),
        ("23514", "CheckViolationError", "m_n_check"),
    ),
    "not null": (
        _through_sqlalchemy(_row_error(pg.NotNullViolationError, column_name="body")),
        ("23502", "column_name=body"),
    ),
    "wrong type": (
        _through_sqlalchemy(pg.DataError(f"invalid input for query argument $1: {MESSAGE!r} (an integer is required)"), DBAPIError),
        ("DBAPIError", "driver_error=DataError"),
    ),
    "invalid cast": (
        _through_sqlalchemy(
            _postgres(pg.InvalidTextRepresentationError, f'invalid input syntax for type uuid: "{MESSAGE} {WA_ID}"'), DBAPIError
        ),
        ("22P02",),
    ),
    "driver error on its own": (_duplicate_key_error(), ("UniqueViolationError", "uq_contact")),
    "refused by a column type": (
        StatementError("(builtins.LookupError)", "INSERT", (MESSAGE,), LookupError(f"{MESSAGE!r} is not among the enum values")),
        ("StatementError", "LookupError"),
    ),
    "broken transaction": (
        PendingRollbackError(
            "This Session's transaction has been rolled back due to a previous exception during flush."
            f" Original exception was: {_through_sqlalchemy(_duplicate_key_error())}"
        ),
        ("PendingRollbackError", "rolled back"),
    ),
    "invalid event": (_validation_error(), ("ValidationError", "text: int_parsing")),
    "invalid request": (
        RequestValidationError([{"type": "int_parsing", "loc": ("body", "text"), "msg": "x", "input": f"{MESSAGE} {WA_ID}"}]),
        ("RequestValidationError", "body.text: int_parsing"),
    ),
    "redis pipeline": (
        redis.exceptions.ResponseError(f"Command # 2 (SET k {MESSAGE} {WA_ID}) of pipeline caused error: READONLY You can't write"),
        ("ResponseError", "READONLY"),
    ),
}


def _assert_no_customer_data(text: str) -> None:
    for secret in (*MESSAGE_PARTS, WA_ID, "wamid."):
        assert secret not in text


@pytest.fixture(params=LEAKING_ERRORS.values(), ids=LEAKING_ERRORS.keys())
def leaking_error(request):
    return request.param


def test_the_errors_used_here_do_quote_customer_data(leaking_error):
    """Keeps the tests below honest."""
    assert any(part in str(leaking_error[0]) for part in MESSAGE_PARTS)


def test_error_text_keeps_the_facts_and_drops_the_values(leaking_error):
    error, facts = leaking_error
    text = safe_error_text(error)
    _assert_no_customer_data(text)
    for fact in facts:
        assert fact in text


@pytest.mark.parametrize("handler", ["json", "uvicorn"])
def test_logged_exceptions_hold_no_customer_data(isolated_logging, capsys, leaking_error, handler):
    error, facts = leaking_error
    stream = io.StringIO()
    if handler == "uvicorn":  # its own handler with a plain formatter
        uvicorn = logging.getLogger("uvicorn")
        uvicorn.handlers[:], uvicorn.propagate = [logging.StreamHandler(stream)], False
    configure_logging("test", "INFO", protect_credentials=True)
    logger = logging.getLogger("some.service" if handler == "json" else "uvicorn.error")

    try:
        try:
            raise error
        except Exception as exc:
            raise RuntimeError("could not store the event") from exc
    except RuntimeError:
        logger.exception("store.failed: %s", error)

    out = capsys.readouterr().out if handler == "json" else stream.getvalue()
    _assert_no_customer_data(out)
    for expected in ("store.failed", "Traceback (most recent call last)", "test_log_privacy.py", "could not store the event",
                     "direct cause of the following exception", *facts):
        assert expected in out
    if handler == "json":
        line = json.loads(out)
        assert line["service"] == "test" and "Traceback" in line["exc_info"]


def test_an_unsafe_text_cached_by_another_handler_is_not_used(isolated_logging, capsys):
    configure_logging("test", "INFO", protect_credentials=True)
    plain = io.StringIO()
    logging.getLogger().handlers.insert(0, logging.StreamHandler(plain))
    try:
        raise _duplicate_key_error()
    except Exception:
        logging.getLogger("some.service").exception("store.failed")
    assert "Meera" in plain.getvalue()  # stored in `record.exc_text` by now
    _assert_no_customer_data(capsys.readouterr().out)


def test_an_exception_logged_as_the_message_is_safe(isolated_logging, capsys):
    configure_logging("test", "INFO", protect_credentials=True)
    logging.getLogger("some.service").error(_duplicate_key_error())
    out = capsys.readouterr().out
    _assert_no_customer_data(out)
    assert "uq_contact" in json.loads(out)["message"]


def test_an_exception_object_inside_a_logged_value_is_safe(isolated_logging, capsys):
    configure_logging("test", "INFO", protect_credentials=True)
    logger, error = logging.getLogger("some.service"), _duplicate_key_error()
    logger.error("extra", extra={"error": error, "details": {"errors": [error]}})
    logger.error("mapping %(error)s", {"error": error})
    logger.error("list %s", [error])
    out = capsys.readouterr().out
    _assert_no_customer_data(out)
    lines = [json.loads(line) for line in out.splitlines()]
    assert "uq_contact" in lines[0]["error"] and "uq_contact" in lines[0]["details"]["errors"][0]
    assert all("uq_contact" in line["message"] for line in lines[1:])


def test_a_validation_error_does_not_quote_the_keys_of_the_input():
    class Limits(BaseModel, extra="forbid"):
        limits: dict[str, int] = {}

    for data in ({"limits": {f"{MESSAGE} {WA_ID}": "x"}}, {"limits": {WA_ID: "x"}}, {"Meera": 1}):
        with pytest.raises(ValidationError) as caught:
            Limits.model_validate(data)
        text = safe_error_text(caught.value)
        _assert_no_customer_data(text)
        assert "<key>: " in text


def test_a_group_and_an_implicit_chain_are_written_in_full():
    try:
        try:
            raise _duplicate_key_error()
        except Exception:
            raise ExceptionGroup("two failed", [ValueError("first"), _through_sqlalchemy(_row_error())])  # noqa: B904
    except ExceptionGroup as exc:
        text = format_exception(exc)
    _assert_no_customer_data(text)
    for expected in ("uq_contact", "During handling of the above exception", "two failed", "ValueError: first", "23514"):
        assert expected in text


def test_an_exception_that_is_its_own_cause_does_not_loop():
    first, second = ValueError("first"), ValueError("second")
    first.__cause__, second.__cause__ = second, first
    assert format_exception(first).count("ValueError") == 2


def test_an_exception_whose_text_cannot_be_read_is_still_logged():
    class Broken(Exception):
        def __str__(self):
            raise RuntimeError(MESSAGE)

    assert safe_error_text(Broken()).endswith("<unprintable>")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("limit must be positive"), "ValueError: limit must be positive"),
        (KeyError("phone_number_id"), "KeyError: 'phone_number_id'"),
        (ValueError(), "ValueError"),
        (ConnectionRefusedError(111, "Connection refused"), "ConnectionRefusedError: [Errno 111] Connection refused"),
        (redis.exceptions.ConnectionError("Error 111 connecting to redis:6379."), "Error 111 connecting to redis:6379."),
        (redis.exceptions.ResponseError("WRONGTYPE Operation against a key"), "WRONGTYPE"),
        (_postgres(pg.UndefinedTableError, 'relation "m" does not exist'), 'message=relation "m" does not exist'),
        (_through_sqlalchemy(_postgres(pg.DeadlockDetectedError, "deadlock detected"), DBAPIError), "message=deadlock detected"),
        (DBAPIError("SELECT 1", {}, ConnectionRefusedError("Connect call failed")), "Connect call failed"),
    ],
)
def test_errors_without_customer_data_keep_their_text(error, expected):
    assert expected in safe_error_text(error)


@pytest.mark.asyncio
async def test_a_crash_with_a_database_error_is_reported_without_the_row():
    code = (
        "from asyncpg.exceptions import UniqueViolationError\n"
        "from sendlo_shared.logging.privacy import install_log_privacy\n"
        "install_log_privacy()\n"
        "error = UniqueViolationError('duplicate key')\n"
        f"error.__dict__.update(detail='Key (contact_wa_id)=({WA_ID})', constraint_name='uq_contact')\n"
        "raise error\n"
    )
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "uq_contact" in output
    assert f"({WA_ID})'" not in output and "DETAIL" not in output


# --- Database engines ---


@pytest.mark.asyncio
async def test_every_engine_hides_bound_values():
    url = "postgresql+asyncpg://u:p@127.0.0.1:1/x"  # never connected to
    database = Database(url, echo=True)
    assert database.engine.sync_engine.hide_parameters is True
    await database.dispose()

    sessions = _DedicatedSessions(url)
    async with sessions.session() as session:
        assert session.bind.sync_engine.hide_parameters is True


# --- References ---


def test_a_message_reference_is_short_stable_and_survives_redaction():
    expected = "wam_" + hashlib.sha256(WAMID.encode()).hexdigest()[:16]
    assert message_ref(WAMID) == expected  # the documented form: operators compute it in SQL
    assert message_ref(None) is None and message_ref("") is None
    for number in range(20_000):
        reference = message_ref(f"wamid.{number}")
        assert redact(reference) == reference


@pytest.mark.parametrize(
    "text",
    [json.dumps({"whatsapp_message_id": WAMID}), f"message {WAMID} not found", str({"id": WAMID}), f"id={WAMID}&x=1"],
)
def test_a_whatsapp_message_id_in_any_line_becomes_the_same_reference(text):
    out = redact(text)
    assert "wamid." not in out and message_ref(WAMID) in out


def test_a_fingerprint_reference_is_the_start_of_the_stored_value():
    fingerprint = hashlib.sha256(b"payload").hexdigest()
    assert redact(json.dumps({"fingerprint": fingerprint})) == json.dumps({"fingerprint": REDACTED})
    reference = fingerprint_ref(fingerprint)
    assert redact(reference) == reference and fingerprint.startswith(reference.removeprefix("fp_"))
    for number in range(20_000):
        reference = fingerprint_ref(hashlib.sha256(str(number).encode()).hexdigest())
        assert redact(reference) == reference


@pytest.mark.parametrize("name", ["wa_id", "contact_wa_id", "display_phone_number"])
def test_whatsapp_numbers_are_removed_by_field_name(name):
    assert WA_ID not in redact(json.dumps({name: WA_ID}))
    ids = json.dumps({"phone_number_id": "106540352242922", "whatsapp_account_id": "a-1"})
    assert redact(ids) == ids


def test_scrub_removes_the_credentials_of_the_request():
    body = {"error": {"code": 190, "message": "bad token s3cr/et"}, "access_token": "other", "list": ["s3cr%2Fet", 7]}
    assert scrub(body, ("s3cr/et",)) == {
        "error": {"code": 190, "message": f"bad token {REDACTED}"},
        "access_token": REDACTED,
        "list": [REDACTED, 7],
    }
