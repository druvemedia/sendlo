"""GMB-AUTOFIX-P2 test helpers: a fake Google client with a scriptable profile, and DB/Redis seeding.

NO test using these ever reaches Google: every profile read and write goes to `FixFakeGoogle`.
"""

from __future__ import annotations

import copy
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text, update

import app.api.deps as deps
from app.api.v1 import audit_center as center_api
from app.api.v1 import audit_fixes as fixes_api
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_audit_action import GmbAuditAction
from app.models.gmb_audit_fix import GmbAuditFix, GmbAuditFixEvent
from app.models.gmb_location import GmbLocation
from app.workers import gmb_fix_worker
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.cache import entitlement_cache_key
from sendlo_shared.redis import RedisClient
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.test_gmb_audit_api import API, _auth_header, _cleanup, _seed  # noqa: F401

NOW = datetime.now(timezone.utc)
CURRENT = "Skyra Dental is a dentist in Badlapur."
# GMB-AUTOFIX M2.1: proposals need a valid resource-key configuration while a fix flag is on. A random, test-only
# secret per test run — never a committed value.
TEST_RESOURCE_KEY = {"gmb_fix_resource_key_secrets": SecretStr(f"v1:{secrets.token_urlsafe(32)}"),
                     "gmb_fix_resource_key_current": "v1"}
ENABLED = get_settings().model_copy(update={"gmb_fix_enabled": True, "gmb_fix_ai_provider": "template",
                                            **TEST_RESOURCE_KEY})


class FixFakeGoogle(FakeGoogleBusinessProfileClient):
    """Profile reads/writes for the description fix. `errors[kind]` is a FIFO of exceptions raised by the next
    call of that kind (`read`, `validate`, `patch`); `None` entries mean "succeed"."""

    DESCRIPTION_UPDATE_MASK = "profile.description"

    def __init__(self, **kw) -> None:
        super().__init__(google_user_id=f"google-{uuid.uuid4().hex[:8]}", **kw)
        self.fix_profile = {
            "name": "locations/67890", "title": "Skyra Dental", "languageCode": "en",
            "categories": {"primaryCategory": {"name": "categories/gcid:dentist", "displayName": "Dentist"}},
            "storefrontAddress": {"locality": "Badlapur"},
            "profile": {"description": CURRENT},
            "metadata": {"hasPendingEdits": False},
        }
        self.fix_calls: list[tuple[str, str]] = []
        self.fix_errors: dict[str, list] = {"read": [], "validate": [], "patch": []}
        self.apply_patch = True
        self.pending_after_patch = False
        self.patched_values: list[str] = []

    def _maybe_raise(self, kind: str) -> None:
        queue = self.fix_errors[kind]
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc

    def set_description(self, text: str, *, pending: bool = False) -> None:
        self.fix_profile["profile"]["description"] = text
        self.fix_profile["metadata"]["hasPendingEdits"] = pending

    async def get_location_profile(self, *, access_token: str, location_resource: str) -> dict:
        self.fix_calls.append(("read", location_resource))
        self._maybe_raise("read")
        return copy.deepcopy(self.fix_profile)

    async def patch_location_description(self, *, access_token: str, location_resource: str, description: str,
                                         validate_only: bool) -> dict:
        kind = "validate" if validate_only else "patch"
        self.fix_calls.append((kind, location_resource))
        self._maybe_raise(kind)
        if validate_only:
            return {}
        self.patched_values.append(description)
        if self.apply_patch:
            self.set_description(description, pending=self.pending_after_patch)
        return copy.deepcopy(self.fix_profile)

    def writes(self) -> list[str]:
        return [k for k, _ in self.fix_calls if k in ("validate", "patch")]


class FakeGate:
    def __init__(self, state: RestrictionState = RestrictionState.ALLOW) -> None:
        self.state_value = state

    async def state(self, user_id) -> RestrictionState:
        return self.state_value

    async def require_allowed(self, user_id) -> None:
        from sendlo_shared.account_restrictions import AccountRestricted, RestrictionUnknown

        if self.state_value is RestrictionState.RESTRICTED:
            raise AccountRestricted(str(user_id))
        if self.state_value is RestrictionState.UNKNOWN:
            raise RestrictionUnknown(str(user_id))


def install(monkeypatch, google: FixFakeGoogle, *, settings=ENABLED) -> RedisClient:
    redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(deps, "settings", settings)
    monkeypatch.setattr(deps, "google_client", google)
    monkeypatch.setattr(deps, "redis_client", redis)
    monkeypatch.setattr("app.services.fix.service.restriction_gate", FakeGate())
    for dep in (fixes_api.fix_create_rate_limit, fixes_api.fix_update_rate_limit, center_api.action_update_rate_limit):
        app.dependency_overrides[dep] = lambda: None
    return redis


