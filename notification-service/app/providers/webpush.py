"""`PushProvider` implementation for Web via the Web Push protocol +
VAPID (plan §8) — no proprietary gateway. Uses `pywebpush` (mature,
upstream-maintained RFC 8291 payload encryption + VAPID JWT signing)
rather than hand-rolling ECDH/AES128GCM encryption — this is exactly the
kind of primitive this codebase avoids re-implementing itself (same
reasoning as trusting `aiosmtplib`/`aioapns`-style libraries for their own
protocols instead of raw sockets).

`pywebpush.webpush()` is a blocking call (it does its own synchronous
HTTP POST) — run via `asyncio.to_thread` so it never stalls the dispatch
worker's event loop, same non-blocking-offload shape as any other
CPU/blocking-bound step in an async pipeline.

`credential` shape for `Platform.WEB`: the browser's own Push
`subscription` object, `{"endpoint": ..., "keys": {"p256dh": ...,
"auth": ...}}` — passed straight through as `pywebpush`'s
`subscription_info`, no transformation needed.

Credential availability: per plan §17 item 5, no real VAPID keypair exists
in this environment yet — `vapid_public_key`/`vapid_private_key`/
`vapid_subject` are empty by default, and `send()` reports that as a
retryable "not configured" failure. Real end-to-end delivery against a
real browser's push service has never been exercised — only unit-tested
against a mocked `webpush()` call.
"""

import asyncio
import json

from pywebpush import WebPushException, webpush

from app.core.config import Settings
from app.providers.base import ProviderResult
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.webpush_provider")

# A push service (browser vendor's endpoint) returns 404/410 when a
# subscription no longer exists/has expired — the Web Push spec's own
# "this token is dead" signal (plan §12). Everything else (5xx, network
# errors, 429 rate limits) is retryable.
_PERMANENT_STATUS_CODES = frozenset({404, 410})


class WebPushProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def is_configured(self) -> bool:
        """Gate 8 provider-health signal — public so a health-check route
        outside this class can call it (see `SmtpEmailProvider.is_
        configured`'s identical shape)."""
        s = self._settings
        return bool(s.vapid_public_key and s.vapid_private_key and s.vapid_subject)

    async def send(self, *, credential: dict, title: str, body: str, data: dict) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(success=False, error="Web Push VAPID credentials not configured", retryable=True)

        if not credential.get("endpoint") or not credential.get("keys"):
            return ProviderResult(success=False, error="credential missing 'endpoint'/'keys'", retryable=False)

        payload = json.dumps({"title": title, "body": body, **{k: v for k, v in data.items() if v is not None}})

        try:
            await asyncio.to_thread(
                webpush,
                subscription_info=credential,
                data=payload,
                vapid_private_key=self._settings.vapid_private_key,
                vapid_claims={"sub": self._settings.vapid_subject},
            )
        except WebPushException as exc:
            # Unified Notifications Phase 0: never `str(exc)` — it embeds the subscription endpoint URL.
            status_code = exc.response.status_code if exc.response is not None else None
            error = f"Web Push rejected: HTTP {status_code}" if status_code else "Web Push request failed"
            if status_code in _PERMANENT_STATUS_CODES:
                logger.warning("webpush_provider.permanent_failure", extra={"status_code": status_code})
                return ProviderResult(success=False, error=error, retryable=False)
            logger.warning("webpush_provider.transient_failure", extra={"status_code": status_code})
            return ProviderResult(success=False, error=error, retryable=True)
        except Exception as exc:  # noqa: BLE001 - bad VAPID key / malformed subscription keys: never crash dispatch
            logger.warning("webpush_provider.unexpected_failure", extra={"error_type": type(exc).__name__})
            return ProviderResult(success=False, error=f"Web Push failed: {type(exc).__name__}", retryable=True)

        return ProviderResult(success=True)
