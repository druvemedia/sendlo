"""GMB-AUTOFIX P3.7.2: per-location write concurrency — one write per location at a time, none onto a field whose
last write may still be in flight, superseded bases go STALE without a Google call, and a worker that lost its
execution never writes.

The race this closes (both kinds replace the WHOLE field, `serviceItems` / `profile.description`): fix A writes
field F and is left UNKNOWN (Google may still apply it) or ACCEPTED_PENDING_GOOGLE (Google is reviewing it, and may
keep showing the old value meanwhile). The location's one-EXECUTING index no longer covers A, so fix B for the same
field — approved against that same old value — was claimed, read the old value, and wrote "old value + B" over A.

The real worker pass, claim and executor against the throwaway local Postgres / Redis through the P2 fix harness,
with in-memory fake Google clients. Never real Google; no migration.
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_audit_fix import GmbAuditFix, GmbAuditFixEvent
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_audit_fix_repository import GmbAuditFixRepository
from app.schemas.service_fix import services_fix_dict
from app.services.fix.service_merge import services_fingerprint
from app.workers import gmb_fix_worker
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.redis import RedisClient
from tests.fix_test_utils import (
    API,
    FakeGate,
    _auth_header,
    _cleanup,
    _seed,
    approve,
    create,
    fix_row,
    grant_plan,
    run,
    seed_action,
    set_fix,
    set_fix_as_maintenance,
)
from tests.test_gmb_fix_reconcile_safety import _clone, _count_service_reads
from tests.test_gmb_services_fix_execution import (  # noqa: F401 - `w` is the shared P3.6 fixture
    BODY,
    BOTH,
    DENTIST,
    ONLY_P2,
    ORIGINAL,
    ORIGINAL_FP,
    ExecGoogle,
    _approved,
    _due,
    _events,
    _pass,
    w,
)

DESCRIPTION_A = "Skyra Dental is a dentist in Badlapur offering check-ups and cleaning."
DESCRIPTION_B = "Skyra Dental is a family dentist in Badlapur offering check-ups and fillings."
OTHER_BASE = "f" * 64


def _now() -> datetime:
    return datetime.now(timezone.utc)


# =========================================================================================== helpers
def _services(w, check_id: str, body: dict | None = None) -> dict:
    """A second (third, …) services fix for the fixture's location: its own Action Center item, approved."""
    action = seed_action(w["client"], w["owner"], w["loc"], check_id=check_id)
    created = w["client"].post(f"{API}/actions/{action}/services-fixes", json=body or BODY,
                               headers=_auth_header(w["owner"]))
    assert created.status_code == 201, created.text
    fix = created.json()["data"]["fix"]
    approved = w["client"].post(f"{API}/fixes/{fix['id']}/approve-services", headers=_auth_header(w["owner"]), json={
        "expected_version": fix["version"], "approved_fingerprint": fix["services"]["base_fingerprint"],
        "proposal_hash": fix["services"]["proposal_hash"], "consent": True})
    assert approved.status_code == 200, approved.text
    return approved.json()["data"]


def _description(w, check_id: str, text: str, *, owner=None, loc=None) -> dict:
    """An approved P2 description fix (owner-written text: no AI quota), due at once (P2 approval sets it due)."""
    owner, loc = owner or w["owner"], loc or w["loc"]
    action = seed_action(w["client"], owner, loc, check_id=check_id)
    fix = create(w["client"], owner, action, source="OWNER", text=text).json()["data"]["fix"]
    assert approve(w["client"], owner, fix).status_code == 200
    return fix


def _executor(session, w, settings=BOTH, google=None):
    return gmb_fix_worker.build_executor(session, settings, google=google or w["g"], redis=w["redis"],
                                         gate=FakeGate())


def _claim(w, settings=BOTH) -> list[str]:
    async def _impl():
        async with database.session_scope() as session:
            return await _executor(session, w, settings).claim_due()
    return [str(fix_id) for fix_id, _ in run(w["client"], _impl)]


def _claim_tokens(w, settings=BOTH) -> dict[str, uuid.UUID]:
    async def _impl():
        async with database.session_scope() as session:
            return await _executor(session, w, settings).claim_due()
    return {str(fix_id): token for fix_id, token in run(w["client"], _impl)}


def _review_hides_writes(w) -> None:
    """Google accepts each services write but, while reviewing it, keeps showing the OLD list with
    `hasPendingEdits` (the case `_apply_observation` already handles as ACCEPTED_PENDING_GOOGLE)."""
    g, original = w["g"], w["g"].patch_location_service_items
    g.on_write = "noop"

    async def patch(**kw):
        result = await original(**kw)
        if not kw["validate_only"]:
            g.services_metadata = {**g.services_metadata, "hasPendingEdits": True}
        return result

    g.patch_location_service_items = patch


def _description_review_hides_writes(w) -> None:
    g, original = w["g"], w["g"].patch_location_description
    g.apply_patch = False

    async def patch(**kw):
        result = await original(**kw)
        if not kw["validate_only"]:
            g.fix_profile["metadata"]["hasPendingEdits"] = True
        return result

    g.patch_location_description = patch


