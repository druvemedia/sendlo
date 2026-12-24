"""Keeps one-time codes, phone numbers, credentials and message texts out of
log output.

Four layers, because each covers what the others cannot:

  * HTTP client loggers are capped at WARNING, even with LOG_LEVEL=DEBUG.
    `httpx` logs every request URL at INFO. MSG91 only accepts the code and
    the number as URL parameters, and Meta's API takes the access token there.
  * Every handler's formatter is wrapped, so the finished line (message,
    `extra` fields and traceback) is redacted before it is written. That
    covers text we do not write: `httpx.HTTPStatusError` quotes the full URL.
    uvicorn's own handlers never reach the root logger and are wrapped as
    well.
  * Exceptions are written by `format_exception`, with `safe_error_text` as
    the message. Any exception can quote the value it rejects, and no pattern
    can recognise a customer's message. So the text is not searched: only
    exception classes of our own keep it. Of others the class, the stack and
    facts that hold no value remain. A text that was already put into the log
    line with `str(exc)` is replaced too.
  * An exception that ends the process is logged through those handlers.
    Python would otherwise print its traceback to stderr, past every logger.

Switched on with `configure_logging(..., protect_credentials=True)`.
"""

import copy
import errno
import hashlib
import json
import logging
import re
import sys
import traceback
from types import TracebackType
from typing import Any
from urllib.parse import quote, quote_plus

from sqlalchemy.exc import PendingRollbackError, StatementError

REDACTED = "<redacted>"

_QUIET_LOGGERS = ("httpx", "httpcore", "h2", "hpack")
_OWN_HANDLER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

_SECRET_NAMES = (
    r"otp|otp_code|mobiles?|phone|new_phone|phone_number|auth_?key|"
    r"[\w.]*(?:access|refresh|id|recovery|enrollment|exchange|verify|input|short_lived|long_lived)_token|"
    r"registration_id|[\w.]*(?:client|app)_secret|appsecret_proof|password|"
    r"(?:contact_)?wa_id|display_phone_number|(?:contact|from)_user_id|contact_username"
)
# URL parameters. `code` is also an OAuth authorization code.
_PARAM_RE = re.compile(rf"(?<![A-Za-z0-9_])((?:{_SECRET_NAMES}|code)=)[^&\s\"'<>\\]+", re.IGNORECASE)
# JSON and Python reprs, also when quoted inside another JSON string. A value
# that is already masked (`+91********10`) is kept.
_FIELD_RE = re.compile(
    rf"(\\*[\"'](?:{_SECRET_NAMES})\\*[\"']\s*:\s*\\*[\"'])[^\"'\\*]+(?=\\*[\"'])", re.IGNORECASE
)
# Only digits here: `"code": "OTP_INVALID"` is an error code worth keeping.
_CODE_FIELD_RE = re.compile(r"(\\?[\"']code\\?[\"']\s*:\s*\\?[\"'])\d{4,9}(?=\\?[\"'])")
_HEADER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/|]+=*", re.IGNORECASE)
# Other schemes ("OAuth ...") and none: as text, in a dict, or in the
# `(name, value)` pairs HTTP libraries use.
_AUTHORIZATION_RE = re.compile(
    r"(authorization(?:\\*[\"']\s*[:,]|[:=])\s*b?\\*[\"']?(?:[A-Za-z]+\s+)?)[^\s\"'\\,}<]+", re.IGNORECASE
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
# Recognisable without a name next to them: Meta user tokens (IGA..., IGQ...,
# EAA...), Meta app tokens (`app id|secret`) and values encrypted for the
# database (Fernet), which database errors quote.
_BARE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:IGA|IGQ|EAA)[A-Za-z0-9_\-]{20,}|\d{10,20}\|[A-Za-z0-9_\-]{16,}|gAAAA[A-Za-z0-9_\-]{20,}=*)"
)
# HMAC-SHA256 / SHA-256: how codes and refresh tokens are stored.
# redis-py cuts long commands short, hence the second form.
_HASH_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])|(?<=\bhash )[0-9a-f]{8,}")
# Any number in international form, and bare Indian mobile numbers. Already
# masked numbers (`+91********10`) do not match. The look-arounds keep UUIDs,
# decimals and longer ids intact.
_PHONE_RE = re.compile(
    r"(?:\+|%2B)\d{8,15}(?!\d)|(?<![\w.\-])(?:91|0)?[6-9]\d{9}(?![\w\-]|\.\d)", re.IGNORECASE
)
# A WhatsApp message id holds the customer's phone number, Base64-encoded.
_WAMID_RE = re.compile(r"wamid\.[A-Za-z0-9+/=_\-%]+")


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def message_ref(message_id: str | None) -> str | None:
    """What to log instead of a Meta message id. The same id gives the same
    reference in every service. The prefix keeps `redact` from mistaking the
    digits for a phone number."""
    return f"wam_{_short_hash(message_id)}" if message_id else None


