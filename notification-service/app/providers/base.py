"""Provider abstraction (plan §8/D6b) — one `Protocol` per channel, zero
provider-specific types anywhere outside that channel's one concrete
implementation file. `EmailProvider`/`SmtpEmailProvider` are the only
concrete implementation in Gate 2; `PushProvider` (APNs/FCM/WebPush) is
Gate 5.
"""

from typing import Protocol

from pydantic import BaseModel


class ProviderResult(BaseModel):
    success: bool
    provider_message_id: str | None = None
    error: str | None = None
    # Distinguishes "bad recipient/credentials, don't retry" from
    # "transient network/server error, retry" — the dispatch worker's
    # backoff loop only re-attempts when this is True (plan §13).
    retryable: bool = True


class EmailProvider(Protocol):
    async def send(self, *, to: str, subject: str, html_body: str, text_body: str) -> ProviderResult: ...


class PushProvider(Protocol):
    """One instance per `Platform` (IOS/ANDROID/WEB) — the dispatch service
    picks the right one off `device_token.platform`, never branches on
    platform itself (plan §8). `credential` is the device's own
    `DeviceToken.credential` JSONB blob, shape depends on platform (a bare
    token for iOS/Android, a Web Push subscription object for Web) — each
    concrete implementation knows its own shape, this Protocol doesn't."""

    async def send(self, *, credential: dict, title: str, body: str, data: dict) -> ProviderResult: ...
