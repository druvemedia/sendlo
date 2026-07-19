"""ID generation helpers shared across services."""

import uuid


def new_uuid() -> uuid.UUID:
    """Generate a new random UUID4, used for primary keys and idempotency keys."""
    return uuid.uuid4()
