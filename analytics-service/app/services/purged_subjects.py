"""Late-event guard primitives shared by the purge step and every
`raw_events` write path (see `app/models/purged_subject.py`).

Race-free by construction, with a per-subject Postgres advisory lock:
- the purge takes the subject's lock EXCLUSIVELY, inserts the tombstone and
  deletes the subject's rows in one transaction;
- every ingest takes the lock SHARED for each subject it names, then checks
  the tombstone, then inserts, in one transaction.

So an ingest either commits entirely before the purge takes the lock (and
its row is then deleted by the purge), or waits for the purge to commit and
then sees the tombstone (READ COMMITTED: each statement sees rows committed
before it started). Ingests never block each other (shared locks). The lock
key is derived from the subject hash; a 64-bit collision could only make an
unrelated ingest wait briefly, never let an event through.
"""

import hashlib
import uuid
from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.purged_subject import PurgedSubject

_PREFIX = "sendlo-purged-subject:v1:"


def _normalise(subject: str) -> str | None:
    try:
        return str(uuid.UUID(str(subject).strip()))
    except (ValueError, AttributeError, TypeError):
        return None  # not a user id: never a purge subject


def subject_hash(subject: str) -> str | None:
    canonical = _normalise(subject)
    if canonical is None:
        return None
    return hashlib.sha256(f"{_PREFIX}{canonical}".encode()).hexdigest()


def _lock_key(digest: str) -> int:
    return int.from_bytes(bytes.fromhex(digest[:16]), "big", signed=True)


async def lock_and_tombstone(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Purge side: exclusive lock, then the tombstone. Returns whether the
    tombstone is new."""
    digest = subject_hash(str(user_id))
    await session.execute(select(func.pg_advisory_xact_lock(_lock_key(digest))))
    result = await session.execute(
        pg_insert(PurgedSubject).values(subject_hash=digest).on_conflict_do_nothing().returning(PurgedSubject.subject_hash)
    )
    return result.first() is not None


async def names_a_purged_subject(session: AsyncSession, subjects: Iterable[str | None]) -> bool:
    """Ingest side: shared locks, then the tombstone check."""
    digests = sorted({d for d in (subject_hash(s) for s in subjects if s) if d})
    if not digests:
        return False
    for digest in digests:
        await session.execute(select(func.pg_advisory_xact_lock_shared(_lock_key(digest))))
    found = await session.scalar(select(PurgedSubject.subject_hash).where(PurgedSubject.subject_hash.in_(digests)).limit(1))
    return found is not None