def _add_event(w, fix_id: str, from_status: str, to_status: str, code: str) -> None:
    async def _impl():
        async with database.session_scope() as session:
            await session.execute(insert(GmbAuditFixEvent).values(
                id=uuid.uuid4(), fix_id=uuid.UUID(fix_id), from_status=from_status, to_status=to_status,
                actor="SYSTEM", code=code))
    run(w["client"], _impl)


def _other(w, fix_id: str, **values) -> str:
    """A second fix row for the same location / field / base as `fix_id` (a copy: no action, no idempotency key),
    put directly into the state under test."""
    (other,) = _clone(w, fix_id, 1, **{"next_attempt_at": None, "claim_token": None, **values})
    return other


def _at(w, fix_id: str, when: datetime, **values) -> None:
    set_fix(w["client"], fix_id, next_attempt_at=when, **values)


def _assert_superseded(w, fix_id: str) -> None:
    row = fix_row(w["client"], fix_id)
    assert row.status == "STALE" and row.failure_code == "base_superseded"
    assert row.next_attempt_at is None and row.claim_token is None and row.google_request_started_at is None
    assert _events(w, fix_id)[-1] == ("STALE", "base_superseded")


@pytest.fixture()
def loc2():
    """A second owner's location (its own account) on a DIFFERENT Google profile, for cross-location cases. Seeded
    (and cleaned up) outside the test client's lifetime, like the shared fixture's own location — request it BEFORE
    `w`. The fake Google client reports the same location id to every account, so the row is pointed at another id:
    since M2.3 a fix carries its profile's resource key, and one Google profile on two rows is coordinated (see
    `test_gmb_fix_resource_key_persistence`)."""
    from tests.test_gmb_audit_api import _sql

    owner2, g2 = uuid.uuid4(), ExecGoogle()
    loc = _seed(owner2, g2)
    _sql(update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc))
         .values(google_location_resource=func.concat(GmbLocation.google_location_resource, "1")))
    try:
        yield {"owner": owner2, "loc": loc, "g": g2}
    finally:
        _cleanup(loc)


def _key_of(w, loc: str, settings=BOTH) -> str:
    """The resource key (current version) of a location row's own Google profile."""
    from app.services.fix.resource_key import ResourceKeyring

    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(GmbLocation.google_location_resource)
                                        .where(GmbLocation.id == uuid.UUID(loc)))
    return ResourceKeyring.from_settings(settings).current_key(run(w["client"], _impl)).digest


def _with_plan(w, loc2) -> dict:
    grant_plan(w["client"], w["redis"], loc2["owner"])
    return loc2


# =========================================================================================== 1. the reported race
def _first_write_unresolved(w, outcome: str) -> tuple[dict, dict, list]:
    """Fix A (SVC_003) is written against ORIGINAL and left `outcome` while Google still shows ORIGINAL; then fix B
    (SVC_004) is approved against that same list (its approval re-reads Google). Returns A, B and A's sent list."""
    a = _approved(w)
    if outcome == "ACCEPTED_PENDING_GOOGLE":
        _review_hides_writes(w)
    else:
        w["g"].on_write = "noop"
        w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))  # may still be applied later
    _pass(w)
    assert fix_row(w["client"], a["id"]).status == outcome
    assert w["g"].service_items == ORIGINAL  # Google still shows the old list ...
    sent = copy.deepcopy(w["g"].writes_of("write")[-1])
    b = _services(w, "SVC_004")  # ... so a second proposal is approved against that same old list
    return a, b, sent


def _assert_waiting(w, fix_id: str) -> None:
    """Queued exactly as approved: still APPROVED and due, never claimed, never STALE."""
    row = fix_row(w["client"], fix_id)
    assert row.status == "APPROVED" and row.next_attempt_at is not None
    assert row.attempt_count == 0 and row.claim_token is None and row.failure_code is None
    assert not {"EXECUTING", "STALE"} & {status for status, _ in _events(w, fix_id)}


@pytest.mark.parametrize("first_outcome", ["ACCEPTED_PENDING_GOOGLE", "UNKNOWN"])
def test_reported_race_a_second_same_field_write_waits_for_an_unresolved_one(w, first_outcome):
    a, b, _ = _first_write_unresolved(w, first_outcome)
    reads = _count_service_reads(w)
    w["g"].svc_calls.clear()

    for _ in range(3):
        _pass(w)

    assert w["g"].writes_of("write") == [], "a second full-list write reached Google over the unresolved first one"
    assert w["g"].writes_of("validate") == [] and reads == []  # B never even read Google
    _assert_waiting(w, b["id"])  # blocked, not prematurely STALE: A may yet prove not applied
    assert fix_row(w["client"], a["id"]).status == first_outcome


