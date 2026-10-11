"""gmb-service log privacy: Google resource ids (incl. Places `places/…`), API keys and paging/OAuth tokens never
reach a log line.

`configure_gmb_logging` is the shared `configure_logging` plus, for gmb processes only:

  * every root handler's formatter is wrapped so the FINAL formatted line — message, `extra` fields and
    any traceback — passes through `redact_google` before it is written;
  * `httpx` / `httpcore` are capped at WARNING (httpx logs every request URL, incl. `pageToken`, at INFO;
    httpcore traces requests at DEBUG) and `openai` at INFO (the SDK logs request/response bodies at DEBUG,
    which would include audit prompts). These caps hold even when LOG_LEVEL=DEBUG.

Nothing here touches shared-lib, so other services' logging is unchanged.
"""

from __future__ import annotations

import logging
import re

from sendlo_shared.logging import configure_logging

REDACTED = "<redacted>"

_RESOURCE_RE = re.compile(
    r"\b(accounts|locations|reviews|localPosts|media|verifications|placeActionLinks|places)/(?!<id>)[A-Za-z0-9_\-.:%]+")
# GMB-AUDIT-6.1: Google API keys (Places) wherever they appear, and the `X-Goog-Api-Key` header in any rendering.
_GOOGLE_API_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{30,}")
_API_KEY_HEADER_RE = re.compile(r"((?:\"|')?x-goog-api-key(?:\"|')?\s*[:=]\s*(?:\"|')?)[^\s\"',}]+", re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(
    r"((?:pageToken|nextPageToken|page_token|access_token|refresh_token|id_token|client_secret|code|key)=)[^&\s\"'<>\\]+")
_JSON_TOKEN_RE = re.compile(
    r"((?:\"|')(?:pageToken|nextPageToken|access_token|refresh_token|id_token|client_secret)(?:\"|')\s*:\s*(?:\"|'))"
    r"[^\"']+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/]+=*", re.IGNORECASE)

#: Loggers that may own their own handlers (uvicorn's CLI installs plain-text handlers on these with
#: propagate=False, so their lines never reach the root handler) — wrapped too, so nothing bypasses redaction.
OWN_HANDLER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

#: Third-party loggers capped for gmb processes (logger -> highest verbosity allowed).
QUIET_LOGGERS = {"httpx": logging.WARNING, "httpcore": logging.WARNING, "openai": logging.INFO}


def redact_google(text: str) -> str:
    text = _RESOURCE_RE.sub(r"\1/<id>", text)
    text = _API_KEY_HEADER_RE.sub(rf"\1{REDACTED}", text)
    text = _GOOGLE_API_KEY_RE.sub(REDACTED, text)
    text = _QUERY_TOKEN_RE.sub(rf"\1{REDACTED}", text)
    text = _JSON_TOKEN_RE.sub(rf"\1{REDACTED}", text)
    return _BEARER_RE.sub(rf"\1{REDACTED}", text)


class RedactingFormatter(logging.Formatter):
    """Delegates to the configured formatter, then redacts the finished line."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return redact_google(self.inner.format(record))


def install_log_privacy() -> None:
    for logger in (logging.getLogger(), *(logging.getLogger(n) for n in OWN_HANDLER_LOGGERS)):
        for handler in logger.handlers:
            formatter = handler.formatter or logging.Formatter()
            if not isinstance(formatter, RedactingFormatter):
                handler.setFormatter(RedactingFormatter(formatter))
    for name, level in QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)


def configure_gmb_logging(service_name: str, log_level: str = "INFO") -> None:
    configure_logging(service_name, log_level)
    install_log_privacy()