def fingerprint_ref(fingerprint: str) -> str:
    """What to log instead of a SHA-256 fingerprint, which `redact` removes:
    its first characters, so that the stored one can be found with `LIKE`."""
    return f"fp_{fingerprint[:16]}"


def _redact_phone(match: re.Match[str]) -> str:
    # An unquoted JSON number has to stay valid JSON.
    bare_json_number = match.string[: match.start()].endswith('": ')
    return f'"{REDACTED}"' if bare_json_number else REDACTED


def redact(text: str) -> str:
    """`text` without codes, code hashes, credentials, phone numbers or
    WhatsApp message ids."""
    text = _WAMID_RE.sub(lambda match: message_ref(match.group()) or REDACTED, text)
    text = _PARAM_RE.sub(rf"\1{REDACTED}", text)
    text = _FIELD_RE.sub(rf"\1{REDACTED}", text)
    text = _CODE_FIELD_RE.sub(rf"\1{REDACTED}", text)
    text = _HEADER_RE.sub(rf"\1{REDACTED}", text)
    text = _AUTHORIZATION_RE.sub(rf"\1{REDACTED}", text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _BARE_TOKEN_RE.sub(REDACTED, text)
    text = _HASH_RE.sub(REDACTED, text)
    return _PHONE_RE.sub(_redact_phone, text)


# In Meta's answers `code` is the error code, not a credential.
_SECRET_TOKEN_FIELDS = frozenset({"access_token", "client_secret"})


# An answer may repeat only the beginning of a long text.
_QUOTED_TEXT_LENGTH = 20


def _quotes(value: str, text: str) -> bool:
    """Whether `value` repeats `text`. Whole words only: "Hi" is not in "this"."""
    text = text.strip()
    start = text[:_QUOTED_TEXT_LENGTH].strip()
    if not start:
        return False
    forms = {start, json.dumps(start)[1:-1], quote(start, safe=""), quote_plus(start)}
    if len(text) >= _QUOTED_TEXT_LENGTH:
        return any(form in value for form in forms)
    return any(re.search(rf"(?<!\w){re.escape(form)}(?!\w)", value) for form in forms)


def scrub(value: Any, secrets: tuple[str, ...], texts: tuple[str, ...] = ()) -> Any:
    """`value` (text, or parsed JSON) without the credentials a request was
    made with, and without anything else that looks like one. `texts` are the
    message texts it was made with: a string that repeats one is dropped as a
    whole."""
    if isinstance(value, dict):
        return {
            key: REDACTED if key in _SECRET_TOKEN_FIELDS and item else scrub(item, secrets, texts)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [scrub(item, secrets, texts) for item in value]
    if not isinstance(value, str):
        return value
    if any(_quotes(value, text) for text in texts):
        return REDACTED
    for secret in filter(None, secrets):
        value = value.replace(secret, REDACTED).replace(quote(secret, safe=""), REDACTED)
    return redact(value)


# --- Exceptions ---

# SQLSTATE classes whose message names objects or states, never a value:
# connection, transaction conflict, unknown table or column, resources, lock,
# shutdown. Not 22 (bad value) or 23 (constraint). The message only: DETAIL
# can quote the row whatever the class is.
_VALUE_FREE_SQLSTATE_CLASSES = ("08", "40", "42", "53", "55", "57")
_DATABASE_FIELDS = ("sqlstate", "schema_name", "table_name", "column_name", "constraint_name")
# `READONLY`, `WRONGTYPE`, ...: the first word of a Redis server's answer.
_REDIS_CODE_RE = re.compile(r"[A-Z]{3,}\b")
_MAX_FIELD_ERRORS = 20
# What a field name can look like. The rest of a validation error's location
# are keys of the input, e.g. a phone number.
_FIELD_NAME_RE = re.compile(r"[A-Za-z_\[][\w.,()\[\]\-]*")


def _type_name(exc: BaseException) -> str:
    cls = type(exc)
    return cls.__qualname__ if cls.__module__ in ("builtins", "__main__") else f"{cls.__module__}.{cls.__qualname__}"


def _from_package(exc: BaseException, *packages: str) -> bool:
    return any(cls.__module__.split(".")[0] in packages for cls in type(exc).__mro__)


def _database_error_text(exc: BaseException) -> str | None:
    """`None`: no driver error inside, e.g. the server could not be reached."""
    facts: dict[str, str] = {}
    error: BaseException | None = getattr(exc, "orig", None) if isinstance(exc, StatementError) else exc
    # SQLAlchemy's error holds its adapter's, which was raised from asyncpg's.
    for _ in range(4):
        if error is None:
            break
        if type(error).__module__.startswith("asyncpg"):
            facts["driver_error"] = type(error).__name__
            for field in _DATABASE_FIELDS:
                if value := getattr(error, field, None):
                    facts[field] = str(value)
            if facts.get("sqlstate", "").startswith(_VALUE_FREE_SQLSTATE_CLASSES) and error.args:
                facts["message"] = str(error.args[0])
            break
        error = error.__cause__
    return " ".join(f"{name}={value}" for name, value in facts.items()) or None


def _field_error_text(error: dict[str, Any]) -> str:
    parts = [
        str(part) if isinstance(part, int) or _FIELD_NAME_RE.fullmatch(str(part)) else "<key>"
        for part in error.get("loc", ())
    ]
    if parts and error.get("type") == "extra_forbidden":  # the unknown field, named by the sender
        parts[-1] = "<key>"
    return f"{'.'.join(parts)}: {error.get('type')}"


def _value_free_message(exc: BaseException) -> str | None:
    """What may be said about an error that quotes values. `None`: not one of
    those errors, so its text is all there is."""
    if isinstance(exc, StatementError):
        if facts := _database_error_text(exc):
            return facts
        # Not the driver's: a refused connection may speak for itself, but a column type quotes the value it refuses.
        if exc.orig is None:
            return ""
        return safe_error_text(exc.orig) if isinstance(exc.orig, OSError) else _type_name(exc.orig)
    if _from_package(exc, "asyncpg") or type(exc).__module__.startswith("sqlalchemy.dialects"):
        return _database_error_text(exc) or ""
    if isinstance(exc, PendingRollbackError):  # its text ends with that of the error that broke the transaction
        return str(exc).partition(" Original exception was:")[0]
    if type(exc).__name__.endswith("ValidationError") and callable(errors := getattr(exc, "errors", None)):
        found = errors()
        shown = "; ".join(map(_field_error_text, found[:_MAX_FIELD_ERRORS]))
        return f"{len(found)} validation error(s): {shown}"
    if _from_package(exc, "pydantic_core"):
        return ""
    if _from_package(exc, "redis") and type(exc).__name__ not in ("ConnectionError", "TimeoutError"):
        # "Command # 2 (HSET key value) of pipeline caused error: READONLY ..."
        code = _REDIS_CODE_RE.match(str(exc).rpartition("caused error: ")[2])
        return code.group() if code else ""
    if _is_our_own(exc):
        return None
    return _codes(exc)


# Where an exception class has to be defined for its text to be ours.
_OWN_PACKAGES = ("sendlo_shared", "app")


def _is_our_own(exc: BaseException) -> bool:
    return _from_package(exc, *_OWN_PACKAGES)


def _codes(exc: BaseException) -> str:
    """The numbers of an exception that hold no value."""
    if isinstance(exc, OSError) and isinstance(exc.errno, int):
        return f"[Errno {exc.errno}] {errno.errorcode.get(exc.errno, '')}".rstrip()
    if isinstance(exc, json.JSONDecodeError):
        return f"line {exc.lineno} column {exc.colno}"
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return f"status_code={int(status)}" if isinstance(status, int) and 100 <= status <= 599 else ""


def _exception_message(exc: BaseException) -> str:
    message = _value_free_message(exc)
    if message is not None:
        return message
    # Ours, but it may repeat the text of the exception it was raised from.
    return _without_texts(str(exc), [error for error in _related(exc) if error is not exc])


def _related(*roots: BaseException | None) -> list[BaseException]:
    """`roots` and every exception behind or, for a group, inside them."""
    found: dict[int, BaseException] = {}
    waiting = [*roots]
    while waiting:
        exc = waiting.pop()
        if exc is not None and id(exc) not in found:
            found[id(exc)] = exc
            waiting += [exc.__cause__, exc.__context__]
            if isinstance(exc, BaseExceptionGroup):
                waiting += exc.exceptions
    return list(found.values())


def _without_texts(value: str, errors: list[BaseException]) -> str:
    """`value` with `str()` and `repr()` of these errors replaced by what may
    be said about them."""
    for error in errors:
        if _is_our_own(error):
            continue
        try:
            texts = (repr(error), str(error))
        except Exception:  # noqa: BLE001 - then nobody can have logged it
            continue
        for text in filter(None, texts):
            if text == value:
                return safe_error_text(error)
            if text in value and not text.isdigit():
                safe = safe_error_text(error)
                value = re.sub(rf"(?<!\w){re.escape(text)}(?!\w)", lambda _, safe=safe: safe, value)
    return value


def safe_error_text(exc: BaseException) -> str:
    """Type and message of `exc` for a log line.

    Use it instead of `str(exc)`. What identifies the fault stays: SQLSTATE,
    table, constraint, field name, errno, HTTP status. Only an exception of our
    own classes keeps its text, redacted, so never put a customer's message
    into one. Not covered either: a single word used as a key of a validated
    dictionary. For text that is stored or published use `stored_error_text`.
    """
    try:
        message = _exception_message(exc)
    except Exception:  # noqa: BLE001 - a broken `__str__` must not break logging
        message = "<unprintable>"
    return redact(f"{_type_name(exc)}: {message}" if message else _type_name(exc))


def _origin(exc: BaseException) -> str:
    """` at file.py:12`: the innermost line of our own code in the traceback."""
    own = innermost = None
    for frame, line in traceback.walk_tb(exc.__traceback__):
        innermost = (frame.f_code.co_filename, line)
        if frame.f_globals.get("__name__", "").split(".")[0] in (*_OWN_PACKAGES, "__main__"):
            own = innermost
    if (found := own or innermost) is None:
        return ""
    return f" at {re.split(r'[\\/]', found[0])[-1]}:{found[1]}"


def _names_its_fault(exc: BaseException) -> bool:
    """A database, validation or Redis error, which says what was wrong."""
    return isinstance(exc, StatementError) or bool(_value_free_message(exc)) and not _codes(exc)


def stored_error_text(exc: BaseException) -> str:
    """What to keep of `exc` in a `last_error` column or an event: these
    outlive the logs, and users and other services read them.

    Like `safe_error_text`, but there is no traceback next to it. So a foreign
    exception is given the line of code, and one of ours leaves out its type
    name: its text is shown to users.
    """
    try:
        if _is_our_own(exc) and _value_free_message(exc) is None:
            return redact(_exception_message(exc)) or _type_name(exc)
        return safe_error_text(exc) + ("" if _names_its_fault(exc) else _origin(exc))
    except Exception:  # noqa: BLE001 - a broken `__str__` must not break error handling
        return _type_name(exc)


def format_exception(exc: BaseException) -> str:
    """Like `traceback.format_exception`, for every exception in the chain or
    group, with `safe_error_text` as the message."""
    return "".join(_format_chain(exc, set()))


def _format_chain(exc: BaseException, seen: set[int]) -> list[str]:
    chain: list[tuple[BaseException, str]] = []
    current: BaseException | None = exc
    link = ""
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append((current, link))
        if current.__cause__ is not None:
            current, link = current.__cause__, "The above exception was the direct cause of the following exception:"
        elif current.__suppress_context__:
            break
        else:
            current, link = current.__context__, "During handling of the above exception, another exception occurred:"

    lines: list[str] = []
    for position in range(len(chain) - 1, -1, -1):
        current, link = chain[position]
        if current.__traceback__ is not None:
            lines += ["Traceback (most recent call last):\n", *traceback.format_tb(current.__traceback__)]
        lines.append(f"{safe_error_text(current)}\n")
        if isinstance(current, BaseExceptionGroup):
            for number, member in enumerate(current.exceptions, start=1):
                lines += [f"---------------- {number} ----------------\n", *_format_chain(member, seen)]
        if link:
            lines.append(f"\n{link}\n\n")
    return lines


def _without_exceptions(value: Any, errors: list[BaseException], depth: int = 10) -> Any:
    """`value` with every exception in it, and every text of one of `errors`,
    replaced by the safe text: the original formatter would write `str(exc)`."""
    if isinstance(value, BaseException):
        return safe_error_text(value)
    if isinstance(value, str):
        return _without_texts(value, errors)
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        if not depth:
            return REDACTED
        if isinstance(value, dict):
            return {
                _without_exceptions(key, errors, depth - 1): _without_exceptions(item, errors, depth - 1)
                for key, item in value.items()
            }
        items = [_without_exceptions(item, errors, depth - 1) for item in value]
        return tuple(items) if isinstance(value, tuple) else items
    return value


def _same_text(error: BaseException, value: str) -> bool:
    return not _is_our_own(error) and _without_texts(value, [error]) == safe_error_text(error)


# What `logging` itself puts on a record, apart from the message and its
# arguments: never the text of an exception.
_RECORD_FIELDS = frozenset(vars(logging.makeLogRecord({}))) - {"msg", "args"}
# `store.failed`: stays searchable, even if the text of the exception is "failed".
_EVENT_NAME_RE = re.compile(r"[\w.\-]+")


class RedactingFormatter(logging.Formatter):
    """Writes exceptions safely, runs the original formatter, then redacts the
    finished line."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        # On a copy: other handlers get the same record. `exc_text` is what
        # formatters print when there is no `exc_info`; a handler before this
        # one may have left its own, unsafe text there.
        record = copy.copy(record)
        # `sys.exception()`: inside `except`, a line can hold `str(exc)` without `exc_info`.
        errors = _related(record.exc_info[1] if record.exc_info else None, sys.exception())
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = format_exception(record.exc_info[1]).rstrip("\n")
            record.exc_info = None
        if isinstance(record.msg, BaseException):
            record.msg, record.args = safe_error_text(record.msg), ()
        for name, value in record.__dict__.items():  # `args` and the fields given as `extra`
            if name == "msg" and isinstance(value, str) and _EVENT_NAME_RE.fullmatch(value):
                record.msg = next((safe_error_text(error) for error in errors if _same_text(error, value)), value)
            elif name not in _RECORD_FIELDS:
                record.__dict__[name] = _without_exceptions(value, errors)
        return redact(self.inner.format(record))


def _log_crash(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    """`sys.excepthook`: report the exception that ends the process."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
    elif logging.getLogger().handlers:
        logging.getLogger("sendlo.process").critical(
            "process.crashed", extra={"error_type": exc_type.__name__}, exc_info=(exc_type, exc, tb)
        )
    else:  # a script without logging
        sys.stderr.write(redact(format_exception(exc)))


def install_log_privacy() -> None:
    """Protect the handlers that exist now, and crash output. Safe to call
    more than once."""
    sys.excepthook = _log_crash
    for logger in (logging.getLogger(), *map(logging.getLogger, _OWN_HANDLER_LOGGERS)):
        for handler in logger.handlers:
            formatter = handler.formatter or logging.Formatter()
            if not isinstance(formatter, RedactingFormatter):
                handler.setFormatter(RedactingFormatter(formatter))
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