def test_case_a_the_waiting_fix_proceeds_once_the_unresolved_write_proves_not_applied(w):
    a, b, sent = _first_write_unresolved(w, "UNKNOWN")
    _pass(w)
    _assert_waiting(w, b["id"])
    # 24 h of read-only checks later Google still shows ORIGINAL: A's next reconciliation ends write_not_applied.
    set_fix(w["client"], a["id"], google_request_started_at=_now() - timedelta(hours=25),
            next_attempt_at=_now() - timedelta(seconds=1))
    w["g"].on_write = "apply"
    _pass(w)  # claims first (A still UNKNOWN: B waits), then reconciles A
    row = fix_row(w["client"], a["id"])
    assert row.status == "FAILED" and row.failure_code == "write_not_applied"
    _assert_waiting(w, b["id"])
    reads = _count_service_reads(w)
    w["g"].svc_calls.clear()

    _pass(w)

    row = fix_row(w["client"], b["id"])
    assert row.status == "APPLIED" and row.failure_code is None
    assert ("STALE", "base_superseded") not in _events(w, b["id"])
    # The normal executor workflow: fresh read, dry run, ONE write of the full list built from what Google shows,
    # read-back. (A and B carry the same change, so B's body equals what A once sent.)
    assert len(reads) == 2 and len(w["g"].writes_of("validate")) == 1
    assert w["g"].writes_of("write") == [sent]


@pytest.mark.parametrize("first_outcome", ["ACCEPTED_PENDING_GOOGLE", "UNKNOWN"])
def test_case_b_the_waiting_fix_goes_stale_once_the_unresolved_write_proves_applied(w, first_outcome):
    a, b, sent = _first_write_unresolved(w, first_outcome)
    _pass(w)
    _assert_waiting(w, b["id"])
    w["g"].service_items = copy.deepcopy(sent)  # Google finishes its review / applies the delayed write
    w["g"].services_metadata = {**w["g"].services_metadata, "hasPendingEdits": False}
    _due(w, a["id"])
    _pass(w)  # claims first (A still unresolved: B waits), then reconciles A
    assert fix_row(w["client"], a["id"]).status == "APPLIED"
    _assert_waiting(w, b["id"])
    reads = _count_service_reads(w)
    w["g"].svc_calls.clear()

    _pass(w)

    _assert_superseded(w, b["id"])
    assert reads == [] and w["g"].svc_calls == []  # B made no Google read or write
    assert w["g"].service_items == sent  # A's applied change stands
    shown = services_fix_dict(fix_row(w["client"], b["id"]))  # existing API shape, existing STALE lifecycle
    assert shown["status"] == "STALE" and shown["execution"]["failure_code"] == "base_superseded"
    assert shown["execution"]["sent_to_google"] is False


def test_reported_race_for_two_p2_description_fixes(w):
    a = _description(w, "PRF_002", DESCRIPTION_A)
    _description_review_hides_writes(w)
    _pass(w, settings=ONLY_P2)
    assert fix_row(w["client"], a["id"]).status == "ACCEPTED_PENDING_GOOGLE"
    b = _description(w, "PRF_003", DESCRIPTION_B)  # Google still shows the old description
    w["g"].fix_calls.clear()

    for _ in range(3):
        _pass(w, settings=ONLY_P2)

    assert w["g"].patched_values == [DESCRIPTION_A], "a second description write replaced the pending one"
    assert w["g"].fix_calls == []
    _assert_waiting(w, b["id"])

    w["g"].set_description(DESCRIPTION_A, pending=False)  # Google finished its review: A is live
    _due(w, a["id"])
    _pass(w, settings=ONLY_P2)
    assert fix_row(w["client"], a["id"]).status == "APPLIED"
    w["g"].fix_calls.clear()
    _pass(w, settings=ONLY_P2)
    _assert_superseded(w, b["id"])
    assert w["g"].fix_calls == [] and w["g"].patched_values == [DESCRIPTION_A]


# =========================================================================================== 2-4. kinds and fields
def test_two_services_fixes_with_different_bases_wait_then_proceed(w):
    a = _approved(w)
    w["g"].on_write = "noop"
    w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))
    _pass(w)
    assert fix_row(w["client"], a["id"]).status == "UNKNOWN"
    w["g"].on_write = "apply"
    # The owner changed the list on Google meanwhile; B is proposed and approved against that newer list.
    w["g"].service_items = copy.deepcopy(ORIGINAL) + [{"structuredServiceItem": {"serviceTypeId": "job_type_id:x"}}]
    b = _services(w, "SVC_004", {**BODY, "base_fingerprint": services_fingerprint(w["g"].service_items)})
    reads = _count_service_reads(w)
    w["g"].svc_calls.clear()

    _pass(w)  # A is still unresolved: B is blocked, untouched and still due
    row = fix_row(w["client"], b["id"])
    assert row.status == "APPROVED" and row.next_attempt_at is not None and row.attempt_count == 0
    assert w["g"].svc_calls == [] and reads == []

    set_fix(w["client"], a["id"], status="FAILED", failure_code="write_not_applied", completed_at=_now(),
            next_attempt_at=None)  # A resolved: Google never kept it
    _pass(w)
    assert fix_row(w["client"], b["id"]).status == "APPLIED"
    assert len(w["g"].writes_of("write")) == 1


