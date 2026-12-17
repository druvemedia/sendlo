"""GMB-AUTOFIX-P2 x account deletion (account-deletion decision D6, 2026-11-06: retain history, remove access).

Real app + Postgres/Redis, fake Google only. Proves:
  * open fixes are CANCELLED (`ACCOUNT_DELETED`) with one event each; nothing is deleted; counts are reported;
  * EXECUTING / pending fixes are left to the worker, which then fails them with no Google call;
  * neither the deleted identity nor a newly registered user (even re-connecting the same Google identity) can
    reach the retained fixes;
  * audit M2: EVERY table of the `gmb` schema has exactly one explicit deletion policy
    (`admin_purge_service.TABLE_DELETION_POLICY`): RETAINED / STOPPED / DELETED / CHILD_OF(parent) /
    EXEMPT(reason); child links cascade; every retained table is counted in the deletion report; the stop step
    touches exactly the STOPPED tables;
  * `gmb_post_series_create_keys` and `gmb_location_photo_batches` are retained AND counted; a new identity
    cannot replay an old user's idempotency key; location / series deletion cascades the expected children.
"""

from __future__ import annotations

import inspect
import re
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.api.v1.post_series import series_create_rate_limit
from app.db.session import database
from app.main import app
from app.models.base import Base
from app.models.gmb_audit_fix import FIX_KIND_DESCRIPTION, FIX_KIND_SERVICE_ITEMS, GmbAuditFix, GmbAuditFixEvent
from app.models.gmb_location import GmbLocation
from app.models.gmb_location_photo import GmbLocationPhotoBatch
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesCreateKey, GmbPostSeriesOccurrence
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.services import admin_purge_service as purge_module
from app.services.admin_purge_service import (
    _REPORTED_SEPARATELY,
    _RETAINED_TABLES,
    DELETED,
    RETAINED,
    STOPPED,
    TABLE_DELETION_POLICY,
    AdminPurgeService,
    ChildOf,
    Exempt,
)
from app.services.series_idempotency import key_hash
from tests.fix_test_utils import (
    API,
    FixFakeGoogle,
    _auth_header,
    _cleanup,
    _seed,
    approve,
    create,
    events,
    fix_row,
    grant_plan,
    install,
    run,
    seed_action,
    set_fix,
    uninstall,
    worker_pass,
)

OWNER_TEXT = "Skyra Dental is a dentist in Badlapur offering family dental care."
SERIES_BODY = {"frequency_unit": "DAY", "interval": 1, "local_time": "09:00", "time_zone": "UTC",
               "start_date": str(datetime.now(timezone.utc).date())}


class _RevokeOnly:
    def __init__(self) -> None:
        self.revoked: list[str] = []

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        self.revoked.append(token)
        return "revoked"


def _purge(client: TestClient, user_id: uuid.UUID) -> dict:
    async def _impl():
        async with database.session_scope() as session:
            return await AdminPurgeService(session=session, google_client=_RevokeOnly()).purge_user(user_id)

    return run(client, _impl)


def _schema_tables() -> dict:
    schema = Base.metadata.schema
    return {t.name: t for t in Base.metadata.tables.values() if t.schema == schema}


def test_every_gmb_table_has_exactly_one_explicit_deletion_policy():
    """Exact equality, both ways: a NEW table without a classification fails, and a classification for a table
    that no longer exists fails. No allowlists, no heuristics about which columns a table has."""
    tables, policy = set(_schema_tables()), set(TABLE_DELETION_POLICY)
    assert tables - policy == set(), f"tables without a deletion policy: {sorted(tables - policy)}"
    assert policy - tables == set(), f"policies for tables that do not exist: {sorted(policy - tables)}"
    for name, kind in TABLE_DELETION_POLICY.items():
        assert kind in (RETAINED, STOPPED, DELETED) or isinstance(kind, (ChildOf, Exempt)), name


