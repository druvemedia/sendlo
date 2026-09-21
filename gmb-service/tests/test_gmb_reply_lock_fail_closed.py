"""GMB-9E, item G: `GmbReplyGenerationService._acquire_lock_fail_closed` —
the fail-closed lock primitive GMB-9F's automation path
(`automate_review`) now uses. Not called by any manual/owner-triggered
endpoint in this codebase — these tests exercise the method directly, in
isolation from `automate_review` itself (see `test_gmb_reply_automation.py`
for the end-to-end automation tests, including ones that exercise this
exact lock through `automate_review`).

Also proves, by contrast, that the EXISTING manual lock (`_acquire_lock`)
still fails OPEN exactly as before — GMB-9E/9F do not alter manual
semantics.
"""

from __future__ import annotations

import uuid

import pytest

from app.core.config import get_settings
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.gmb_reply_generation_attempt_repository import (
    GmbReplyGenerationAttemptRepository,
)
from app.repositories.gmb_review_repository import GmbReviewRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.services.gmb_reply_generation_service import GmbReplyGenerationService
from app.services.oauth_service import GmbOAuthService
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio


class _BrokenRedis:
    """Stands in for `sendlo_shared.redis.RedisClient`: every lock call
    raises, simulating a genuine Redis outage."""

    async def acquire_idempotency_lock(self, idempotency_key: str, *, ttl_seconds: int = 86400) -> bool:  # noqa: ARG002
        raise ConnectionError("Redis unavailable")

    async def release_idempotency_lock(self, idempotency_key: str) -> None:  # noqa: ARG002
        raise ConnectionError("Redis unavailable")


class _WorkingRedis:
    """A minimal in-memory stand-in that actually claims keys, so the
    "lock genuinely acquired" branch of `_acquire_lock_fail_closed` can be
    exercised too (not just the failure branch)."""

    def __init__(self) -> None:
        self._held: set[str] = set()

    async def acquire_idempotency_lock(self, idempotency_key: str, *, ttl_seconds: int = 86400) -> bool:  # noqa: ARG002
        if idempotency_key in self._held:
            return False
        self._held.add(idempotency_key)
        return True

    async def release_idempotency_lock(self, idempotency_key: str) -> None:
        self._held.discard(idempotency_key)


def _make_service(db, *, redis) -> GmbReplyGenerationService:
    client = FakeGoogleBusinessProfileClient()
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=None,  # not exercised by any test in this file
        gmb_account_repo=GmbAccountRepository(db),
        google_client=client,
    )
    return GmbReplyGenerationService(
        db=db,
        settings=get_settings(),
        redis_client=redis,
        location_repo=GmbLocationRepository(db),
        review_repo=GmbReviewRepository(db),
        context_repo=BusinessContextRepository(db),
        automation_repo=AutomationSettingsRepository(db),
        attempt_repo=GmbReplyGenerationAttemptRepository(db),
        account_repo=GmbAccountRepository(db),
        oauth_service=oauth_service,
        google_client=client,
        generator=None,  # not exercised by any test in this file
        consent_repo=GmbReplyAutomationConsentRepository(db),
    )


async def test_fail_closed_helper_returns_false_when_redis_raises(db_session):
    service = _make_service(db_session, redis=_BrokenRedis())

    acquired = await service._acquire_lock_fail_closed(f"gmb-reply-gen:{uuid.uuid4()}", 60)

    assert acquired is False  # never "proceed" on a backend failure


async def test_fail_closed_helper_returns_true_on_a_genuine_acquisition(db_session):
    service = _make_service(db_session, redis=_WorkingRedis())
    key = f"gmb-reply-gen:{uuid.uuid4()}"

    assert await service._acquire_lock_fail_closed(key, 60) is True
    # a second, concurrent-style attempt for the SAME key must not also
    # succeed — genuine mutual exclusion, not merely "didn't raise".
    assert await service._acquire_lock_fail_closed(key, 60) is False


async def test_existing_manual_lock_still_fails_open_unlike_the_new_helper(db_session):
    """The contrast that matters: GMB-9E adds a fail-closed PRIMITIVE, it
    does not change what any manual endpoint does today — `_acquire_lock`
    (used by every one of them) still proceeds unguarded on the exact same
    Redis failure the new helper refuses to."""
    service = _make_service(db_session, redis=_BrokenRedis())
    key = f"gmb-reply-gen:{uuid.uuid4()}"

    acquired, backend_ok = await service._acquire_lock(key, 60)
    fail_closed_result = await service._acquire_lock_fail_closed(key, 60)

    assert (acquired, backend_ok) == (True, False)  # unchanged: "proceed unguarded"
    assert fail_closed_result is False  # the new helper: "do not proceed"
