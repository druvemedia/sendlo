"""`PushProvider` implementation for Android via FCM's HTTP v1 API — the
only production-viable Android transport (plan §8/D6b). **This is the
ONLY file in the entire codebase allowed to import or know anything
Firebase-specific** — the registry, dispatch pipeline, delivery log, and
retry logic never see an FCM type or error shape (plan §8).

Deliberately does NOT use the `firebase-admin` SDK: it's synchronous
(blocking) and would stall this service's async event loop under load.
Instead this talks to FCM v1 directly via `httpx`, obtaining OAuth2
access tokens through the service account's own JWT-bearer assertion flow
(the same "sign a JWT with a private key, trade it for a bearer token"
shape `ApnsProvider`'s auth uses, just RS256/service-account instead of
ES256/APNs-key).

`credential` shape for `Platform.ANDROID`: `{"registration_token": "<fcm
token>"}`.

Unified Notifications Phase 0: messages carry `android.priority`
(`FCM_ANDROID_PRIORITY`, default high) and `android.notification.channel_id`
(`FCM_ANDROID_CHANNEL_ID`, default `sendlo_default`; the app must create that
channel). Errors carry exception type names, never `str(exc)`.

Credential availability: per plan §17 item 5, no real Firebase project/
service account exists in this environment yet — `fcm_project_id`/
`fcm_service_account_json` are empty by default, and `send()` reports that
as a retryable "not configured" failure. Real end-to-end delivery against
FCM has never been exercised — only unit-tested against mocked HTTP
responses.
"""

import json
import time

import httpx
import jwt

from app.core.config import Settings
from app.providers.base import ProviderResult
from sendlo_shared.logging import get_logger

logger = get_logger("notification-service.fcm_android_provider")

_FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

# FCM v1 `error.status` values that are unambiguously about THIS
# registration token, not a transient server condition (plan §12) — only
# these invalidate the device token. Quota/unavailable/internal errors are
# retryable.
_PERMANENT_FCM_STATUSES = frozenset({"UNREGISTERED", "NOT_FOUND", "SENDER_ID_MISMATCH", "INVALID_ARGUMENT"})


class AndroidPushProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._cached_access_token: str | None = None
        self._cached_token_expiry: float = 0.0

    def is_configured(self) -> bool:
        """Gate 8 provider-health signal — public so a health-check route
        outside this class can call it (see `SmtpEmailProvider.is_
        configured`'s identical shape)."""
        return bool(self._settings.fcm_project_id and self._settings.fcm_service_account_json)

    def _service_account(self) -> dict:
        return json.loads(self._settings.fcm_service_account_json)

    async def _get_access_token(self) -> str:
        # 60s safety margin before expiry, same margin convention as
        # `NotificationDeliveryRepository`'s retry-backoff scheduling.
        if self._cached_access_token and time.time() < self._cached_token_expiry - 60:
            return self._cached_access_token

        account = self._service_account()
        token_uri = account.get("token_uri", _DEFAULT_TOKEN_URI)
        now = int(time.time())
        assertion = jwt.encode(
            {
                "iss": account["client_email"], "scope": _FCM_SCOPE, "aud": token_uri,
                "iat": now, "exp": now + 3600,
            },
            account["private_key"],
            algorithm="RS256",
        )
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                token_uri,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
        response.raise_for_status()
        token_data = response.json()
        self._cached_access_token = token_data["access_token"]
        self._cached_token_expiry = time.time() + token_data.get("expires_in", 3600)
        return self._cached_access_token

    async def send(self, *, credential: dict, title: str, body: str, data: dict) -> ProviderResult:
        if not self.is_configured():
            return ProviderResult(success=False, error="FCM credentials not configured", retryable=True)

        registration_token = credential.get("registration_token")
        if not registration_token:
            return ProviderResult(success=False, error="credential missing 'registration_token'", retryable=False)

        try:
            access_token = await self._get_access_token()
        except Exception as exc:  # noqa: BLE001 - bad service account / token endpoint: config, not the device
            logger.warning("fcm_android_provider.token_fetch_failed", extra={"error_type": type(exc).__name__})
            return ProviderResult(
                success=False, error=f"could not obtain FCM access token: {type(exc).__name__}", retryable=True
            )

        message = {
            "message": {
                "token": registration_token,
                "notification": {"title": title, "body": body},
                "data": {k: str(v) for k, v in data.items() if v is not None},
                "android": {
                    "priority": self._settings.fcm_android_priority,
                    "notification": {"channel_id": self._settings.fcm_android_channel_id},
                },
            }
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"https://fcm.googleapis.com/v1/projects/{self._settings.fcm_project_id}/messages:send",
                    json=message,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.HTTPError as exc:
            logger.warning("fcm_android_provider.transient_failure", extra={"error_type": type(exc).__name__})
            return ProviderResult(success=False, error=f"FCM request failed: {type(exc).__name__}", retryable=True)

        if response.status_code == 200:
            return ProviderResult(success=True, provider_message_id=response.json().get("name"))

        status = None
        try:
            status = response.json().get("error", {}).get("status")
        except ValueError:
            pass

        if status in _PERMANENT_FCM_STATUSES:
            logger.warning("fcm_android_provider.permanent_failure", extra={"status": status})
            return ProviderResult(success=False, error=status, retryable=False)
        logger.warning(
            "fcm_android_provider.transient_failure", extra={"status": status, "status_code": response.status_code}
        )
        return ProviderResult(success=False, error=status or f"HTTP {response.status_code}", retryable=True)