def test_child_of_requires_an_on_delete_cascade_foreign_key_to_a_classified_parent():
    tables = _schema_tables()
    children = {n: k for n, k in TABLE_DELETION_POLICY.items() if isinstance(k, ChildOf)}
    assert children, "the policy declares at least one child table"
    for name, kind in children.items():
        assert kind.parent in TABLE_DELETION_POLICY, f"{name}: parent {kind.parent} is not classified"
        parent_policy = TABLE_DELETION_POLICY[kind.parent]
        assert parent_policy in (RETAINED, STOPPED, DELETED), f"{name}: parent must be retained/stopped/deleted"
        fks = [fk for fk in tables[name].foreign_keys if fk.column.table.name == kind.parent]
        assert fks and all((fk.ondelete or "").upper() == "CASCADE" for fk in fks), \
            f"{name}: needs an ON DELETE CASCADE foreign key to {kind.parent}"


def test_every_exemption_carries_a_meaningful_reason():
    for name, kind in TABLE_DELETION_POLICY.items():
        if isinstance(kind, Exempt):
            reason = (kind.reason or "").strip()
            assert len(reason) >= 40 and not re.fullmatch(r"(?i)(tbd|todo|n/?a|none|exempt).*", reason), name


def test_every_retained_stopped_or_child_table_is_in_the_deletion_report():
    expected = {n for n, k in TABLE_DELETION_POLICY.items()
                if (k in (RETAINED, STOPPED) or isinstance(k, ChildOf)) and n not in _REPORTED_SEPARATELY}
    assert set(_RETAINED_TABLES) == expected
    assert {"gmb_post_series_create_keys", "gmb_location_photo_batches"} <= set(_RETAINED_TABLES)
    assert TABLE_DELETION_POLICY["gmb_post_series_create_keys"] == RETAINED
    assert TABLE_DELETION_POLICY["gmb_location_photo_batches"] == RETAINED
    for name in _REPORTED_SEPARATELY:
        assert TABLE_DELETION_POLICY[name] in (RETAINED, STOPPED)
    # Names that never existed are gone from the policy (they were in the old allowlist).
    assert "gmb_post_image_jobs" not in TABLE_DELETION_POLICY and "gmb_review_media" not in TABLE_DELETION_POLICY


def test_the_deletion_step_touches_exactly_the_stopped_and_deleted_tables():
    """Static guard on the purge code: the 'stop future actions' block and the fix cancellation name only
    STOPPED (or their CHILD_OF) tables, and every STOPPED table is named there (gmb_accounts is handled by the
    credential/identity steps on the ORM model); every DELETED table is deleted by step 5."""
    source = inspect.getsource(purge_module.AdminPurgeService)
    stop_block = source[source.index("# 4. Stop future actions"):source.index("# 5. Transient OAuth state only.")]
    stop_block += source[source.index("async def _cancel_open_fixes"):]
    named = set(re.findall(r'_t\("(\w+)"\)', stop_block))
    named |= set(re.findall(r'"(gmb_\w+_automation_consents)"', stop_block))
    stopped = {n for n, k in TABLE_DELETION_POLICY.items() if k == STOPPED}
    children = {n for n, k in TABLE_DELETION_POLICY.items() if isinstance(k, ChildOf)}
    assert named <= stopped | children, f"stop step touches unclassified tables: {sorted(named - stopped - children)}"
    assert stopped - {"gmb_accounts"} <= named, f"STOPPED but never stopped: {sorted(stopped - {'gmb_accounts'} - named)}"
    step5 = source[source.index("# 5. Transient OAuth state only."):source.index("# 6. Retention record")]
    for name, kind in TABLE_DELETION_POLICY.items():
        if kind == DELETED:
            assert f'_t("{name}")' in step5 and "delete(" in step5, name


@pytest.fixture()
def w(monkeypatch):
    owner, g = uuid.uuid4(), FixFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g)
    app.dependency_overrides[series_create_rate_limit] = lambda: None
    try:
        with TestClient(app) as client:
            yield {"client": client, "owner": owner, "loc": loc, "g": g, "redis": redis}
    finally:
        app.dependency_overrides.pop(series_create_rate_limit, None)
        uninstall()
        _cleanup(loc)


