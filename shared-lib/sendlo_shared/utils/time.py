"""Time helpers shared across services. Always use timezone-aware UTC datetimes."""

from datetime import datetime, timezone


def utcnow() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)
