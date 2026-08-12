"""Usage & Limits Tracking, Phase 8: the `UsagePeriod` row lifecycle — which
row a given (user, "right now") ledger write belongs to.

Deliberately lazy, not a scheduled rollover job: `get_or_create_current_period`
is called by the ledger consumer on every event it processes, and simply
creates a new row the first time it notices `current_usage_period()` has
moved past whatever period the last-known "current" row was for — the same
"a period that doesn't exist yet just means zero so far" reasoning the
Redis gate already applies to its own counter keys. A user with no events in
a given month never gets a row for that month at all, which is fine; there's
nothing to record.

No explicit handling for renewal/upgrade/downgrade here on purpose — see
`sendlo_shared.usage.current_usage_period`'s docstring for why anchoring
purely to the calendar (never `Subscription.current_period_start/end`)
already gets all of that for free.
"""

import uuid

from app.models.usage_period import UsagePeriod
from app.repositories.usage_period_repository import UsagePeriodRepository
from sendlo_shared.usage import current_usage_period


async def get_or_create_current_period(period_repo: UsagePeriodRepository, user_id: uuid.UUID) -> UsagePeriod:
    period_start, period_end = current_usage_period()

    current = await period_repo.get_current_for_user(user_id)
    if current is not None and current.period_start == period_start:
        return current

    # Either no period row exists yet for this user, or the last-known
    # "current" one is for an earlier calendar month — either way, this
    # user's usage now belongs to a new period.
    await period_repo.mark_superseded(user_id)
    return await period_repo.create(
        UsagePeriod(user_id=user_id, period_start=period_start, period_end=period_end, is_current=True)
    )
