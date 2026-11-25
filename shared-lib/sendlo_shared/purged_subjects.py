"""Late-event guard primitives for account deletion (H1, 2026-11-25).

When a deletion step purges a user from a service that also WRITES rows from
asynchronous events, events that arrive after the purge — still queued in
RabbitMQ, published by work that was already in flight, or replayed from a
dead-letter queue at any time — must not silently recreate rows for the
deleted user. The purge therefore records a one-way hash of the user id in the
service's own `purged_subjects` table, and every event write path refuses an
event naming a purged subject.

Same design and the same hash format as analytics-service's own copy
(`analytics-service/app/services/purged_subjects.py`, Sendlo V1.1), here
parametrised by the service's model so other services don't grow a third copy:

- `subject_hash` = `sha256("sendlo-purged-subject:v1:" + <user uuid>)` (hex):
  pseudonymous, not anonymous (anyone holding the UUID can recompute it); no
  email, phone, name or IP.
- Race-free with a per-subject Postgres advisory lock: the purge takes it
  EXCLUSIVELY, inserts the tombstone and deletes the rows in one transaction;
  every write takes it SHARED, checks the tombstone, then inserts, in one
  transaction. A write either commits entirely before the purge (and its rows
  are then deleted by the purge) or waits and then sees the tombstone.
- Retention: no expiry. How long a tombstone may be kept is legal decision D1
  (open), as for analytics; removing a row re-opens the late-event gap.
- A re-registered person gets a new user id, so a new hash: nothing legitimate
  is dropped.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

_PREFIX = "sendlo-purged-subject:v1:"


def _normalise(subject) -> str | None:
    try:
        return str(uuid.UUID(str(subject).strip()))
    except (ValueError, AttributeError, TypeError):
        return None  # not a user id: never a purge subject


def subject_hash(subject) -> str | None:
    canonical = _normalise(subject)
    if canonical is None:
        return None
    return hashlib.sha256(f"{_PREFIX}{canonical}".encode()).hexdigest()


def _lock_key(digest: str) -> int:
    return int.from_bytes(bytes.fromhex(digest[:16]), "big", signed=True)


async def lock_and_tombstone(session: AsyncSession, model, user_id: uuid.UUID) -> bool:
    """Purge side: the subject's exclusive lock, then the tombstone (`model` has `subject_hash` as its primary key).
    Returns whether the tombstone is new. Call first, in the same transaction as the purge's deletes."""
    digest = subject_hash(user_id)
    await session.execute(select(func.pg_advisory_xact_lock(_lock_key(digest))))
    result = await session.execute(
        pg_insert(model).values(subject_hash=digest).on_conflict_do_nothing().returning(model.subject_hash)
    )
    return result.first() is not None


async def names_a_purged_subject(session: AsyncSession, model, subjects: Iterable) -> bool:
    """Write side: shared locks for every subject named, then the tombstone check. Call before writing, in the same
    transaction as the write."""
    digests = sorted({d for d in (subject_hash(s) for s in subjects if s) if d})
    if not digests:
        return False
    for digest in digests:
        await session.execute(select(func.pg_advisory_xact_lock_shared(_lock_key(digest))))
    found = await session.scalar(select(model.subject_hash).where(model.subject_hash.in_(digests)).limit(1))
    return found is not None
