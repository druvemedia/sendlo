"""`PushProvider` implementation for iOS via Apple Push Notification
service — direct HTTP/2 token-based auth (plan §8), no FCM intermediary.
`credential` shape for `Platform.IOS`: `{"device_token": "<hex string>"}`.

A fresh `httpx.AsyncClient` per call, matching this codebase's established
`AuthServiceClient` convention (see that client's docstring) rather than a
held-open connection pool — simpler lifecycle, and consistent with how
every other peer-HTTP-call in this service is made.

Unified Notifications Phase 0:
- The provider JWT is cached and reused for `APNS_PROVIDER_TOKEN_TTL_SECONDS` (default 50 min).
  Apple rejects refreshing it more than about every 20 minutes (`TooManyProviderTokenUpdates`),
  so signing one per request would fail under any real volume. `ExpiredProviderToken` /
  `InvalidProviderToken` drop the cache so the next attempt signs a fresh one.
- The APNs host is chosen per device from the `apns_environment` that device registered
  (`credential["environment"]` here): `"production"` → api.push.apple.com, `"sandbox"` →
  api.sandbox.push.apple.com. The app reads it from the provisioning profile it was signed with:
  EAS internal builds (development client and preview, signed ad hoc), TestFlight and App Store
  builds are `"production"`; only a local Xcode debug build signed with a development profile is
  `"sandbox"`. `APNS_USE_SANDBOX` is only the fallback for a device registered without one.
- Errors carry an exception type or Apple's `reason`, never `str(exc)`: an httpx error can embed
  the request URL, which contains the device token.

Credential availability: per plan §17 item 5, no real Apple Developer
account/push certificate exists in this environment yet — `apns_key_id`/
`apns_team_id`/`apns_auth_key_content`/`apns_bundle_id` are empty by
default, and `send()` reports that as a retryable "not configured" failure
rather than attempting a doomed network call or crashing at import/
construction time. Real end-to-end delivery against Apple's servers has
never been exercised — only unit-tested against mocked HTTP responses.
"""

import time

import httpx
import jwt

from app.core.config import Settings
from app.providers.base import ProviderResult
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.apns_provider")

# APNs `reason` values that are unambiguously about THIS device token, not
# a transient server condition or a misconfigured request — these are the
# only ones the dispatch layer should treat as "invalidate the token,
# don't retry" (plan §12). Everything else (bad credentials, rate limits,
# 5xx, network errors) is retryable — a config/ops problem, not proof the
# token itself is dead.
_PERMANENT_REASONS = frozenset({"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"})
# The provider JWT itself was refused: sign a new one next time (still retryable).
_PROVIDER_TOKEN_REASONS = frozenset({"ExpiredProviderToken", "InvalidProviderToken"})

_PRODUCTION_HOST = "api.push.apple.com"
_SANDBOX_HOST = "api.sandbox.push.apple.com"


class ApnsProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._cached_token: str | None = None
        self._cached_token_issued_at: float = 0.0

    def is_configured(self) -> bool:
        """Gate 8 provider-health signal — public so a health-check route
        outside this class can call it (see `SmtpEmailProvider.is_
        configured`'s identical shape)."""
        s = self._settings
        return bool(s.apns_key_id and s.apns_team_id and s.apns_auth_key_content and s.apns_bundle_id)

    def _auth_token(self) -> str:
        """The provider-authentication JWT, reused until it is
        `apns_provider_token_ttl_seconds` old. Raises if the key cannot sign
        (a configuration problem, handled by `send`)."""
        now = time.time()
        if self._cached_token is not None and now - self._cached_token_issued_at < self._settings.apns_provider_token_ttl_seconds:
            return self._cached_token
        token = jwt.encode(
            {"iss": self._settings.apns_team_id, "iat": int(now)},
            self._settings.apns_auth_key_content,
            algorithm="ES256",
            headers={"kid": self._settings.apns_key_id},
        )
        self._cached_token, self._cached_token_issued_at = token, now
        return token

    def _invalidate_auth_token(self) -> None:
        self._cached_token, self._cached_token_issued_at = None, 0.0

    def _host(self, credential: dict) -> str:
        environment = credential.get("environment")
        if environment == "production":
            return _PRODUCTION_HOST
        if environment == "sandbox":
            return _SANDBOX_HOST
        return _SANDBOX_HOST if self._settings.apns_use_sandbox else _PRODUCTION_HOST

    async def send(self, *, credential: dict, title: str, body: str, data: dict) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(success=False, error="APNs credentials not configured", retryable=True)

        device_token = credential.get("device_token")
        if not device_token:
            return ProviderResult(success=False, error="credential missing 'device_token'", retryable=False)

        try:
            auth_token = self._auth_token()
        except Exception as exc:  # noqa: BLE001 - a bad key is a config problem, never a dead device token
            logger.error("apns_provider.auth_token_failed", extra={"error_type": type(exc).__name__})
            return ProviderResult(success=False, error="APNs provider token could not be signed", retryable=True)

        payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}}
        payload.update({k: v for k, v in data.items() if v is not None})

        try:
            async with httpx.AsyncClient(http2=True, timeout=10.0) as client:
                response = await client.post(
                    f"https://{self._host(credential)}/3/device/{device_token}",
                    json=payload,
                    headers={
                        "authorization": f"bearer {auth_token}",
                        "apns-topic": self._settings.apns_bundle_id,
                        "apns-push-type": "alert",
                        "apns-priority": "10",
                    },
                )
        except httpx.HTTPError as exc:
            error = f"APNs request failed: {type(exc).__name__}"
            logger.warning("apns_provider.transient_failure", extra={"error_type": type(exc).__name__})
            return ProviderResult(success=False, error=error, retryable=True)

        if response.status_code == 200:
            return ProviderResult(success=True, provider_message_id=response.headers.get("apns-id"))

        reason = None
        try:
            reason = response.json().get("reason")
        except ValueError:
            pass

        if reason in _PERMANENT_REASONS:
            logger.warning("apns_provider.permanent_failure", extra={"reason": reason})
            return ProviderResult(success=False, error=reason, retryable=False)
        if reason in _PROVIDER_TOKEN_REASONS:
            self._invalidate_auth_token()
        logger.warning(
            "apns_provider.transient_failure", extra={"reason": reason, "status_code": response.status_code}
        )
        return ProviderResult(success=False, error=reason or f"HTTP {response.status_code}", retryable=True)
