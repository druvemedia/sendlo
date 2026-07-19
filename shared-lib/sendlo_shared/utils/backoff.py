"""Capped exponential backoff, shared so every retry-on-failure worker
(webhook-service's outbox worker, instagram-service's DM delivery worker)
computes delays the same way instead of each re-deriving the formula.
"""


def capped_exponential_backoff_seconds(
    attempt_number: int, *, base_seconds: int = 60, max_seconds: int = 60 * 60
) -> int:
    """Delay before retry `attempt_number` (1-indexed): base, 2x, 4x, ... capped at `max_seconds`."""
    return min(base_seconds * (2 ** (attempt_number - 1)), max_seconds)
