"""Keeps one-time codes, phone numbers and credentials out of log output.

Three layers, because each covers what the others cannot:

  * HTTP client loggers are capped at WARNING, even with LOG_LEVEL=DEBUG.
    `httpx` logs every request URL at INFO. MSG91 only accepts the code and
    the number as URL parameters, and Meta's API takes the access token there.
  * Every handler's formatter is wrapped, so the finished line (message,
    `extra` fields and traceback) is redacted before it is written. That
    covers text we do not write: `httpx.HTTPStatusError` quotes the full URL,
    redis-py quotes the failing pipeline command, database errors quote the
    row. uvicorn's own handlers never reach the root logger and are wrapped
    as well.
  * An exception that ends the process is logged through those handlers.
    Python would otherwise print its traceback to stderr, past every logger.

Switched on with `configure_logging(..., protect_credentials=True)`.
"""

import logging
import re
import sys
import traceback
from types import TracebackType

REDACTED = "<redacted>"

_QUIET_LOGGERS = ("httpx", "httpcore", "h2", "hpack")
_OWN_HANDLER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

_SECRET_NAMES = (
    r"otp|otp_code|mobiles?|phone|new_phone|phone_number|auth_?key|"
    r"[\w.]*(?:access|refresh|id|recovery|enrollment|exchange|verify|input|short_lived|long_lived)_token|"
    r"registration_id|[\w.]*(?:client|app)_secret|appsecret_proof|password"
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


def _redact_phone(match: re.Match[str]) -> str:
    # An unquoted JSON number has to stay valid JSON.
    bare_json_number = match.string[: match.start()].endswith('": ')
    return f'"{REDACTED}"' if bare_json_number else REDACTED


def redact(text: str) -> str:
    """`text` without codes, code hashes, credentials or phone numbers."""
    text = _PARAM_RE.sub(rf"\1{REDACTED}", text)
    text = _FIELD_RE.sub(rf"\1{REDACTED}", text)
    text = _CODE_FIELD_RE.sub(rf"\1{REDACTED}", text)
    text = _HEADER_RE.sub(rf"\1{REDACTED}", text)
    text = _AUTHORIZATION_RE.sub(rf"\1{REDACTED}", text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _BARE_TOKEN_RE.sub(REDACTED, text)
    text = _HASH_RE.sub(REDACTED, text)
    return _PHONE_RE.sub(_redact_phone, text)


class RedactingFormatter(logging.Formatter):
    """Runs the original formatter, then redacts the finished line."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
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
        sys.stderr.write(redact("".join(traceback.format_exception(exc_type, exc, tb))))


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
