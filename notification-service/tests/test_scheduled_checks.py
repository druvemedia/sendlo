"""`ScheduledCheckService` — the three real scheduled-check handlers
(Gate 6). The three peer-service HTTP clients are faked (hand-rolled
stubs returning canned response shapes, not mocks) — same "no dedicated
client-level tests anywhere in this codebase, exercise the service layer
that wraps them instead" convention already established for `Auth
ServiceClient`/`PaymentServiceClient`-shaped classes; the real HTTP calls
are proven in live verification, not here.
"""

import uuid

import pytest

from app.core.config import Settings
from app.services.scheduled_checks import (
    INSTAGRAM_TOKEN_EXPIRING_SOON,
    SUBSCRIPTION_EXPIRING_SOON,
    USAGE_THRESHOLD_REACHED,
    ScheduledCheckService,
)

pytestmark = pytest.mark.asyncio


class _FakePaymentClient:
    def __init__(self, *, rows: list[dict] | None = None) -> None:
        self._rows = rows or []
        self.calls: list[int] = []

    async def list_subscriptions_expiring_soon(self, *, within_days: int) -> list[dict]:
        self.calls.append(within_days)
        return self._rows


class _FakeUsageClient:
    def __init__(self, *, rows: list[dict] | None = None) -> None:
        self._rows = rows or []
        self.calls: list[float] = []

    async def list_usage_threshold_hits(self, *, threshold_percent: float) -> list[dict]:
        self.calls.append(threshold_percent)
        return self._rows


class _FakeInstagramClient:
    def __init__(self, *, rows: list[dict] | None = None) -> None:
        self._rows = rows or []
        self.calls: list[int] = []

    async def list_accounts_token_expiring_soon(self, *, within_days: int) -> list[dict]:
        self.calls.append(within_days)
        return self._rows


class _FailingClient:
    async def list_subscriptions_expiring_soon(self, *, within_days: int) -> list[dict]:
        raise RuntimeError("boom")


class _FakeRulesEngine:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list]] = []

    async def handle_scheduled_check(self, *, check_name: str, hits: list) -> int:
        self.calls.append((check_name, hits))
        return len(hits)


def _service(*, payment_rows=None, usage_rows=None, instagram_rows=None, payment_client=None) -> ScheduledCheckService:
    return ScheduledCheckService(
        settings=Settings(
            SUBSCRIPTION_EXPIRING_SOON_WINDOW_DAYS=3, USAGE_THRESHOLD_PERCENT=80.0,
            INSTAGRAM_TOKEN_EXPIRING_SOON_WINDOW_DAYS=3,
        ),
        payment_client=payment_client or _FakePaymentClient(rows=payment_rows),
        usage_client=_FakeUsageClient(rows=usage_rows),
        instagram_client=_FakeInstagramClient(rows=instagram_rows),
    )


async def test_check_subscription_expiring_soon_builds_a_stable_per_period_dedup_key():
    user_id = uuid.uuid4()
    subscription_id = str(uuid.uuid4())
    service = _service(
        payment_rows=[
            {
                "user_id": str(user_id), "id": subscription_id, "status": "ACTIVE",
                "current_period_end": "2026-09-01T00:00:00+00:00", "plan_id": str(uuid.uuid4()),
            }
        ]
    )

    hits = await service.check_subscription_expiring_soon()

    assert len(hits) == 1
    hit = hits[0]
    assert hit.user_id == user_id
    assert hit.dedup_key == f"{SUBSCRIPTION_EXPIRING_SOON}:{subscription_id}:2026-09-01T00:00:00+00:00"
    assert hit.variables["status"] == "ACTIVE"
    assert hit.variables["current_period_end"] == "2026-09-01T00:00:00+00:00"


async def test_check_subscription_expiring_soon_passes_through_the_configured_window():
    payment_client = _FakePaymentClient()
    service = _service(payment_client=payment_client)

    await service.check_subscription_expiring_soon()

    assert payment_client.calls == [3]


async def test_check_subscription_expiring_soon_skips_incomplete_rows():
    service = _service(payment_rows=[{"user_id": None, "id": "x", "current_period_end": "y"}])

    hits = await service.check_subscription_expiring_soon()

    assert hits == []


async def test_check_usage_threshold_reached_builds_a_stable_per_period_dedup_key():
    user_id = uuid.uuid4()
    service = _service(
        usage_rows=[
            {
                "user_id": str(user_id), "metric": "monthly_dm", "used": 85, "limit": 100, "percent": 85.0,
                "period_start": "2026-08-01T00:00:00+00:00",
            }
        ]
    )

    hits = await service.check_usage_threshold_reached()

    assert len(hits) == 1
    hit = hits[0]
    assert hit.dedup_key == f"{USAGE_THRESHOLD_REACHED}:{user_id}:monthly_dm:2026-08-01T00:00:00+00:00"
    assert hit.variables == {"metric": "monthly_dm", "used": "85", "limit": "100", "percent": "85"}


async def test_check_instagram_token_expiring_soon_builds_a_stable_per_token_dedup_key():
    user_id = uuid.uuid4()
    account_id = str(uuid.uuid4())
    service = _service(
        instagram_rows=[
            {
                "user_id": str(user_id), "id": account_id, "username": "creator1",
                "token_expires_at": "2026-08-22T00:00:00+00:00",
            }
        ]
    )

    hits = await service.check_instagram_token_expiring_soon()

    assert len(hits) == 1
    hit = hits[0]
    assert hit.dedup_key == f"{INSTAGRAM_TOKEN_EXPIRING_SOON}:{account_id}:2026-08-22T00:00:00+00:00"
    assert hit.variables == {"username": "creator1", "token_expires_at": "2026-08-22T00:00:00+00:00"}


async def test_run_all_calls_the_rules_engine_once_per_check():
    user_id = uuid.uuid4()
    service = _service(
        payment_rows=[
            {
                "user_id": str(user_id), "id": str(uuid.uuid4()), "status": "ACTIVE",
                "current_period_end": "2026-09-01T00:00:00+00:00", "plan_id": str(uuid.uuid4()),
            }
        ],
    )
    rules_engine = _FakeRulesEngine()

    results = await service.run_all(rules_engine)

    check_names = {name for name, _ in rules_engine.calls}
    assert check_names == {SUBSCRIPTION_EXPIRING_SOON, USAGE_THRESHOLD_REACHED, INSTAGRAM_TOKEN_EXPIRING_SOON}
    assert results[SUBSCRIPTION_EXPIRING_SOON] == 1
    assert results[USAGE_THRESHOLD_REACHED] == 0
    assert results[INSTAGRAM_TOKEN_EXPIRING_SOON] == 0


async def test_run_all_a_failing_check_does_not_abort_the_others():
    """One peer service being briefly unreachable must not prevent the
    other two checks (which have nothing to do with it) from running this
    same tick."""
    service = ScheduledCheckService(
        settings=Settings(),
        payment_client=_FailingClient(),
        usage_client=_FakeUsageClient(
            rows=[
                {
                    "user_id": str(uuid.uuid4()), "metric": "monthly_dm", "used": 90, "limit": 100,
                    "percent": 90.0, "period_start": "2026-08-01T00:00:00+00:00",
                }
            ]
        ),
        instagram_client=_FakeInstagramClient(),
    )
    rules_engine = _FakeRulesEngine()

    results = await service.run_all(rules_engine)

    assert SUBSCRIPTION_EXPIRING_SOON not in results  # the failing check is simply absent, not a crash
    assert results[USAGE_THRESHOLD_REACHED] == 1
    assert results[INSTAGRAM_TOKEN_EXPIRING_SOON] == 0
