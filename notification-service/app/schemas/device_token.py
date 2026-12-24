"""Request/response shapes for `/notifications/device-tokens` (plan §6b,
Gate 5). `credential` is intentionally never echoed back in the response —
there is no legitimate reason for the client to re-read the exact token
it just submitted, and it matches plan §14's "never surface a raw push
credential in an API response" principle already applied to the admin
support view.

Unified Notifications Phase 0: the request is validated strictly per
platform (lengths, character sets, exact credential keys), so a wrong token
type or an oversized value is a 422 at registration instead of a 500 or a
silent failure at send time. The Web Push endpoint must be HTTPS on a known
browser push service: the dispatch worker POSTs to it, so an arbitrary URL
would let a user make the server call any host.
"""

import re
import uuid
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.models.enums import Platform

_DEVICE_ID = re.compile(r"^[A-Za-z0-9._:\-]{1,255}$")
_APNS_TOKEN = re.compile(r"^(?:[0-9a-fA-F]{2}){32,100}$")
_FCM_TOKEN = re.compile(r"^[A-Za-z0-9_:\-.]{20,4096}$")
_BASE64URL = re.compile(r"^[A-Za-z0-9_\-]+={0,2}$")
_APP_VERSION = re.compile(r"^[A-Za-z0-9._+\-]{1,32}$")

# Hosts of the browser push services (Chrome/Edge via FCM, Firefox, Windows, Safari).
WEB_PUSH_HOST_SUFFIXES = (
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "notify.windows.com",
    "push.apple.com",
)


class _IosCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_token: str = Field(min_length=64, max_length=200)

    @field_validator("device_token")
    @classmethod
    def _hex(cls, value: str) -> str:
        if not _APNS_TOKEN.match(value):
            raise ValueError("device_token must be the APNs device token as hex")
        return value.lower()


class _AndroidCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration_token: str = Field(min_length=20, max_length=4096)

    @field_validator("registration_token")
    @classmethod
    def _fcm(cls, value: str) -> str:
        if not _FCM_TOKEN.match(value):
            raise ValueError("registration_token is not an FCM registration token")
        return value


class _WebPushKeys(BaseModel):
    model_config = ConfigDict(extra="forbid")
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=64)

    @field_validator("p256dh", "auth")
    @classmethod
    def _b64(cls, value: str) -> str:
        if not _BASE64URL.match(value):
            raise ValueError("must be base64url")
        return value


class _WebCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = Field(min_length=1, max_length=2048)
    keys: _WebPushKeys
    expirationTime: int | None = None  # noqa: N815 - the PushSubscription JSON field name

    @field_validator("endpoint")
    @classmethod
    def _push_service(cls, value: str) -> str:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        if (
            parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443)
            or not any(host == s or host.endswith("." + s) for s in WEB_PUSH_HOST_SUFFIXES)
        ):
            raise ValueError("endpoint must be an https URL of a known browser push service")
        return value


_CREDENTIAL_MODELS: dict[Platform, type[BaseModel]] = {
    Platform.IOS: _IosCredential,
    Platform.ANDROID: _AndroidCredential,
    Platform.WEB: _WebCredential,
}


class RegisterDeviceTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: Platform
    device_id: str = Field(min_length=1, max_length=255)
    credential: dict
    # IOS only: which APNs environment issued the token, from the aps-environment of the profile the
    # app was signed with. "production" for EAS internal builds (development client and preview, ad
    # hoc), TestFlight and App Store; "sandbox" only for a local debug build signed with a development
    # profile. Omitted → server default (APNS_USE_SANDBOX).
    apns_environment: Literal["sandbox", "production"] | None = None
    app_version: str | None = Field(default=None, max_length=32)

    @field_validator("device_id")
    @classmethod
    def _device_id(cls, value: str) -> str:
        if not _DEVICE_ID.match(value):
            raise ValueError("device_id may contain only letters, digits and . _ : -")
        return value

    @field_validator("app_version")
    @classmethod
    def _app_version(cls, value: str | None) -> str | None:
        if value is not None and not _APP_VERSION.match(value):
            raise ValueError("app_version may contain only letters, digits and . _ + -")
        return value

    @model_validator(mode="after")
    def _credential_matches_platform(self) -> "RegisterDeviceTokenRequest":
        model = _CREDENTIAL_MODELS[self.platform]
        try:
            self.credential = model.model_validate(self.credential).model_dump(exclude_none=True)
        except ValidationError as exc:
            # Field paths and messages only: never echo the submitted token back.
            problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
            raise ValueError(f"credential is not valid for {self.platform.value}: {problems}") from None
        if self.apns_environment is not None and self.platform != Platform.IOS:
            raise ValueError("apns_environment applies to IOS only")
        return self


class DeviceTokenResponse(BaseModel):
    id: uuid.UUID
    platform: str
    device_id: str
    is_valid: bool
    apns_environment: str | None = None
    app_version: str | None = None
    last_used_at: datetime | None
    last_seen_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}
