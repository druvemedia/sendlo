"""Unified Notifications Phase 0: the identity of a physical push token.

`device_tokens.token_hash` = sha256 (hex) of the provider token: the APNs
device token lower-cased (IOS), the FCM registration token (ANDROID) or the
Web Push endpoint (WEB). Only the hash is compared or logged, never the token.
Alembic revision b5e2c8f1a9d3 backfills existing rows with the same rule in SQL.
"""

import hashlib

from app.models.enums import Platform


def provider_token(platform: Platform, credential: dict) -> str | None:
    if platform == Platform.IOS:
        value = credential.get("device_token")
        return value.lower() if isinstance(value, str) and value else None
    key = "registration_token" if platform == Platform.ANDROID else "endpoint"
    value = credential.get(key)
    return value if isinstance(value, str) and value else None


def token_hash(platform: Platform, credential: dict) -> str | None:
    token = provider_token(platform, credential)
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None