def uninstall() -> None:
    for dep in (fixes_api.fix_create_rate_limit, fixes_api.fix_update_rate_limit, center_api.action_update_rate_limit):
        app.dependency_overrides.pop(dep, None)


def run(client: TestClient, coro_fn):
    return client.portal.call(coro_fn)


def seed_action(client: TestClient, owner: uuid.UUID, loc: str, check_id: str = "PRF_002") -> str:
    """A live Action Center item for `check_id`, plus a verified location (as Google reports it)."""
    action_id = uuid.uuid4()

    async def _impl():
        async with database.session_scope() as session:
            await session.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc)).values(is_verified=True))
            session.add(GmbAuditAction(
                id=action_id, user_id=owner, gmb_location_id=uuid.UUID(loc), check_id=check_id, rule_version="1",
                severity="HIGH", impact_area="PROFILE", area="PROFILE", title="Business description is present",
                recommendation="Add a description.", last_outcome="FAIL", first_finding_id="F-001",
                first_detected_at=NOW, last_finding_id="F-001", last_detected_at=NOW, last_checked_at=NOW,
                expires_at=NOW + timedelta(days=30)))

    run(client, _impl)
    return str(action_id)


def grant_plan(client: TestClient, redis: RedisClient, user_id: uuid.UUID, *, active: bool = True) -> None:
    value = {"subscription_active": active, "plan_id": str(uuid.uuid4()), "limits": {}, "features": {},
             "period_start": None, "period_end": None}
    run(client, lambda: redis.set_json(entitlement_cache_key(str(user_id)), value))


def drop_plan(client: TestClient, redis: RedisClient, user_id: uuid.UUID) -> None:
    run(client, lambda: redis.delete(entitlement_cache_key(str(user_id))))


def fix_row(client: TestClient, fix_id: str) -> GmbAuditFix:
    async def _impl():
        async with database.session_scope() as session:
            return await session.get(GmbAuditFix, uuid.UUID(fix_id))

    return run(client, _impl)


def set_fix(client: TestClient, fix_id: str, **values) -> None:
    async def _impl():
        async with database.session_scope() as session:
            await session.execute(update(GmbAuditFix).where(GmbAuditFix.id == uuid.UUID(fix_id)).values(**values))

    run(client, _impl)


def set_fix_as_maintenance(client: TestClient, fix_id: str, **values) -> None:
    """TEST-ONLY privileged maintenance (GMB-AUTOFIX M2.5): the database refuses ordinary changes to the coordination
    columns of a PROTECTED fix (unresolved W5 or resolved), so a test that simulates elapsed time on one — moving its
    write marker or review deadline into the past — does it the way only a superuser can: with
    `session_replication_role = replica` (the disposable test container's role is one). Never available to the
    application: no session variable or flag relaxes the guards."""
    async def _impl():
        async with database.session_scope() as session:
            await session.execute(text("SET LOCAL session_replication_role = replica"))
            await session.execute(update(GmbAuditFix).where(GmbAuditFix.id == uuid.UUID(fix_id)).values(**values))

    run(client, _impl)


def events(client: TestClient, fix_id: str) -> list[tuple[str | None, str, str, str | None]]:
    async def _impl():
        async with database.session_scope() as session:
            rows = await session.scalars(select(GmbAuditFixEvent).where(GmbAuditFixEvent.fix_id == uuid.UUID(fix_id))
                                         .order_by(GmbAuditFixEvent.created_at, GmbAuditFixEvent.id))
            return [(e.from_status, e.to_status, e.actor, e.code) for e in rows]

    return run(client, _impl)


def worker_pass(client: TestClient, google: FixFakeGoogle, *, settings=ENABLED, gate: FakeGate | None = None) -> int:
    redis = RedisClient(get_settings().redis_url)
    return run(client, lambda: gmb_fix_worker.run_once(settings=settings, google=google, redis=redis,
                                                       gate=gate or FakeGate()))


def create(client: TestClient, owner: uuid.UUID, action_id: str, *, source: str = "AI", text: str | None = None,
           headers: dict | None = None):
    body = {"source": source} | ({"text": text} if text is not None else {})
    return client.post(f"{API}/actions/{action_id}/fixes", json=body, headers={**_auth_header(owner), **(headers or {})})


def approve(client: TestClient, owner: uuid.UUID, fix: dict, **override):
    body = {"expected_version": fix["version"], "approved_value_hash": fix["proposed_value_hash"], "consent": True}
    return client.post(f"{API}/fixes/{fix['id']}/approve", json={**body, **override}, headers=_auth_header(owner))


def code_of(response) -> str | None:
    errors = response.json().get("errors") or []
    return errors[0].get("code") if errors else None
