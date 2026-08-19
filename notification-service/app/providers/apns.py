"""`PushProvider` implementation for iOS via Apple Push Notification
service — direct HTTP/2 token-based auth (plan §8), no FCM intermediary.
`credential` shape for `Platform.IOS`: `{"device_token": "<hex string>"}`.

A fresh `httpx.AsyncClient` per call, matching this codebase's established
`AuthServiceClient` convention (see that client's docstring) rather than a
held-open connection pool — simpler lifecycle, and consistent with how
every other peer-HTTP-call in this service is made.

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


class ApnsProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def is_configured(self) -> bool:
        """Gate 8 provider-health signal — public so a health-check route
        outside this class can call it (see `SmtpEmailProvider.is_
        configured`'s identical shape)."""
        s = self._settings
        return bool(s.apns_key_id and s.apns_team_id and s.apns_auth_key_content and s.apns_bundle_id)

    def _auth_token(self) -> str:
        """A fresh provider-authentication JWT per call — Apple allows
        reusing one for up to ~60 minutes, but this service has no live
        credentials to exercise that optimization against; correctness
        first, caching can be added once real traffic exists."""
        return jwt.encode(
            {"iss": self._settings.apns_team_id, "iat": int(time.time())},
            self._settings.apns_auth_key_content,
            algorithm="ES256",
            headers={"kid": self._settings.apns_key_id},
        )

    async def send(self, *, credential: dict, title: str, body: str, data: dict) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(success=False, error="APNs credentials not configured", retryable=True)

        device_token = credential.get("device_token")
        if not device_token:
            return ProviderResult(success=False, error="credential missing 'device_token'", retryable=False)

        host = "api.sandbox.push.apple.com" if self._settings.apns_use_sandbox else "api.push.apple.com"
        payload = {"aps": {"alert": {"title": title, "body": body}, "sound": "default"}}
        payload.update({k: v for k, v in data.items() if v is not None})

        try:
            async with httpx.AsyncClient(http2=True, timeout=10.0) as client:
                response = await client.post(
                    f"https://{host}/3/device/{device_token}",
                    json=payload,
                    headers={
                        "authorization": f"bearer {self._auth_token()}",
                        "apns-topic": self._settings.apns_bundle_id,
                        "apns-push-type": "alert",
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("apns_provider.transient_failure", extra={"error": str(exc)})
            return ProviderResult(success=False, error=str(exc), retryable=True)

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
        logger.warning(
            "apns_provider.transient_failure", extra={"reason": reason, "status_code": response.status_code}
        )
        return ProviderResult(success=False, error=reason or f"HTTP {response.status_code}", retryable=True)
