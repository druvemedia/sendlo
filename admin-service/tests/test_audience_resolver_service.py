"""`AudienceResolverService` — manual-campaign audience resolution (Gate
7). Peer-service clients are faked (hand-rolled stubs returning canned
paginated response shapes, not mocks) — same "exercise the service layer
that wraps the client, not the client itself" convention as notification-
service's `test_scheduled_checks.py`. Real cross-service HTTP calls are
proven separately in `test_notification_campaigns_api.py`.
"""

import uuid

import pytest

from app.services.audience_resolver_service import AudienceResolverService
from sendlo_shared.exceptions import ValidationException

pytestmark = pytest.mark.asyncio


def _page(rows: list[dict], *, total: int | None = None) -> dict:
    return {"data": rows, "metadata": {"total": total if total is not None else len(rows)}}


class _FakePaymentClient:
    def __init__(self, *, rows: list[dict]) -> None:
        self._rows = rows

    async def list_subscriptions(self, *, admin_user_id, action_id, page, page_size, status=None, plan_id=None):
        if page > 1:
            return _page([])
        return _page(self._rows)


class _FakeInstagramClient:
    def __init__(self, *, rows: list[dict]) -> None:
        self._rows = rows

    async def list_accounts(self, *, admin_user_id, action_id, page, page_size, connected=None):
        if page > 1:
            return _page([])
        return _page(self._rows)


class _FakeUsageClient:
    def __init__(self, *, rows: list[dict]) -> None:
        self._rows = rows

    async def list_usage_threshold_hits(self, *, admin_user_id, action_id, threshold_percent=80.0):
        return _page(self._rows)


class _FakeAuthClient:
    pass


def _service(*, payment_rows=None, instagram_rows=None, usage_rows=None) -> AudienceResolverService:
    return AudienceResolverService(
        auth_client=_FakeAuthClient(),
        payment_client=_FakePaymentClient(rows=payment_rows or []),
        instagram_client=_FakeInstagramClient(rows=instagram_rows or []),
        usage_client=_FakeUsageClient(rows=usage_rows or []),
    )


async def test_resolve_with_explicit_user_ids_short_circuits_everything_else():
    user_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    service = _service(payment_rows=[{"user_id": "should-never-be-seen"}])

    resolved = await service.resolve(admin_id=uuid.uuid4(), segment_filter={"user_ids": user_ids})

    assert resolved == set(user_ids)


async def test_resolve_by_single_filter_returns_its_full_set():
    user_a, user_b = str(uuid.uuid4()), str(uuid.uuid4())
    service = _service(payment_rows=[{"user_id": user_a}, {"user_id": user_b}])

    resolved = await service.resolve(admin_id=uuid.uuid4(), segment_filter={"plan_id": str(uuid.uuid4())})

    assert resolved == {user_a, user_b}


async def test_resolve_combines_two_filters_with_intersection():
    user_a, user_b, user_c = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    service = _service(
        payment_rows=[{"user_id": user_a}, {"user_id": user_b}],
        instagram_rows=[{"user_id": user_b}, {"user_id": user_c}],
    )

    resolved = await service.resolve(
        admin_id=uuid.uuid4(), segment_filter={"plan_id": str(uuid.uuid4()), "instagram_connected": True}
    )

    assert resolved == {user_b}  # only the user present in BOTH sets


async def test_resolve_usage_metric_filters_hits_client_side_by_metric():
    user_dm, user_comments = str(uuid.uuid4()), str(uuid.uuid4())
    service = _service(
        usage_rows=[
            {"user_id": user_dm, "metric": "monthly_dm", "percent": 90},
            {"user_id": user_comments, "metric": "monthly_comments", "percent": 90},
        ]
    )

    resolved = await service.resolve(
        admin_id=uuid.uuid4(), segment_filter={"usage_metric": "monthly_dm", "usage_threshold_percent": 80.0}
    )

    assert resolved == {user_dm}


async def test_resolve_with_no_filters_at_all_is_rejected():
    service = _service()
    with pytest.raises(ValidationException):
        await service.resolve(admin_id=uuid.uuid4(), segment_filter={})


async def test_resolve_paginates_across_multiple_pages():
    rows = [{"user_id": str(uuid.uuid4())} for _ in range(3)]

    class _PagedPaymentClient:
        def __init__(self) -> None:
            self.calls = 0

        async def list_subscriptions(self, *, admin_user_id, action_id, page, page_size, status=None, plan_id=None):
            self.calls += 1
            if page == 1:
                return _page([rows[0]], total=3)
            if page == 2:
                return _page([rows[1]], total=3)
            if page == 3:
                return _page([rows[2]], total=3)
            return _page([], total=3)

    payment_client = _PagedPaymentClient()
    service = AudienceResolverService(
        auth_client=_FakeAuthClient(), payment_client=payment_client, instagram_client=_FakeInstagramClient(rows=[]),
        usage_client=_FakeUsageClient(rows=[]),
    )

    resolved = await service.resolve(admin_id=uuid.uuid4(), segment_filter={"plan_id": str(uuid.uuid4())})

    assert resolved == {row["user_id"] for row in rows}
    assert payment_client.calls == 3  # stopped once `total` was reached, not looped further
