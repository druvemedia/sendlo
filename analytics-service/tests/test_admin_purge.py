"""Sendlo V1.1.3 — analytics-service account-deletion purge: every raw
event linked to the user (incl. the email/phone/IP-bearing auth payloads)
and per-user aggregates go; anonymous platform totals are retained with a
recorded reason. Real Postgres via `db_session` (rolled back) + the real
route for authorization."""

import uuid
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, or_, select

from app.models.daily_active_entity import DailyActiveEntity
from app.models.daily_platform_metric import DailyPlatformMetric
from app.models.daily_workspace_metric import DailyWorkspaceMetric
from app.models.raw_event import RawEvent
from app.services.admin_purge_service import AdminPurgeService


def _event(**kw) -> RawEvent:
    now = datetime.now(timezone.utc)
    return RawEvent(
        event_id=uuid.uuid4().hex, event_name=kw.pop("event_name", "user.logged_in"), occurred_at=now,
        ingested_at=now, product_area="auth", source="auth-service", **kw,
    )


@pytest.mark.asyncio
async def test_purge_removes_personal_data_and_user_aggregates_only(db_session):
    uid, other = str(uuid.uuid4()), str(uuid.uuid4())
    day = date(2031, 1, 1)
    db_session.add_all([
        _event(event_name="user.registered", workspace_id=uid, actor_id=uid,
               properties={"user_id": uid, "email": "x@example.com", "phone": "+910000000000"}),
        _event(workspace_id=uid, actor_id=uid, properties={"user_id": uid, "ip_address": "203.0.113.7"}),
        _event(actor_type="USER", actor_id=uid, workspace_id=None, properties={}),  # actor only
        _event(entity_id=uid, workspace_id=None, properties={}),  # entity only
        _event(workspace_id=None, properties={"user_id": uid}),  # payload only
        _event(workspace_id=other, actor_id=other, properties={"user_id": other}),  # bystander
        DailyWorkspaceMetric(workspace_id=uid, metric_date=day, metric_name="dm_sent", value=4),
        DailyWorkspaceMetric(workspace_id=other, metric_date=day, metric_name="dm_sent", value=1),
        DailyActiveEntity(activity_date=day, workspace_id=uid, activity_type="login"),
        DailyPlatformMetric(metric_date=day, metric_name="dau", value=2),
    ])
    await db_session.flush()

    result = await AdminPurgeService(session=db_session).purge_user(uuid.UUID(uid))

    assert result["raw_events_deleted"] == 5
    assert result["daily_workspace_metrics_deleted"] == 1 and result["daily_active_entities_deleted"] == 1
    assert result["retained"]["daily_platform_metrics"]["reason"].startswith("anonymous")
    linked = list(
        await db_session.scalars(
            select(RawEvent).where(
                or_(RawEvent.workspace_id.in_([uid, other]), RawEvent.actor_id == uid, RawEvent.entity_id == uid,
                    RawEvent.properties["user_id"].astext.in_([uid, other]))
            )
        )
    )
    assert [e.workspace_id for e in linked] == [other]  # only the bystander's event survives
    assert "x@example.com" not in str([e.properties for e in linked])
    assert "203.0.113.7" not in str([e.properties for e in linked])
    platform = await db_session.scalar(
        select(func.count()).select_from(DailyPlatformMetric).where(DailyPlatformMetric.metric_date == day)
    )
    assert platform == 1  # anonymous totals retained

    again = await AdminPurgeService(session=db_session).purge_user(uuid.UUID(uid))
    assert again["raw_events_deleted"] == 0 and again["daily_workspace_metrics_deleted"] == 0


def test_route_requires_credential_and_succeeds_for_unknown_user():
    from app.core.config import get_settings
    from app.main import app

    s = get_settings()
    headers = {"Authorization": f"Bearer {s.admin_service_credential}", "X-Admin-Service-Identity": "admin-service",
               "X-Admin-User-ID": "system"}
    with TestClient(app) as client:
        assert client.delete(f"/api/v1/internal/users/{uuid.uuid4()}/purge").status_code == 401
        r = client.delete(f"/api/v1/internal/users/{uuid.uuid4()}/purge", headers=headers)
        assert r.status_code == 200 and r.json()["data"]["raw_events_deleted"] == 0
