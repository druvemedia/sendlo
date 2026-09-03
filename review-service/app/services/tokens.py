"""Opaque-token and IP-hashing helpers for the public review surface.

Never expose a database id in a customer URL, and never store a raw
customer IP.
"""

import hashlib
import secrets

# ~11 chars, URL-safe. Short enough to sit comfortably in a printed QR
# target (`sendlo.one/r/<token>`), with ~66 bits of entropy — not
# enumerable.
_PUBLIC_TOKEN_BYTES = 8
# ~43 chars. The session handle a customer's browser holds between
# `POST /session` and `POST /rating`; higher entropy since it is a bearer
# credential for that one session.
_SESSION_TOKEN_BYTES = 32


def new_public_token() -> str:
    return secrets.token_urlsafe(_PUBLIC_TOKEN_BYTES)


def new_session_token() -> str:
    return secrets.token_urlsafe(_SESSION_TOKEN_BYTES)


def hash_ip(ip: str | None, *, salt: str) -> str | None:
    """Return `sha256(f"{salt}:{ip}")` hex, or `None` if no IP was
    available. Used only for coarse abuse signals (per-campaign session
    caps in a later phase) — it is deliberately not reversible."""
    if not ip:
        return None
    return hashlib.sha256(f"{salt}:{ip}".encode()).hexdigest()