def test_a_description_fix_proceeds_while_a_services_write_is_unresolved(w):
    a = _approved(w)
    _review_hides_writes(w)
    _pass(w)
    assert fix_row(w["client"], a["id"]).status == "ACCEPTED_PENDING_GOOGLE"
    d = _description(w, "PRF_002", DESCRIPTION_A)
    _pass(w)
    assert fix_row(w["client"], d["id"]).status == "APPLIED" and w["g"].patched_values == [DESCRIPTION_A]
    assert fix_row(w["client"], a["id"]).status == "ACCEPTED_PENDING_GOOGLE"


def test_a_services_fix_proceeds_while_a_description_write_is_under_review(w):
    w["g"].pending_after_patch = True
    d = _description(w, "PRF_002", DESCRIPTION_A)
    _pass(w)
    assert fix_row(w["client"], d["id"]).status == "ACCEPTED_PENDING_GOOGLE"
    s = _approved(w)
    _pass(w)
    assert fix_row(w["client"], s["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 1


def test_any_executing_fix_blocks_every_other_field_of_the_location(w):
    s = _approved(w)
    _due(w, s["id"])
    d = _description(w, "PRF_002", DESCRIPTION_A)
    set_fix(w["client"], d["id"], status="EXECUTING", claim_token=uuid.uuid4(), claimed_at=_now())
    assert s["id"] not in _claim(w)
    assert fix_row(w["client"], s["id"]).status == "APPROVED"


# =========================================================================================== 5-6. concurrent workers
def test_two_workers_claiming_different_items_of_one_location_at_once_claim_one(w, monkeypatch):
    a, b = _approved(w), _services(w, "SVC_004")
    _at(w, a["id"], _now() - timedelta(minutes=2))
    _at(w, b["id"], _now() - timedelta(minutes=1))
    one_each = BOTH.model_copy(update={"gmb_fix_batch_size": 1})  # each worker takes a different candidate
    barrier, original, attempts = asyncio.Barrier(2), GmbAuditFixRepository.try_lock_location_for_claim, []

    async def lock(self, location_id):
        got = await original(self, location_id)
        attempts.append(got)
        await asyncio.wait_for(barrier.wait(), timeout=10)  # both workers are inside their claim transactions
        return got

    monkeypatch.setattr(GmbAuditFixRepository, "try_lock_location_for_claim", lock)

    async def two_workers():
        async def one():
            async with database.session_scope() as session:  # its own connection and transaction
                return await _executor(session, w, one_each).claim_due()
        return await asyncio.gather(one(), one())

    batches = run(w["client"], two_workers)
    claimed = [str(fix_id) for batch in batches for fix_id, _ in batch]
    assert sorted(attempts) == [False, True]  # one held the location; the other skipped it without waiting
    assert len(claimed) == 1 and claimed[0] in (a["id"], b["id"])
    loser = b["id"] if claimed[0] == a["id"] else a["id"]
    assert fix_row(w["client"], loser).status == "APPROVED"


def test_a_claim_never_waits_for_a_location_another_transaction_holds(loc2, w):
    loc2 = _with_plan(w, loc2)
    s = _approved(w)
    _due(w, s["id"])
    other = _description(w, "PRF_002", DESCRIPTION_A, owner=loc2["owner"], loc=loc2["loc"])

    async def scenario():
        held, release = asyncio.Event(), asyncio.Event()

        async def holder():  # e.g. a proposal's quota check holding the location row
            async with database.session_scope() as session:
                await GmbAuditFixRepository(session).lock_location(uuid.UUID(w["loc"]))
                held.set()
                await release.wait()

        task = asyncio.create_task(holder())
        await held.wait()
        try:
            async with database.session_scope() as session:
                return await asyncio.wait_for(_executor(session, w).claim_due(), timeout=10)
        finally:
            release.set()
            await task

    claimed = [str(fix_id) for fix_id, _ in run(w["client"], scenario)]
    assert claimed == [other["id"]]  # the free location was claimed; the held one skipped, not waited on
    assert fix_row(w["client"], s["id"]).status == "APPROVED"
    assert _claim(w) == [s["id"]]  # next pass, once released


def test_sequential_workers_in_independent_sessions_see_each_others_claims(w):
    a, b = _approved(w), _services(w, "SVC_004")
    _at(w, a["id"], _now() - timedelta(minutes=2))
    _at(w, b["id"], _now() - timedelta(minutes=1))
    one_each = BOTH.model_copy(update={"gmb_fix_batch_size": 1})
    assert _claim(w, one_each) == [a["id"]]
    assert _claim(w, one_each) == []  # B: blocked by A's committed EXECUTING claim, seen by the new transaction
    assert fix_row(w["client"], b["id"]).status == "APPROVED"


@pytest.mark.parametrize("a_became", ["UNKNOWN", "APPLIED"])
def test_the_decision_is_remade_under_the_location_lock(w, monkeypatch, a_became):
    """Another worker's fix of the same field and base changed state after this claim selected its candidate (when
    nothing blocked it yet) but before this claim held the location lock: both checks under the lock must see it —
    still unresolved (UNKNOWN): wait; applied: STALE."""
    a, b = _approved(w), _services(w, "SVC_004")
    _at(w, a["id"], _now() + timedelta(hours=1))  # A is not a candidate of this claim
    _at(w, b["id"], _now() - timedelta(minutes=1))
    original, fired = GmbAuditFixRepository.try_lock_location_for_claim, []
    values = dict(status=a_became, google_request_started_at=_now(), next_attempt_at=_now() + timedelta(hours=1))
    if a_became == "APPLIED":
        values.update(next_attempt_at=None, completed_at=_now(), applied_at=_now())

    async def lock(self, location_id):
        if not fired:
            fired.append(True)
            async with database.session_scope() as other:  # A's worker, meanwhile, in its own transaction
                await other.execute(update(GmbAuditFix).where(GmbAuditFix.id == uuid.UUID(a["id"])).values(**values))
        return await original(self, location_id)

    monkeypatch.setattr(GmbAuditFixRepository, "try_lock_location_for_claim", lock)
    assert _claim(w) == [] and fired
    if a_became == "APPLIED":
        _assert_superseded(w, b["id"])
    else:
        _assert_waiting(w, b["id"])


def test_the_claim_lock_is_a_non_blocking_no_key_update_on_the_location_row(w):
    s = _approved(w)
    _due(w, s["id"])
    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    sa_event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
    try:
        assert _claim(w) == [s["id"]]
    finally:
        sa_event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
    locks = [st for st in statements if "gmb_locations" in st and "FOR NO KEY UPDATE SKIP LOCKED" in st]
    assert len(locks) == 1
    assert not any("gmb_locations" in st and "FOR UPDATE" in st and "NO KEY" not in st for st in statements)


# =========================================================================================== 7. lock release
def test_a_rolled_back_claim_releases_everything(w):
    s = _approved(w)
    _due(w, s["id"])

    async def claim_then_die():
        try:
            async with database.session_scope() as session:
                assert await _executor(session, w).claim_due()
                raise RuntimeError("worker died before committing its claim")
        except RuntimeError:
            return True

    assert run(w["client"], claim_then_die) is True
    row = fix_row(w["client"], s["id"])
    assert row.status == "APPROVED" and row.claim_token is None and row.attempt_count == 0
    assert ("EXECUTING", "claimed") not in _events(w, s["id"])
    assert _claim(w) == [s["id"]]  # the location lock went with the rollback


def test_success_releases_the_field_for_a_proposal_on_the_new_list(w):
    a = _approved(w)
    _pass(w)
    assert fix_row(w["client"], a["id"]).status == "APPLIED"
    b = _services(w, "SVC_004", {
        "base_fingerprint": services_fingerprint(w["g"].service_items), "catalogue": [], "fills": [],
        "custom": [{"display_name": "Teeth whitening", "category": DENTIST, "category_confirmed": True,
                    "description": {"mode": "OWNER", "text": "Professional whitening for brighter teeth."}}]})
    _pass(w)
    assert fix_row(w["client"], b["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 2


@pytest.mark.parametrize("rejected", ["validate", "write"])
def test_a_definitive_failure_releases_the_field_and_never_supersedes(w, rejected):
    from app.services.google_client import GoogleInvalidRequestError

    a, b = _approved(w), _services(w, "SVC_004")  # same base
    _at(w, b["id"], _now() + timedelta(hours=1))  # A first
    w["g"].svc_errors[rejected].append(
        GoogleInvalidRequestError("bad", status_code=400, google_status="INVALID_ARGUMENT"))
    _pass(w)
    row = fix_row(w["client"], a["id"])
    assert row.status == "FAILED"
    assert (row.google_request_started_at is not None) is (rejected == "write")  # a sent-and-rejected write
    _due(w, b["id"])
    _pass(w)
    assert fix_row(w["client"], b["id"]).status == "APPLIED"  # not STALE: Google never kept A
    assert len(w["g"].writes_of("write")) == (2 if rejected == "write" else 1)


# =========================================================================================== 8. crashes and leases
@pytest.mark.parametrize("same_base", [True, False])
def test_a_worker_that_died_after_its_write_started_keeps_the_field(w, same_base):
    a, b = _approved(w), _services(w, "SVC_004")
    _due(w, a["id"], status="EXECUTING", claim_token=uuid.uuid4(), claimed_at=_now() - timedelta(hours=2),
         google_request_started_at=_now() - timedelta(hours=2))
    _due(w, b["id"], **({} if same_base else {"before_hash": OTHER_BASE}))
    w["g"].svc_calls.clear()
    _pass(w)  # sweep: A -> UNKNOWN (lease_expired) — its write may be on Google
    assert fix_row(w["client"], a["id"]).status == "UNKNOWN"
    _assert_waiting(w, b["id"])  # same base or not: waits for A to resolve, never STALE yet
    assert w["g"].writes_of("write") == []


def test_a_worker_that_died_before_writing_releases_the_location(w):
    a, b = _approved(w), _services(w, "SVC_004")
    _due(w, a["id"], status="EXECUTING", claim_token=uuid.uuid4(), claimed_at=_now() - timedelta(hours=2))
    _due(w, b["id"])
    _pass(w)  # sweep: A -> APPROVED; one of A / B is claimed and applied; the other is blocked meanwhile
    _pass(w)  # ... and is then superseded by the applied one (same base)
    statuses = sorted(fix_row(w["client"], f).status for f in (a["id"], b["id"]))
    assert statuses == ["APPLIED", "STALE"] and len(w["g"].writes_of("write")) == 1


# =========================================================================================== 9. reconciliation
def test_reconciliation_runs_while_another_fix_of_the_location_executes(w):
    a = _approved(w)
    w["g"].on_write = "apply_then_fail"  # Google applied it; the answer never arrived
    w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))
    _pass(w)
    assert fix_row(w["client"], a["id"]).status == "UNKNOWN"
    d = _description(w, "PRF_002", DESCRIPTION_A)
    set_fix(w["client"], d["id"], status="EXECUTING", claim_token=uuid.uuid4(), claimed_at=_now())
    _due(w, a["id"])
    _pass(w)
    assert fix_row(w["client"], a["id"]).status == "APPLIED"  # read-only, not blocked by the EXECUTING fix
    assert fix_row(w["client"], d["id"]).status == "EXECUTING" and len(w["g"].writes_of("write")) == 1


# =========================================================================================== 10. other locations
def test_different_locations_execute_at_the_same_time(loc2, w):
    loc2 = _with_plan(w, loc2)
    mine = _description(w, "PRF_002", DESCRIPTION_A)
    theirs = _description(w, "PRF_002", DESCRIPTION_A, owner=loc2["owner"], loc=loc2["loc"])
    tokens = _claim_tokens(w)
    assert set(tokens) == {mine["id"], theirs["id"]}  # both EXECUTING at once
    run(w["client"], lambda: w["redis"].client.delete(f"ratelimit:gmb-fix-edits:{loc2['loc']}"))

    async def both():
        async def one(fix_id, google):
            async with database.session_scope() as session:
                return await _executor(session, w, google=google).execute(uuid.UUID(fix_id), tokens[fix_id])
        return await asyncio.gather(one(mine["id"], w["g"]), one(theirs["id"], loc2["g"]))

    assert run(w["client"], both) == ["APPLIED", "APPLIED"]
    assert w["g"].patched_values == [DESCRIPTION_A] and loc2["g"].patched_values == [DESCRIPTION_A]


def test_a_superseding_fix_on_another_location_never_makes_a_fix_stale(loc2, w):
    s = _approved(w)
    _due(w, s["id"])
    other = _other(w, s["id"], status="APPLIED", google_request_started_at=_now(), completed_at=_now())
    # M2.4: a fix of another location row matches when it is the same Google PROFILE (same stored key), so the copy
    # gets the key of loc2's own (different) profile, as a real fix of that location would.
    set_fix(w["client"], other, gmb_location_id=uuid.UUID(loc2["loc"]), user_id=loc2["owner"],
            resource_key=_key_of(w, loc2["loc"]))
    assert _claim(w) == [s["id"]]


# =========================================================================================== 11. batch capacity
def test_blocked_candidates_take_no_batch_slot_and_starve_nothing(loc2, w):
    loc2 = _with_plan(w, loc2)
    b = _approved(w)
    _at(w, b["id"], _now() - timedelta(hours=1), before_hash=OTHER_BASE)
    _other(w, b["id"], status="UNKNOWN", before_hash=ORIGINAL_FP, google_request_started_at=_now(),
           next_attempt_at=_now() + timedelta(days=1))  # the unresolved write that blocks the field
    _clone(w, b["id"], 5)  # five more blocked services candidates, all due before anything else
    d = _description(w, "PRF_002", DESCRIPTION_A)  # same location, other field
    e = _description(w, "PRF_002", DESCRIPTION_A, owner=loc2["owner"], loc=loc2["loc"])  # other location
    two = BOTH.model_copy(update={"gmb_fix_batch_size": 2})
    assert sorted(_claim(w, two)) == sorted([d["id"], e["id"]])
    assert fix_row(w["client"], b["id"]).status == "APPROVED"


# =========================================================================================== 12-13. superseded base
_LATER = timedelta(minutes=5)


@pytest.mark.parametrize("status", ["UNKNOWN", "ACCEPTED_PENDING_GOOGLE", "EXECUTING"])
def test_a_same_base_write_still_in_flight_blocks_and_never_stales(w, status):
    s = _approved(w)
    _due(w, s["id"])
    _other(w, s["id"], status=status, google_request_started_at=fix_row(w["client"], s["id"]).approved_at,
           **({"claim_token": uuid.uuid4(), "claimed_at": _now()} if status == "EXECUTING" else {}))
    reads = _count_service_reads(w)
    assert _claim(w) == []
    _assert_waiting(w, s["id"])
    assert reads == [] and w["g"].svc_calls == []


@pytest.mark.parametrize("status,extra,event_from,w5", [
    ("APPLIED", {"completed_at": "later"}, None, None),
    ("FAILED", {"failure_code": "readback_mismatch", "completed_at": "later"}, None, None),
    ("FAILED", {"failure_code": "pending_review_timeout", "completed_at": "later"}, None, "unknown"),
    ("FAILED", {"failure_code": "outcome_unverifiable_content_expired", "completed_at": "later"}, None, "unknown"),
    ("FAILED", {"failure_code": "account_disconnected", "completed_at": "later"}, "UNKNOWN", "unknown"),
    ("FAILED", {"failure_code": "google_auth_failed", "completed_at": "later"}, "ACCEPTED_PENDING_GOOGLE", "pending"),
])
def test_a_base_a_resolved_potentially_applied_fix_replaced_goes_stale_without_google(w, status, extra,
                                                                                      event_from, w5):
    s = _approved(w)
    _due(w, s["id"])
    approved_at = fix_row(w["client"], s["id"]).approved_at
    extra = {k: (approved_at + _LATER if v == "later" else v) for k, v in extra.items()}
    other = _other(w, s["id"], status=status, google_request_started_at=approved_at, **extra)
    if event_from:
        _add_event(w, other, event_from, "FAILED", extra["failure_code"])
    reads = _count_service_reads(w)
    if w5:
        # M2.4: a write that can no longer be reconciled (W5) first BLOCKS the field until its gate opens
        # (unknown-origin: marker + 24 h; pending-origin: its recorded deadline) ...
        assert _claim(w) == []
        _assert_waiting(w, s["id"])
        aged = ({"google_request_started_at": _now() - timedelta(hours=25)} if w5 == "unknown"
                else {"pending_recheck_until": _now() - timedelta(seconds=1)})
        set_fix_as_maintenance(w["client"], other, **aged)  # M2.5: a W5 fix ages only by privileged maintenance
    # ... and stays "may be applied": a base it replaced goes STALE once nothing blocks.
    assert _claim(w) == []
    _assert_superseded(w, s["id"])
    assert reads == [] and w["g"].svc_calls == []


@pytest.mark.parametrize("case", [
    "different_base", "different_field", "applied_without_a_write", "applied_before_the_base_was_seen",
    "write_not_applied", "attempts_exhausted_after_unknown", "rejected_write", "reverted_by_google",
    "stale_after_write", "unresolved_but_different_base",
])
def test_no_false_stale(w, case):
    s = _approved(w)
    _due(w, s["id"])
    approved_at = fix_row(w["client"], s["id"]).approved_at
    sent, later = approved_at - timedelta(minutes=1), approved_at + _LATER
    values = {
        "different_base": dict(status="APPLIED", before_hash=OTHER_BASE, google_request_started_at=sent,
                               completed_at=later),
        "different_field": dict(status="APPLIED", update_mask="profile.description", google_request_started_at=sent,
                                completed_at=later),  # the same hash value, but another field
        "applied_without_a_write": dict(status="APPLIED", google_request_started_at=None, completed_at=later),
        "applied_before_the_base_was_seen": dict(status="APPLIED", google_request_started_at=sent - timedelta(days=1),
                                                 completed_at=approved_at - timedelta(seconds=1)),
        "write_not_applied": dict(status="FAILED", failure_code="write_not_applied", google_request_started_at=sent,
                                  completed_at=later),
        "attempts_exhausted_after_unknown": dict(status="FAILED", failure_code="attempts_exhausted",
                                                 google_request_started_at=sent, completed_at=later),
        "rejected_write": dict(status="FAILED", failure_code="google_rejected", google_request_started_at=sent,
                               completed_at=later),
        "reverted_by_google": dict(status="REVERTED_BY_GOOGLE", google_request_started_at=sent, completed_at=later),
        "stale_after_write": dict(status="STALE", failure_code="google_value_changed",
                                  google_request_started_at=sent),
        "unresolved_but_different_base": dict(status="UNKNOWN", before_hash=OTHER_BASE,
                                              google_request_started_at=sent),
    }[case]
    other = _other(w, s["id"], **values)
    if case == "attempts_exhausted_after_unknown":
        _add_event(w, other, "UNKNOWN", "FAILED", "readback_unchanged")
    if case == "rejected_write":
        _add_event(w, other, "EXECUTING", "FAILED", "google_rejected")
    claimed = _claim(w)
    row = fix_row(w["client"], s["id"])
    assert row.status != "STALE" and row.failure_code is None
    if case == "unresolved_but_different_base":
        assert claimed == [] and row.status == "APPROVED"  # blocked (same field, unresolved) — waits
    else:
        assert claimed == [s["id"]] and row.status == "EXECUTING"


def test_the_base_was_last_seen_at_approval_for_services_and_at_proposal_for_descriptions(w):
    """A fix finished after the proposal but before the approval: a services approval re-read the same list from
    Google then (still valid); a P2 approval did not re-read, so its base may already be gone (STALE)."""
    s = _approved(w)
    _due(w, s["id"])
    approved_at = fix_row(w["client"], s["id"]).approved_at
    set_fix(w["client"], s["id"], created_at=approved_at - timedelta(minutes=10))  # proposed earlier
    between = approved_at - timedelta(minutes=5)
    _other(w, s["id"], status="APPLIED", google_request_started_at=between, completed_at=between)
    assert _claim(w) == [s["id"]]

    d = _description(w, "PRF_002", DESCRIPTION_A)
    drow = fix_row(w["client"], d["id"])
    _other(w, d["id"], status="APPLIED", google_request_started_at=drow.created_at,
           completed_at=drow.created_at + timedelta(seconds=1))
    set_fix(w["client"], s["id"], status="APPLIED", claim_token=None)  # free the location's EXECUTING slot
    assert _claim(w) == []
    _assert_superseded(w, d["id"])


def test_a_p2_description_fix_on_its_own_is_unchanged(w):
    d = _description(w, "PRF_002", DESCRIPTION_A)
    _pass(w, settings=ONLY_P2)
    row = fix_row(w["client"], d["id"])
    assert row.status == "APPLIED" and w["g"].patched_values == [DESCRIPTION_A]
    assert [e[0] for e in _events(w, d["id"])] == ["PROPOSED", "APPROVED", "EXECUTING", "APPLIED"]


# =========================================================================================== 14. pre-write re-check
def _execute_with(w, monkeypatch, fix_id: str, token: uuid.UUID, interfere, settings=BOTH):
    """Runs `execute` and, between the committed write-start marker and the re-lock of the row, lets `interfere`
    act from another transaction (the window a lease sweep or a re-claim could use)."""
    original, fired = AsyncSession.refresh, []

    async def refresh(self, instance, *args, **kwargs):
        if kwargs.get("with_for_update") and not fired:
            fired.append(True)
            await interfere(self)
        return await original(self, instance, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "refresh", refresh)

    async def _impl():
        async with database.session_scope() as session:
            executor = _executor(session, w, settings)
            session.info["executor"] = executor
            return await executor.execute(uuid.UUID(fix_id), token)

    outcome = run(w["client"], _impl)
    assert fired, "the window was never reached"
    return outcome


async def _lease_sweep(_session):
    async with database.session_scope() as other:
        await gmb_fix_worker.build_executor(other, BOTH, google=ExecGoogle(), gate=FakeGate(),
                                            redis=RedisClient(get_settings().redis_url)
                                            ).sweep(now=_now() + timedelta(hours=1))


def test_a_worker_whose_lease_was_recovered_meanwhile_never_writes(w, monkeypatch):
    s = _approved(w)
    _due(w, s["id"])
    (token,) = _claim_tokens(w).values()
    assert _execute_with(w, monkeypatch, s["id"], token, _lease_sweep) == "lost_claim"
    row = fix_row(w["client"], s["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None  # resolved by reading only
    assert ("UNKNOWN", "lease_expired") in _events(w, s["id"])
    assert w["g"].writes_of("write") == [] and len(w["g"].writes_of("validate")) == 1


def test_a_worker_whose_claim_was_replaced_never_writes(w, monkeypatch):
    s = _approved(w)
    _due(w, s["id"])
    (token,) = _claim_tokens(w).values()

    async def replace(_session):
        async with database.session_scope() as other:
            await other.execute(update(GmbAuditFix).where(GmbAuditFix.id == uuid.UUID(s["id"]))
                                .values(claim_token=uuid.uuid4()))

    assert _execute_with(w, monkeypatch, s["id"], token, replace) == "lost_claim"
    assert fix_row(w["client"], s["id"]).status == "EXECUTING"  # untouched: its owner's lease decides
    assert w["g"].writes_of("write") == []


def test_a_kind_disabled_before_the_write_requeues_without_writing(w, monkeypatch):
    s = _approved(w)
    _due(w, s["id"])
    (token,) = _claim_tokens(w).values()

    async def disable(session):
        session.info["executor"]._s = ONLY_P2  # GMB_SERVICES_FIX_ENABLED now off

    assert _execute_with(w, monkeypatch, s["id"], token, disable) == "APPROVED"
    row = fix_row(w["client"], s["id"])
    assert row.google_request_started_at is None and row.attempt_count == 0  # nothing was sent
    assert w["g"].writes_of("write") == []


def test_a_p2_worker_whose_lease_was_recovered_meanwhile_never_writes(w, monkeypatch):
    d = _description(w, "PRF_002", DESCRIPTION_A)
    (token,) = _claim_tokens(w, ONLY_P2).values()
    assert _execute_with(w, monkeypatch, d["id"], token, _lease_sweep, settings=ONLY_P2) == "lost_claim"
    assert w["g"].patched_values == [] and fix_row(w["client"], d["id"]).status == "UNKNOWN"