def test_deletion_cancels_open_fixes_retains_everything_and_blocks_access(w):
    c, owner, loc = w["client"], w["owner"], w["loc"]
    grant_plan(c, w["redis"], owner)
    proposed = create(c, owner, seed_action(c, owner, loc, "PRF_002"), source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
    approved = approve(c, owner, create(c, owner, seed_action(c, owner, loc, "PRF_003")).json()["data"]["fix"]).json()["data"]
    executing = approve(c, owner, create(c, owner, seed_action(c, owner, loc, "PRF_004")).json()["data"]["fix"]).json()["data"]
    set_fix(c, executing["id"], status="EXECUTING", claim_token=uuid.uuid4())
    applied = create(c, owner, seed_action(c, owner, loc, "PRF_005")).json()["data"]["fix"]
    set_fix(c, applied["id"], status="APPLIED")

    result = _purge(c, owner)

    assert result["future_actions_stopped"]["fixes_cancelled"] == 2
    for fid in (proposed["id"], approved["id"]):
        row = fix_row(c, fid)
        assert row.status == "CANCELLED" and row.failure_code == "ACCOUNT_DELETED"
        assert events(c, fid)[-1][1:] == ("CANCELLED", "SYSTEM", "ACCOUNT_DELETED")
    assert fix_row(c, executing["id"]).status == "EXECUTING"  # left to the worker
    assert fix_row(c, applied["id"]).status == "APPLIED"  # history untouched
    counts = result["retained"]["counts"]
    assert counts["gmb_audit_fixes"] == 4 and counts["gmb_audit_fix_events"] >= 8

    async def _count():
        async with database.session_scope() as s:
            return await s.scalar(select(func.count()).select_from(GmbAuditFix)
                                  .where(GmbAuditFix.gmb_location_id == uuid.UUID(loc)))

    assert run(c, _count) == 4  # nothing deleted

    # The deleted identity sees nothing (its account is detached) …
    h = _auth_header(owner)
    assert c.get(f"{API}/fixes/{applied['id']}", headers=h).status_code == 404
    assert c.get(f"{API}/locations/{loc}/fixes", headers=h).status_code == 404

    # … the worker fails the in-flight fix without any Google call (credentials are destroyed) …
    set_fix(c, executing["id"], status="APPROVED", claim_token=None)
    w["g"].fix_calls.clear()
    worker_pass(c, w["g"])
    assert fix_row(c, executing["id"]).failure_code == "account_deleted" and w["g"].fix_calls == []

    # … and a second purge is a no-op.
    again = _purge(c, owner)
    assert again["future_actions_stopped"]["fixes_cancelled"] == 0



def test_left_on_google_reports_description_fixes_truthfully_and_repeatably(w):
    """H1: the deletion report counts the business descriptions Sendlo wrote, or may have written, to Google. An
    UNKNOWN write is cancelled (work stopped) but stays `outcome_unknown` — never reported as resolved — and a
    repeated purge reports the same numbers."""
    c, owner, loc = w["client"], w["owner"], w["loc"]
    grant_plan(c, w["redis"], owner)

    def fix(check: str, **values) -> str:
        fid = create(c, owner, seed_action(c, owner, loc, check), source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]["id"]
        if values:
            set_fix(c, fid, **values)
        return fid

    started = datetime.now(timezone.utc)
    applied = fix("PRF_002", status="APPLIED", google_request_started_at=started)
    pending = fix("PRF_003", status="ACCEPTED_PENDING_GOOGLE", google_request_started_at=started)
    unknown = fix("PRF_004", status="UNKNOWN", google_request_started_at=started)
    in_flight = fix("PRF_005", status="EXECUTING", claim_token=uuid.uuid4(), google_request_started_at=started)
    reverted = fix("REL_001", status="REVERTED_BY_GOOGLE", google_request_started_at=started)
    stale = fix("REL_002", status="STALE", google_request_started_at=started)
    never_sent = fix("REL_003")  # PROPOSED: nothing reached Google

    result = _purge(c, owner)

    expected = {"applied": 1, "accepted_pending_google": 1, "outcome_unknown": 2}
    assert result["left_on_google"]["description_fixes"] == expected
    assert "never confirmed" in result["left_on_google"]["fixes_note"]
    assert fix_row(c, unknown).status == "CANCELLED"  # work stopped …
    assert events(c, unknown)[-1][0] == "UNKNOWN"  # … and the log still says it was UNKNOWN when stopped
    assert fix_row(c, never_sent).status == "CANCELLED"
    assert fix_row(c, stale).status == "CANCELLED"  # STALE is open work (P2); its text was not live, so not counted
    for fid, status in ((applied, "APPLIED"), (pending, "ACCEPTED_PENDING_GOOGLE"), (in_flight, "EXECUTING"),
                        (reverted, "REVERTED_BY_GOOGLE")):
        assert fix_row(c, fid).status == status  # history untouched

    assert _purge(c, owner)["left_on_google"]["description_fixes"] == expected  # repeatable



def test_description_and_services_fixes_are_counted_separately(w):
    """Audit AD-08: services fixes used to be counted as descriptions."""
    c, owner, loc = w["client"], w["owner"], w["loc"]
    grant_plan(c, w["redis"], owner)
    started = datetime.now(timezone.utc)

    def fix(check: str, kind: str, status: str) -> str:
        fid = create(c, owner, seed_action(c, owner, loc, check), source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]["id"]
        set_fix(c, fid, fix_kind=kind, status=status, google_request_started_at=started)
        return fid

    fix("PRF_002", FIX_KIND_DESCRIPTION, "APPLIED")
    fix("PRF_003", FIX_KIND_SERVICE_ITEMS, "APPLIED")
    fix("PRF_004", FIX_KIND_SERVICE_ITEMS, "APPLIED")
    fix("PRF_005", FIX_KIND_SERVICE_ITEMS, "ACCEPTED_PENDING_GOOGLE")
    fix("REL_001", FIX_KIND_SERVICE_ITEMS, "UNKNOWN")
    fix("REL_002", FIX_KIND_DESCRIPTION, "UNKNOWN")

    for _ in range(2):  # a retried step reports the same
        left = _purge(c, owner)["left_on_google"]
        assert left["description_fixes"] == {"applied": 1, "accepted_pending_google": 0, "outcome_unknown": 1}
        assert left["services_fixes"] == {"applied": 2, "accepted_pending_google": 1, "outcome_unknown": 1}
        assert "description_fixes_note" not in left


def test_a_pending_description_is_reconciled_after_deletion_without_google_and_stays_counted(w):
    """L-3 / L-1 (2026-11-24): an ACCEPTED_PENDING_GOOGLE fix is not cancelled by the deletion step (Google already
    accepted the write). The worker then reconciles it — with the credentials destroyed it can't read Google, so
    it ends FAILED `account_deleted` with NO Google call. The deletion report moves it from
    `accepted_pending_google` to `outcome_unknown`: the total never changes and it is never reported as not live."""
    c, owner, loc = w["client"], w["owner"], w["loc"]
    grant_plan(c, w["redis"], owner)
    fid = approve(c, owner, create(c, owner, seed_action(c, owner, loc, "PRF_003")).json()["data"]["fix"]).json()["data"]["id"]
    set_fix(c, fid, status="ACCEPTED_PENDING_GOOGLE", google_request_started_at=datetime.now(timezone.utc),
            next_attempt_at=datetime(2020, 1, 1, tzinfo=timezone.utc), claim_token=None)

    before = _purge(c, owner)["left_on_google"]["description_fixes"]
    assert before == {"applied": 0, "accepted_pending_google": 1, "outcome_unknown": 0}
    assert fix_row(c, fid).status == "ACCEPTED_PENDING_GOOGLE"  # not cancelled by the deletion step

    w["g"].fix_calls.clear()
    worker_pass(c, w["g"])  # the real reconcile path

    row = fix_row(c, fid)
    assert row.status == "FAILED" and row.failure_code == "account_deleted"
    assert w["g"].fix_calls == []  # no Google read or write with a deleted account
    assert events(c, fid)[-1][:2] == ("ACCEPTED_PENDING_GOOGLE", "FAILED")
    after = _purge(c, owner)["left_on_google"]["description_fixes"]
    assert after == {"applied": 0, "accepted_pending_google": 0, "outcome_unknown": 1}
    assert sum(after.values()) == sum(before.values())

def test_a_failed_google_revocation_leaves_everything_in_place_for_the_retry(w):
    """H1: a revocation Google doesn't confirm fails the step (the saga then blocks the identity deletion) and
    changes nothing locally — credentials, identity link and open fixes stay for the retry."""
    from sendlo_shared.exceptions import ExternalServiceException

    c, owner, loc = w["client"], w["owner"], w["loc"]
    grant_plan(c, w["redis"], owner)
    approved = approve(c, owner, create(c, owner, seed_action(c, owner, loc, "PRF_003")).json()["data"]["fix"]).json()["data"]

    class _RevokeFails:
        async def revoke_token_for_deletion(self, *, token: str) -> str:
            raise ExternalServiceException("Google token revocation failed (status=503)")

    async def _impl():
        async with database.session_scope() as session:
            await AdminPurgeService(session=session, google_client=_RevokeFails()).purge_user(owner)

    with pytest.raises(ExternalServiceException):
        run(c, _impl)

    assert fix_row(c, approved["id"]).status == "APPROVED"

    async def _account():
        from app.models.gmb_account import GmbAccount

        async with database.session_scope() as session:
            return await session.scalar(select(GmbAccount).where(GmbAccount.user_id == owner))

    account = run(c, _account)
    assert account.connected is True and account.refresh_token
    assert not account.google_user_id.startswith(purge_module.DETACHED_GOOGLE_USER_PREFIX)


def test_purge_of_a_user_without_any_gmb_account_is_a_clean_no_op(w):
    result = _purge(w["client"], uuid.uuid4())
    assert result["gmb_accounts_found"] == 0 and result["gmb_locations_found"] == 0
    assert result["google_token_revocation"] == {"revoked": 0, "already_invalid": 0, "no_token": 0}
    none = {"applied": 0, "accepted_pending_google": 0, "outcome_unknown": 0}
    assert result["left_on_google"]["description_fixes"] == result["left_on_google"]["services_fixes"] == none
    assert result["credentials_destroyed"] == 0

def test_a_new_registration_with_the_same_google_identity_inherits_no_fixes(monkeypatch):
    owner, g = uuid.uuid4(), FixFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g)
    new_user, new_loc = uuid.uuid4(), None
    try:
        with TestClient(app) as c:
            grant_plan(c, redis, owner)
            fix = create(c, owner, seed_action(c, owner, loc), source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
            _purge(c, owner)
        new_loc = _seed(new_user, g)  # the same Google identity connects again under a NEW Sendlo user
        with TestClient(app) as c:
            h = _auth_header(new_user)
            assert new_loc != loc  # a new account row and new locations, not the retained ones
            assert c.get(f"{API}/fixes/{fix['id']}", headers=h).status_code == 404
            assert c.get(f"{API}/locations/{loc}/fixes", headers=h).status_code == 404
            assert c.get(f"{API}/locations/{new_loc}/fixes", headers=h).json()["data"] == []
            assert c.get(f"{API}/fixes/{fix['id']}", headers=_auth_header(owner)).status_code == 404
    finally:
        uninstall()
        _cleanup(loc)
        if new_loc:
            _cleanup(new_loc)


# ======================================================================== audit M2: the two reclassified tables
def _series_create(client: TestClient, owner: uuid.UUID, loc: str, key: str):
    return client.post(f"/api/v1/gmb/locations/{loc}/post-series", json=SERIES_BODY,
                       headers=_auth_header(owner) | {"Idempotency-Key": key})


def _drop_series(client: TestClient, loc: str) -> None:
    """`gmb_post_series` has no ON DELETE CASCADE from locations (pre-existing), so remove series first."""
    async def _impl():
        async with database.session_scope() as s:
            lid = uuid.UUID(loc)
            await s.execute(delete(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.gmb_location_id == lid))
            await s.execute(delete(GmbPostSeries).where(GmbPostSeries.gmb_location_id == lid))

    run(client, _impl)


def _count(client: TestClient, model, **where) -> int:
    async def _impl():
        async with database.session_scope() as s:
            stmt = select(func.count()).select_from(model)
            for col, val in where.items():
                stmt = stmt.where(getattr(model, col) == val)
            return await s.scalar(stmt)

    return run(client, _impl)


def _add_photo_batch(client: TestClient, owner: uuid.UUID, loc: str) -> None:
    async def _impl():
        async with database.session_scope() as s:
            s.add(GmbLocationPhotoBatch(gmb_location_id=uuid.UUID(loc), created_by_user_id=owner, category="EXTERIOR",
                                        file_count=1))

    run(client, _impl)


def test_create_keys_and_photo_batches_are_retained_and_counted_and_a_new_identity_cannot_replay(w):
    c, owner, loc = w["client"], w["owner"], w["loc"]
    key = str(uuid.uuid4())
    try:
        first = _series_create(c, owner, loc, key)
        assert first.status_code == 200, first.text
        _add_photo_batch(c, owner, loc)

        result = _purge(c, owner)

        counts = result["retained"]["counts"]
        assert counts["gmb_post_series_create_keys"] == 1  # retained AND counted (audit M2)
        assert counts["gmb_location_photo_batches"] == 1
        assert _count(c, GmbPostSeriesCreateKey, gmb_location_id=uuid.UUID(loc)) == 1  # nothing deleted (D6)
        assert _count(c, GmbLocationPhotoBatch, gmb_location_id=uuid.UUID(loc)) == 1

        # A NEW identity with the same Idempotency-Key and the same body: no replay of the old response.
        newcomer = uuid.uuid4()
        replay = _series_create(c, newcomer, loc, key)
        assert replay.status_code == 404  # not their location: nothing is replayed or created
        assert _count(c, GmbPostSeries, gmb_location_id=uuid.UUID(loc)) == 1

        async def _lookup():
            async with database.session_scope() as s:
                return await GmbPostSeriesRepository(s).get_create_key(
                    user_id=newcomer, location_id=uuid.UUID(loc), key_hash=key_hash(key))

        assert run(c, _lookup) is None  # the record's scope includes the user: another identity can't match it
    finally:
        _drop_series(c, loc)


def test_series_and_location_deletion_cascade_their_children(w):
    c, owner, loc = w["client"], w["owner"], w["loc"]
    grant_plan(c, w["redis"], owner)
    try:
        assert _series_create(c, owner, loc, str(uuid.uuid4())).status_code == 200
        _add_photo_batch(c, owner, loc)
        fix = create(c, owner, seed_action(c, owner, loc), source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
        assert _count(c, GmbAuditFixEvent, fix_id=uuid.UUID(fix["id"])) >= 1

        # Series deletion cascades its create-key record (FK series_id ON DELETE CASCADE).
        _drop_series(c, loc)
        assert _count(c, GmbPostSeriesCreateKey, gmb_location_id=uuid.UUID(loc)) == 0

        # Location deletion cascades photo batches, fixes and (through the fix) fix events.
        async def _delete_location():
            async with database.session_scope() as s:
                await s.execute(delete(GmbLocation).where(GmbLocation.id == uuid.UUID(loc)))

        run(c, _delete_location)
        assert _count(c, GmbLocationPhotoBatch, gmb_location_id=uuid.UUID(loc)) == 0
        assert _count(c, GmbAuditFix, gmb_location_id=uuid.UUID(loc)) == 0
        assert _count(c, GmbAuditFixEvent, fix_id=uuid.UUID(fix["id"])) == 0
    finally:
        _drop_series(c, loc)
