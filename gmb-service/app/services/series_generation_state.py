"""GMB-C2-1: the authoritative generation state of ONE series occurrence, for clients.

Derived only from persisted columns (`status`, `generation_claimed_at`,
`next_generation_at`) and the deployment's real claim TTL
(`GMB_POST_SERIES_CLAIM_TTL_SECONDS`, passed in by the caller — never a constant
here). Pure and stdlib-only so it is tested without a database.

Values (only for the two pre-draft statuses; ``None`` for every other status):

  ``queued``           PENDING_GENERATION, no retry pending: waiting for the worker
                       to claim it (bounded per-location concurrency, back-pressure
                       while the owner has drafts awaiting approval, or a worker
                       that isn't running — none of which is persisted, so none is
                       claimed here).
  ``retry_scheduled``  PENDING_GENERATION after a failed try: `next_generation_at`
                       is in the future and no worker will claim it before then.
  ``running``          GENERATING, claimed within the claim TTL: a worker holds it.
  ``stale``            GENERATING, claimed MORE than the TTL ago: the claim belongs
                       to a worker that died. The next worker pass takes it over
                       (`list_stale_generating` uses the same TTL) and either links
                       the draft that worker already wrote or returns the slot to
                       the queue / fails it after the attempt limit. It is not a
                       failure in itself.
  ``unknown``          GENERATING with no claim time — inconsistent metadata; the
                       client must not guess.

A retry time that has already passed means the slot is claimable again, so it is
``queued``. Boundaries: a claim exactly ``ttl`` old is still ``running`` (the worker
recovers claims strictly older than the TTL, `generation_claimed_at < now - ttl`).

Clocks (GMB-C2.1): the inputs are stamped on the DATABASE clock — `claim_generation`
and a stale takeover set `generation_claimed_at = now()`, `_generation_failed` sets
`next_generation_at` from `db_now()`, and the worker's recovery and candidate
selection compare against the database's `now()`. The caller passes ``now`` from the
API server's clock (`utcnow()` in `GmbPostSeriesOccurrenceResponse`). Skew between
the two only moves the instant a claim reads ``stale`` (or a retry reads ``queued``)
relative to what the worker will actually do — at most a cautious "taking longer"
label shown early or late; it never makes a slot fail, and the worker's own
decisions use the database clock alone.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

QUEUED = "queued"
RETRY_SCHEDULED = "retry_scheduled"
RUNNING = "running"
STALE = "stale"
UNKNOWN = "unknown"

GENERATION_STATES = (QUEUED, RETRY_SCHEDULED, RUNNING, STALE, UNKNOWN)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def generation_state(
    *,
    status: str | None,
    generation_claimed_at: datetime | None,
    next_generation_at: datetime | None,
    claim_ttl_seconds: int,
    now: datetime,
) -> str | None:
    now = _aware(now)
    if status == "PENDING_GENERATION":
        retry_at = _aware(next_generation_at)
        return RETRY_SCHEDULED if retry_at is not None and retry_at > now else QUEUED
    if status == "GENERATING":
        claimed = _aware(generation_claimed_at)
        if claimed is None:
            return UNKNOWN
        return STALE if claimed < now - timedelta(seconds=claim_ttl_seconds) else RUNNING
    return None
