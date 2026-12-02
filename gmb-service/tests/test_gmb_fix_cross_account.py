"""GMB-AUTOFIX M2.4: cross-account claim coordination and W5 (unreadable, unresolved write) safety.

One Google Business Profile can be reached through several `gmb_locations` rows — two Sendlo accounts (of two users,
or of one user), or a deleted account and its successor. Every claim rule is applied per Google PROFILE: matching
by stored resource key (under every retained secret version) or by location row, an advisory try-lock on the live
canonical resource, W5 blocking until its gate, then only a checked claim on the candidate's own fresh read.

The real worker pass, claim and executor against the disposable local Postgres (`gmbtest-m22-pg`) / Redis through the
P2/P3 fix harness, with in-memory fake Google clients. Concurrency cases use independent sessions (their own
connections and transactions) with explicit barriers. Never real Google; no migration.

The "twin" helper copies the fixture's Google account and location row into ANOTHER Sendlo account (a new user, or
the same user) — exactly what two connections of one Google profile look like: same `google_location_resource`,
different account and row.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.session import database
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_fix import GmbAuditFix
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_audit_fix_repository import GmbAuditFixRepository
from app.services.fix import executor as executor_module
from app.services.fix.resource_key import ResourceKeyring
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import (API, _auth_header, fix_row, grant_plan, run, seed_action, set_fix,
                                  set_fix_as_maintenance)
from tests.test_gmb_fix_account_deletion import _purge
from tests.test_gmb_fix_location_concurrency import (
    DESCRIPTION_A,
    _add_event,
    _assert_superseded,
    _assert_waiting,
    _claim,
    _claim_tokens,
    _description,
    _executor,
)
from tests.test_gmb_services_fix_execution import (  # noqa: F401 - `w` is the shared P3.6 fixture
    BODY,
    BOTH,
    ORIGINAL,
    _due,
    _events,
    _pass,
    w,
)

PROFILE = "locations/67890"  # what the fake Google client reports for every account
KINDS = ["P2", "P3"]
_MASK = {"P2": "profile.description", "P3": "serviceItems"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# =========================================================================================== helpers
async def _make_twin(source_loc: str, owner: uuid.UUID, resource: str | None) -> str:
    at, lt = GmbAccount.__table__, GmbLocation.__table__
    async with database.session_scope() as session:
        loc = dict((await session.execute(select(lt).where(lt.c.id == uuid.UUID(source_loc)))).mappings().one())
        account = dict((await session.execute(select(at).where(at.c.id == loc["gmb_account_id"]))).mappings().one())
        account_id, loc_id = uuid.uuid4(), uuid.uuid4()
        await session.execute(insert(at).values(**{**account, "id": account_id, "user_id": owner,
                                                   "google_user_id": f"google-twin-{uuid.uuid4().hex[:12]}"}))
        await session.execute(insert(lt).values(**{**loc, "id": loc_id, "gmb_account_id": account_id,
                                                   **({"google_location_resource": resource} if resource else {})}))
    return str(loc_id)


async def _drop_twin(loc: str) -> None:
    from tests.test_gmb_audit_api import remove_fix_rows_as_maintenance

    async with database.session_scope() as session:  # privileged, own transaction (M2.5 guards)
        await remove_fix_rows_as_maintenance(session, uuid.UUID(loc))
    async with database.session_scope() as session:
        row = await session.get(GmbLocation, uuid.UUID(loc))
        account_id = row.gmb_account_id if row else None
        await session.execute(delete(GmbAudit).where(GmbAudit.gmb_location_id == uuid.UUID(loc)))
        await session.execute(delete(GmbLocation).where(GmbLocation.id == uuid.UUID(loc)))
        if account_id:
            await session.execute(delete(GmbAccount).where(GmbAccount.id == account_id))


@pytest.fixture()
def twins(w):
    """Factory: another Sendlo account (of `owner`, default a NEW user) whose location row is the SAME Google profile
    as the fixture's (or `resource`, for a different one). Removed after the test, while the client still runs."""
    made: list[str] = []

    def make(owner: uuid.UUID | None = None, *, resource: str | None = None) -> dict:
        owner = owner or uuid.uuid4()
        loc = run(w["client"], lambda: _make_twin(w["loc"], owner, resource))
        made.append(loc)
        grant_plan(w["client"], w["redis"], owner)
        return {"owner": owner, "loc": loc}

    yield make
    for loc in made:
        run(w["client"], lambda loc=loc: _drop_twin(loc))


def _svc(w, owner, loc, check_id: str) -> dict:
    """An approved services fix of `loc` (made due: services approval alone schedules nothing)."""
    action = seed_action(w["client"], owner, loc, check_id=check_id)
    created = w["client"].post(f"{API}/actions/{action}/services-fixes", json=BODY, headers=_auth_header(owner))
    assert created.status_code == 201, created.text
    fix = created.json()["data"]["fix"]
    approved = w["client"].post(f"{API}/fixes/{fix['id']}/approve-services", headers=_auth_header(owner), json={
        "expected_version": fix["version"], "approved_fingerprint": fix["services"]["base_fingerprint"],
        "proposal_hash": fix["services"]["proposal_hash"], "consent": True})
    assert approved.status_code == 200, approved.text
    _due(w, fix["id"])
    return approved.json()["data"]


def _fix(w, kind: str, owner, loc, n: int = 1) -> dict:
    """An approved, due fix of `kind` for `loc`; `n` picks a distinct Action Center item."""
    if kind == "P2":
        fix = _description(w, f"PRF_00{n + 1}", DESCRIPTION_A, owner=owner, loc=loc)
        _due(w, fix["id"])
        return fix
    return _svc(w, owner, loc, ("SVC_004", "SVC_008", "SVC_009")[n - 1])  # SVC_003 is the fixture's own item


def _mine(w, kind: str, n: int = 1) -> dict:
    return _fix(w, kind, w["owner"], w["loc"], n)


def _as(w, fix_id: str, status: str, *, marker: datetime | None = None, came_from: str | None = None, **values):
    """Put a fix straight into `status` with its write marker (and, optionally, the event that led there)."""
    set_fix(w["client"], fix_id, status=status, google_request_started_at=marker or _now(),
            next_attempt_at=values.pop("next_attempt_at", None), claim_token=values.pop("claim_token", None),
            **values)
    if came_from:
        _add_event(w, fix_id, came_from, status, values.get("failure_code"))


def _reset_calls(w) -> None:
    w["g"].fix_calls.clear()
    w["g"].svc_calls.clear()


def _writes(w) -> list:
    return [k for k, _ in w["g"].fix_calls if k in ("validate", "patch")] + [k for k, _ in w["g"].svc_calls]


def _settings(secrets_value: str, current: str, base=BOTH):
    return base.model_copy(update={"gmb_fix_resource_key_secrets": SecretStr(secrets_value),
                                   "gmb_fix_resource_key_current": current})


_V1 = BOTH.gmb_fix_resource_key_secrets.get_secret_value()
_V2 = f"v2:{secrets.token_urlsafe(32)}"
ROTATED = _settings(f"{_V1},{_V2}", "v2")  # v1 retained (accepted), v2 current
V2_ONLY = _settings(_V2, "v2")  # v1 no longer loaded: stored v1 keys can't be matched


def _rekey(w, fix_id: str, settings) -> None:
    """Give a fix its profile's key under `settings`' CURRENT version (a proposal made after a rotation)."""
    key = ResourceKeyring.from_settings(settings).current_key(PROFILE)
    set_fix(w["client"], fix_id, resource_key=key.digest, resource_key_version=int(key.version[1:]))


def _pass_all(w, settings=BOTH, *locs) -> int:
    for loc in locs:
        run(w["client"], lambda loc=loc: w["redis"].client.delete(f"ratelimit:gmb-fix-edits:{loc}"))
    return _pass(w, settings=settings)


def _pending_on_google(w, kind: str, pending: bool) -> None:
    if kind == "P2":
        w["g"].fix_profile["metadata"]["hasPendingEdits"] = pending
    else:
        w["g"].services_metadata = {**w["g"].services_metadata, "hasPendingEdits": pending}


def _mutate_reads(w, kind: str, mutate) -> None:
    """Every read of the kind's field returns `mutate(raw)` instead (for ambiguous answers)."""
    name = "get_location_profile" if kind == "P2" else "get_location_services"
    original = getattr(w["g"], name)

    async def read(**kw):
        return mutate(copy.deepcopy(await original(**kw)))

    setattr(w["g"], name, read)


def _requeued_by_checked_claim(w, fix_id: str, code: str) -> None:
    row = fix_row(w["client"], fix_id)
    assert row.status == "APPROVED" and row.attempt_count == 0 and row.claim_token is None
    assert row.google_request_started_at is None and row.failure_code is None
    assert row.next_attempt_at is not None and row.next_attempt_at > _now()
    assert _events(w, fix_id)[-1] == ("APPROVED", code)


def _deleted_unknown(w, twins, kind: str, *, b_before_deletion: bool = False, marker: datetime | None = None):
    """The other account's fix A (same profile, same field) was written and left UNKNOWN; then that account was
    DELETED (A -> CANCELLED ACCOUNT_DELETED from UNKNOWN: unknown-origin W5). Returns (A, B): B is ours."""
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"])
    _as(w, a["id"], "UNKNOWN", marker=marker or _now(), came_from="EXECUTING")
    b = _mine(w, kind, 2) if b_before_deletion else None
    _purge(w["client"], other["owner"])
    row = fix_row(w["client"], a["id"])
    assert row.status == "CANCELLED" and row.failure_code == "ACCOUNT_DELETED"
    assert ("CANCELLED", "ACCOUNT_DELETED") in _events(w, a["id"])
    return a, (b or _mine(w, kind, 2))


def _open_gate(w, fix_id: str, *, days: float = 1.05) -> None:
    """Simulates the W5 fix's age (its write marker moves into the past) — privileged: see `set_fix_as_maintenance`."""
    set_fix_as_maintenance(w["client"], fix_id, google_request_started_at=_now() - timedelta(days=days))


# =========================================================================================== A / S / M. simultaneous claims
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("case", ["two_users", "same_user", "rotated_keys"])
def test_a_simultaneous_claims_of_one_profile_from_two_accounts_execute_one(w, twins, monkeypatch, kind, case):
    """Two workers, each in its own session, each claiming the fix of a different Sendlo account for the SAME Google
    profile at the same moment. With `rotated_keys` the two stored keys differ (v1 / v2), so the unique index can't
    help: only the resource lock decides."""
    other = twins(w["owner"] if case == "same_user" else None)
    a, b = _mine(w, kind), _fix(w, kind, other["owner"], other["loc"])
    settings = ROTATED if case == "rotated_keys" else BOTH
    if case == "rotated_keys":
        _rekey(w, b["id"], ROTATED)
        assert fix_row(w["client"], a["id"]).resource_key != fix_row(w["client"], b["id"]).resource_key
    set_fix(w["client"], a["id"], next_attempt_at=_now() - timedelta(minutes=2))
    set_fix(w["client"], b["id"], next_attempt_at=_now() - timedelta(minutes=1))
    one_each = settings.model_copy(update={"gmb_fix_batch_size": 1})
    barrier, original, attempts = asyncio.Barrier(2), GmbAuditFixRepository.try_lock_resource_for_claim, []

    async def lock(self, canonical):
        got = await original(self, canonical)
        attempts.append((canonical, got))
        await asyncio.wait_for(barrier.wait(), timeout=10)  # both are inside their claim transactions now
        return got

    monkeypatch.setattr(GmbAuditFixRepository, "try_lock_resource_for_claim", lock)

    async def two_workers():
        async def one():
            async with database.session_scope() as session:
                return await _executor(session, w, one_each).claim_due()
        return await asyncio.gather(one(), one())

    claimed = [str(fix_id) for batch in run(w["client"], two_workers) for fix_id, _ in batch]
    assert sorted(got for _, got in attempts) == [False, True] and {c for c, _ in attempts} == {PROFILE}
    assert len(claimed) == 1 and claimed[0] in (a["id"], b["id"])
    loser = b["id"] if claimed[0] == a["id"] else a["id"]
    assert fix_row(w["client"], loser).status == "APPROVED" and fix_row(w["client"], loser).attempt_count == 0
    monkeypatch.setattr(GmbAuditFixRepository, "try_lock_resource_for_claim", original)
    assert _claim(w, settings) == []  # the winner's committed EXECUTING claim now holds the profile


# =========================================================================================== B / C. unresolved writes
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("status", ["UNKNOWN", "ACCEPTED_PENDING_GOOGLE", "EXECUTING"])
def test_bc_another_accounts_unresolved_write_of_the_field_holds_the_profile(w, twins, kind, status):
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"])
    extra = {"claim_token": uuid.uuid4(), "claimed_at": _now()} if status == "EXECUTING" else {}
    if status == "ACCEPTED_PENDING_GOOGLE":
        extra["pending_recheck_until"] = _now() + timedelta(days=30)
    _as(w, a["id"], status, next_attempt_at=_now() + timedelta(days=1), **extra)
    b = _mine(w, kind, 2)
    _reset_calls(w)
    for _ in range(2):
        _pass_all(w, BOTH, other["loc"])
    _assert_waiting(w, b["id"])
    assert _writes(w) == [] and w["g"].fix_calls == [] and w["g"].svc_calls == []  # B never even read Google
    assert fix_row(w["client"], a["id"]).status == status


# =========================================================================================== D. different profiles
def test_d_different_profiles_execute_at_the_same_time(w, twins):
    other = twins(resource="accounts/12345/locations/67891")  # another Google profile
    mine, theirs = _mine(w, "P2"), _fix(w, "P2", other["owner"], other["loc"])
    assert fix_row(w["client"], mine["id"]).resource_key != fix_row(w["client"], theirs["id"]).resource_key
    tokens = _claim_tokens(w)
    assert set(tokens) == {mine["id"], theirs["id"]}  # both EXECUTING at once
    run(w["client"], lambda: w["redis"].client.delete(f"ratelimit:gmb-fix-edits:{other['loc']}"))

    async def both():
        async def one(fix_id):
            async with database.session_scope() as session:
                return await _executor(session, w).execute(uuid.UUID(fix_id), tokens[fix_id])
        return await asyncio.gather(one(mine["id"]), one(theirs["id"]))

    assert sorted(run(w["client"], both)) == ["APPLIED", "APPLIED"]


# =========================================================================================== E. different fields
def test_e_another_field_proceeds_once_nothing_executes_on_the_profile(w, twins):
    other = twins()
    a = _fix(w, "P3", other["owner"], other["loc"])  # services, other account
    b = _mine(w, "P2")  # description, ours
    _as(w, a["id"], "EXECUTING", claim_token=uuid.uuid4(), claimed_at=_now())
    assert b["id"] not in _claim(w)  # an EXECUTING fix holds EVERY field of the profile, across accounts
    _assert_waiting(w, b["id"])
    _as(w, a["id"], "ACCEPTED_PENDING_GOOGLE", pending_recheck_until=_now() + timedelta(days=30),
        next_attempt_at=_now() + timedelta(days=1))
    _pass_all(w, BOTH, other["loc"])  # a same-field-only blocker: the description goes ahead
    assert fix_row(w["client"], b["id"]).status == "APPLIED" and w["g"].patched_values == [DESCRIPTION_A]


# =========================================================================================== F / G. resolved outcomes
@pytest.mark.parametrize("kind", KINDS)
def test_f_a_confirmed_non_application_releases_the_profile(w, twins, kind):
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"])
    _as(w, a["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))
    b = _mine(w, kind, 2)
    assert _claim(w) == []
    _as(w, a["id"], "FAILED", failure_code="write_not_applied", completed_at=_now(), came_from="UNKNOWN")
    assert _claim(w) == [b["id"]]
    assert ("STALE", "base_superseded") not in _events(w, b["id"])


@pytest.mark.parametrize("kind", KINDS)
def test_g_a_confirmed_application_supersedes_an_older_base_on_another_account(w, twins, kind):
    other = twins()
    b = _mine(w, kind)
    a = _fix(w, kind, other["owner"], other["loc"], 2)
    assert fix_row(w["client"], a["id"]).before_hash == fix_row(w["client"], b["id"]).before_hash
    _as(w, a["id"], "APPLIED", completed_at=_now() + timedelta(minutes=5), applied_at=_now())
    _reset_calls(w)
    assert _claim(w) == []
    _assert_superseded(w, b["id"])
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []


@pytest.mark.parametrize("kind", KINDS)
def test_g_an_application_settled_before_the_base_was_seen_never_supersedes(w, twins, kind):
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"], 2)
    _as(w, a["id"], "APPLIED", marker=_now() - timedelta(days=2), completed_at=_now() - timedelta(days=2))
    b = _mine(w, kind)
    assert _claim(w) == [b["id"]]


# =========================================================================================== H. deleted account, UNKNOWN
@pytest.mark.parametrize("kind", KINDS)
def test_h_a_deleted_accounts_unknown_write_blocks_until_its_gate_then_a_checked_claim_writes(w, twins, kind):
    a, b = _deleted_unknown(w, twins, kind)
    _reset_calls(w)
    for _ in range(2):
        _pass(w)
    _assert_waiting(w, b["id"])  # unknown-origin W5, gate = marker + 24 h: B waits, reads nothing
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []
    _open_gate(w, a["id"])
    _pass(w)  # B saw its base AFTER A became unreadable: checked claim, own fresh read: base, no pending edits
    row = fix_row(w["client"], b["id"])
    assert row.status == "APPLIED" and len([k for k in _writes(w) if k in ("patch", "write")]) == 1
    assert fix_row(w["client"], a["id"]).status == "CANCELLED"  # nothing about A changed


@pytest.mark.parametrize("kind", KINDS)
def test_h_a_base_seen_before_the_deletion_goes_stale_after_the_gate(w, twins, kind):
    a, b = _deleted_unknown(w, twins, kind, b_before_deletion=True)
    assert _claim(w) == []
    _assert_waiting(w, b["id"])  # before the gate: blocked, never STALE yet (blockers first)
    _open_gate(w, a["id"])
    _reset_calls(w)
    assert _claim(w) == []
    _assert_superseded(w, b["id"])  # A may be on Google, and B's base predates it: never written
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []


# =========================================================================================== I. deleted account, pending
def _deleted_pending(w, twins, kind: str, *, deadline: datetime | None):
    """A (other account) was under Google review; its account was deleted; its next reconciliation could no longer
    read (FAILED account_deleted from ACCEPTED_PENDING_GOOGLE: pending-origin W5)."""
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"])
    _as(w, a["id"], "ACCEPTED_PENDING_GOOGLE", marker=_now() - timedelta(days=40), came_from="EXECUTING",
        pending_recheck_until=deadline, next_attempt_at=_now() - timedelta(seconds=1))
    _purge(w["client"], other["owner"])  # leaves ACCEPTED_PENDING_GOOGLE alone ...
    assert fix_row(w["client"], a["id"]).status == "ACCEPTED_PENDING_GOOGLE"
    _pass(w)  # ... and A's next reconciliation can't read the deleted account
    row = fix_row(w["client"], a["id"])
    assert row.status == "FAILED" and row.failure_code == "account_deleted"
    assert ("FAILED", "account_deleted") in _events(w, a["id"])
    return a, _mine(w, kind, 2)  # B: proposed after A became unreadable (an older base would go STALE instead)


@pytest.mark.parametrize("kind", KINDS)
def test_i_a_deleted_accounts_pending_write_blocks_until_its_recorded_deadline(w, twins, kind):
    a, b = _deleted_pending(w, twins, kind, deadline=_now() + timedelta(days=10))
    _reset_calls(w)
    _pass(w)
    _assert_waiting(w, b["id"])  # the marker is 40 days old, but the gate is the recorded deadline
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []
    set_fix_as_maintenance(w["client"], a["id"], pending_recheck_until=_now() - timedelta(seconds=1))
    _pass(w)  # checked claim: Google rejected A's edit (base, no pending edits) -> B is written
    assert fix_row(w["client"], b["id"]).status == "APPLIED"


@pytest.mark.parametrize("kind", KINDS)
def test_i_a_pending_origin_write_with_no_recorded_deadline_never_opens_by_time(w, twins, kind):
    a, b = _deleted_pending(w, twins, kind, deadline=None)
    _reset_calls(w)
    for _ in range(2):
        _pass(w)
    _assert_waiting(w, b["id"])  # no deadline is invented: only a (future, M2.5) resolution releases it
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []
    assert fix_row(w["client"], a["id"]).pending_recheck_until is None


@pytest.mark.parametrize("kind", KINDS)
def test_i_still_pending_after_the_deadline_requeues_and_escalates_at_once(w, twins, kind):
    a, b = _deleted_pending(w, twins, kind, deadline=_now() - timedelta(seconds=1))
    _pending_on_google(w, kind, True)
    _reset_calls(w)
    _pass(w)
    _requeued_by_checked_claim(w, b["id"], "checked_claim_pending_edits")
    assert _writes(w) == []
    assert ("FAILED", "manual_resolution_required") in _events(w, a["id"])


# =========================================================================================== J. pending edits
@pytest.mark.parametrize("kind", KINDS)
def test_j_pending_edits_after_the_gate_requeue_without_a_write_or_an_attempt(w, twins, kind):
    a, b = _deleted_unknown(w, twins, kind)
    _open_gate(w, a["id"])
    _pending_on_google(w, kind, True)
    _reset_calls(w)
    _pass(w)
    _requeued_by_checked_claim(w, b["id"], "checked_claim_pending_edits")
    row = fix_row(w["client"], b["id"])
    assert row.next_attempt_at >= _now() + timedelta(hours=5, minutes=59)
    assert _writes(w) == []  # read only: no dry run, no write
    assert ("CANCELLED", "manual_resolution_required") not in _events(w, a["id"])  # inside the 30 days

    # Past marker + 30 days, still pending: escalate (once), still never written or released.
    _open_gate(w, a["id"], days=31)
    for _ in range(2):
        _due(w, b["id"])
        _pass(w)
    _requeued_by_checked_claim(w, b["id"], "checked_claim_pending_edits")
    assert _events(w, a["id"]).count(("CANCELLED", "manual_resolution_required")) == 1
    assert fix_row(w["client"], a["id"]).status == "CANCELLED" and _writes(w) == []


@pytest.mark.parametrize("kind", KINDS)
def test_j_pending_edits_alone_never_refuse_a_write_without_a_w5_fix(w, kind):
    """Decision 4 stands: the pending-edit check applies only to a checked claim."""
    b = _mine(w, kind)
    _pending_on_google(w, kind, True)
    _pass(w)
    assert fix_row(w["client"], b["id"]).status in ("APPLIED", "ACCEPTED_PENDING_GOOGLE")
    assert any(k in ("patch", "write") for k in _writes(w))


# =========================================================================================== K / L. the fresh read
@pytest.mark.parametrize("kind", KINDS)
def test_k_a_changed_value_on_the_checked_read_makes_the_candidate_stale(w, twins, kind):
    a, b = _deleted_unknown(w, twins, kind)
    _open_gate(w, a["id"])
    if kind == "P2":
        w["g"].set_description("Someone else's text on Google.")
    else:
        w["g"].service_items = copy.deepcopy(ORIGINAL)[:-1]
    _reset_calls(w)
    _pass(w)
    row = fix_row(w["client"], b["id"])
    assert row.status == "STALE" and row.failure_code == "google_value_changed"
    assert _writes(w) == []


def _no_metadata(raw):
    raw.pop("metadata", None)
    return raw


def _other_name(raw):
    raw["name"] = "locations/67891"
    return raw


def _string_flag(raw):
    raw["metadata"]["hasPendingEdits"] = "false"
    return raw


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("mutate", [_no_metadata, _other_name, _string_flag], ids=["no_metadata", "other_name",
                                                                                   "non_boolean_flag"])
def test_l_an_ambiguous_checked_read_writes_nothing(w, twins, kind, mutate):
    a, b = _deleted_unknown(w, twins, kind)
    _open_gate(w, a["id"])
    _mutate_reads(w, kind, mutate)
    _reset_calls(w)
    _pass(w)
    _requeued_by_checked_claim(w, b["id"], "checked_claim_ambiguous")
    assert _writes(w) == []


@pytest.mark.parametrize("kind", KINDS)
def test_l_a_failed_checked_read_writes_nothing(w, twins, kind):
    a, b = _deleted_unknown(w, twins, kind)
    _open_gate(w, a["id"])
    if kind == "P2":
        w["g"].fix_errors["read"].append(ExternalServiceException("503"))
    else:
        w["g"].read_errors.append(ExternalServiceException("503"))
    _reset_calls(w)
    _pass(w)
    row = fix_row(w["client"], b["id"])
    assert row.status == "APPROVED" and row.google_request_started_at is None and _writes(w) == []


# =========================================================================================== M. rotation
@pytest.mark.parametrize("kind", KINDS)
def test_m_a_stored_key_of_a_retained_older_version_still_holds_the_profile(w, twins, kind):
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"])  # keyed v1
    _as(w, a["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))
    b = _mine(w, kind, 2)
    _rekey(w, b["id"], ROTATED)  # proposed after the switch to v2
    assert fix_row(w["client"], a["id"]).resource_key_version == 1
    assert fix_row(w["client"], b["id"]).resource_key_version == 2
    assert _claim(w, ROTATED) == []
    _assert_waiting(w, b["id"])
    _as(w, a["id"], "FAILED", failure_code="write_not_applied", completed_at=_now(), came_from="UNKNOWN")
    assert _claim(w, ROTATED) == [b["id"]]


# =========================================================================================== N. missing secrets
def test_n_a_missing_retained_secret_stops_every_claim_but_not_reconciliation(w, twins, caplog):
    r = _mine(w, "P3")
    w["g"].on_write = "noop"
    w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))  # may still be applied later
    _pass(w)
    assert fix_row(w["client"], r["id"]).status == "UNKNOWN"  # keyed v1
    sent = copy.deepcopy(w["g"].writes_of("write")[-1])
    other = twins()
    t = _fix(w, "P3", other["owner"], other["loc"], 2)
    _rekey(w, t["id"], V2_ONLY)  # same profile and field, keyed under the CURRENT version v2: it can't see r's key
    unrelated = twins(resource="accounts/12345/locations/67891")
    u = _fix(w, "P2", unrelated["owner"], unrelated["loc"], 2)  # another profile altogether (keyed v1)
    caplog.set_level(logging.CRITICAL, logger="gmb-service.fix_worker")
    assert _claim(w, V2_ONLY) == []  # v1 is no longer loaded: NOTHING is claimed, not even t
    assert any(getattr(rec, "reason", None) == "accepted_version_missing" for rec in caplog.records
               if rec.getMessage() == "gmb_fix.claims_refused")
    w["g"].service_items = sent  # Google applied r's write meanwhile
    _due(w, r["id"])
    _reset_calls(w)
    _pass(w, settings=V2_ONLY)
    assert fix_row(w["client"], r["id"]).status == "APPLIED"  # read-only reconciliation went on
    assert {fix_row(w["client"], f["id"]).status for f in (t, u)} == {"APPROVED"} and _writes(w) == []
    assert _claim(w) == []  # v1 alone is no better: t's v2 key can't be checked either
    assert u["id"] in _claim(w, ROTATED)  # with every stored version loaded, claims resume


def test_n_an_invalid_key_configuration_stops_every_claim(w):
    s = _mine(w, "P3")
    broken = BOTH.model_copy(update={"gmb_fix_resource_key_secrets": SecretStr("")})
    assert _claim(w, broken) == []
    assert fix_row(w["client"], s["id"]).status == "APPROVED"


# =========================================================================================== O. legacy NULL keys
def _legacy(w, fix_id: str) -> None:
    set_fix(w["client"], fix_id, resource_key=None, resource_key_version=None)


@pytest.mark.parametrize("kind", KINDS)
def test_o_a_legacy_fix_without_a_key_keeps_same_location_protection(w, kind):
    a = _mine(w, kind)
    _legacy(w, a["id"])
    _as(w, a["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))
    b = _mine(w, kind, 2)
    assert _claim(w) == []
    _assert_waiting(w, b["id"])


@pytest.mark.parametrize("kind", KINDS)
def test_o_a_legacy_candidate_is_held_by_a_keyed_write_of_its_live_profile(w, twins, kind):
    other = twins()
    a = _fix(w, kind, other["owner"], other["loc"])
    _as(w, a["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))
    b = _mine(w, kind, 2)
    _legacy(w, b["id"])  # proposed before keys existed: matched through its location's live resource
    assert _claim(w) == []
    _assert_waiting(w, b["id"])
    _as(w, a["id"], "FAILED", failure_code="write_not_applied", completed_at=_now(), came_from="UNKNOWN")
    assert _claim(w) == [b["id"]]
    assert fix_row(w["client"], b["id"]).resource_key is None  # never re-keyed


def test_o_documented_limit_a_legacy_write_on_another_row_is_not_matched(w, twins):
    """KNOWN LIMIT (accepted by the M2.4 brief: a NULL key matches by location row only). A fix created before M2.3
    has no key and its profile can't be derived without reading another row's Google resource, which coordination
    must not do. No such fix exists outside test databases: the feature has never been enabled."""
    other = twins()
    a = _fix(w, "P2", other["owner"], other["loc"])
    _legacy(w, a["id"])
    _as(w, a["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))
    b = _mine(w, "P2", 2)
    assert _claim(w) == [b["id"]]


# =========================================================================================== P. identity
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("resource,code", [("accounts/12345/locations/99999", "resource_changed"),
                                           ("accounts/12345/locations/abc", "location_identity_invalid")])
def test_p_a_location_identity_change_fails_the_claim_without_google(w, kind, resource, code):
    b = _mine(w, kind)
    run(w["client"], lambda: _set_resource(w["loc"], resource))
    _reset_calls(w)
    assert _claim(w) == []
    row = fix_row(w["client"], b["id"])
    assert row.status == "FAILED" and row.failure_code == code and row.attempt_count == 0
    assert row.google_request_started_at is None and not row.failure_retryable
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []


@pytest.mark.parametrize("kind", KINDS)
def test_p_an_identity_change_between_claim_and_execution_writes_nothing(w, kind):
    b = _mine(w, kind)
    tokens = _claim_tokens(w)
    assert set(tokens) == {b["id"]}
    run(w["client"], lambda: _set_resource(w["loc"], "accounts/12345/locations/99999"))
    _reset_calls(w)

    async def execute():
        async with database.session_scope() as session:
            return await _executor(session, w).execute(uuid.UUID(b["id"]), tokens[b["id"]])

    assert run(w["client"], execute) == "FAILED"
    assert fix_row(w["client"], b["id"]).failure_code == "resource_changed"
    assert w["g"].fix_calls == [] and w["g"].svc_calls == []


async def _set_resource(loc: str, resource: str) -> None:
    async with database.session_scope() as session:
        await session.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(loc))
                              .values(google_location_resource=resource))


# =========================================================================================== Q. locks and failures
def test_q_the_resource_lock_is_held_until_the_claim_commits(w, twins):
    other = twins()
    a, b = _mine(w, "P2"), _fix(w, "P2", other["owner"], other["loc"])
    set_fix(w["client"], b["id"], next_attempt_at=_now() + timedelta(hours=1))  # only A is a candidate at first

    async def scenario():
        claimed, release = asyncio.Event(), asyncio.Event()

        async def first():
            async with database.session_scope() as session:
                got = await _executor(session, w).claim_due()
                claimed.set()
                await release.wait()  # claim decided and flushed, NOT committed yet
                return got

        task = asyncio.create_task(first())
        await claimed.wait()
        try:
            async with database.session_scope() as session:
                held = not await GmbAuditFixRepository(session).try_lock_resource_for_claim(PROFILE)
            await _due_async(b["id"])
            async with database.session_scope() as session:
                second = await asyncio.wait_for(_executor(session, w).claim_due(), timeout=10)
        finally:
            release.set()
        return held, second, await task

    held, second, first = run(w["client"], scenario)
    assert held  # another transaction can't take the profile while the claim is open ...
    assert second == [] and [str(f) for f, _ in first] == [a["id"]]  # ... so B was skipped, not claimed
    assert _claim(w) == []  # and after the commit A's EXECUTING row holds the profile
    assert fix_row(w["client"], b["id"]).status == "APPROVED"


async def _due_async(fix_id: str) -> None:
    async with database.session_scope() as session:
        await session.execute(update(GmbAuditFix).where(GmbAuditFix.id == uuid.UUID(fix_id))
                              .values(next_attempt_at=_now() - timedelta(seconds=1)))


def test_q_a_rolled_back_claim_releases_the_resource_lock(w):
    a = _mine(w, "P3")

    async def claim_then_die():
        try:
            async with database.session_scope() as session:
                assert await _executor(session, w).claim_due()
                raise RuntimeError("worker died before committing its claim")
        except RuntimeError:
            pass
        async with database.session_scope() as session:
            return await GmbAuditFixRepository(session).try_lock_resource_for_claim(PROFILE)

    assert run(w["client"], claim_then_die) is True
    row = fix_row(w["client"], a["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0 and row.claim_token is None
    assert _claim(w) == [a["id"]]


def test_q_a_dropped_connection_releases_everything(w, monkeypatch):
    a = _mine(w, "P2")
    original = GmbAuditFixRepository.try_lock_resource_for_claim

    async def scenario():
        locked, pid = asyncio.Event(), []

        async def lock(self, canonical):
            got = await original(self, canonical)
            pid.append(await self._session.scalar(text("SELECT pg_backend_pid()")))
            locked.set()
            await asyncio.sleep(2)  # the connection is killed meanwhile
            return got

        monkeypatch.setattr(GmbAuditFixRepository, "try_lock_resource_for_claim", lock)

        async def doomed():
            async with database.session_scope() as session:
                return await _executor(session, w).claim_due()

        task = asyncio.create_task(doomed())
        await locked.wait()
        async with database.session_scope() as session:
            assert await session.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid[0]})
        try:
            await task
            died = False
        except Exception:  # noqa: BLE001 - the claim's connection is gone
            died = True
        monkeypatch.setattr(GmbAuditFixRepository, "try_lock_resource_for_claim", original)
        async with database.session_scope() as session:
            free = await GmbAuditFixRepository(session).try_lock_resource_for_claim(PROFILE)
        return died, free

    died, free = run(w["client"], scenario)
    assert died and free
    row = fix_row(w["client"], a["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0
    assert ("EXECUTING", "claimed") not in _events(w, a["id"])
    assert _claim(w) == [a["id"]]


# =========================================================================================== R. unique index backstop
def test_r_the_unique_index_still_refuses_a_second_executing_fix_of_one_key(w, twins, monkeypatch):
    other = twins()
    a, b = _mine(w, "P3"), _fix(w, "P3", other["owner"], other["loc"])
    # Executing, but its write not started yet (so it can't supersede B either: only the index is left).
    set_fix(w["client"], a["id"], status="EXECUTING", claim_token=uuid.uuid4(), claimed_at=_now(),
            next_attempt_at=None)
    with pytest.raises(IntegrityError):
        set_fix(w["client"], b["id"], status="EXECUTING", claim_token=uuid.uuid4())
    # Even with the resource lock and the blocker rule both defeated, the claim can't commit a second one.
    monkeypatch.setattr(executor_module, "_write_blocked", lambda other, **_: other.id.is_(None))  # never true
    original, refused = GmbAuditFixRepository.transition, []

    async def transition(self, fix, **kw):
        try:
            return await original(self, fix, **kw)
        except IntegrityError as exc:
            refused.append(str(exc.orig))
            raise

    monkeypatch.setattr(GmbAuditFixRepository, "transition", transition)
    assert _claim(w) == []
    assert len(refused) == 1 and "uq_gmb_audit_fixes_executing_resource" in refused[0]
    row = fix_row(w["client"], b["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0


# =========================================================================================== T. no leakage
def test_t_no_api_response_reaches_or_reveals_another_accounts_fix(w, twins):
    other = twins()
    b = _mine(w, "P3")
    a = _fix(w, "P3", other["owner"], other["loc"], 2)
    _as(w, a["id"], "APPLIED", completed_at=_now() + timedelta(minutes=5), applied_at=_now())
    assert _claim(w) == []
    _assert_superseded(w, b["id"])
    mine = w["client"].get(f"{API}/fixes/{b['id']}", headers=_auth_header(w["owner"]))
    listed = w["client"].get(f"{API}/locations/{w['loc']}/fixes", headers=_auth_header(w["owner"]))
    assert mine.status_code == 200 and listed.status_code == 200
    for body in (mine.text, listed.text):
        assert a["id"] not in body and str(other["owner"]) not in body and other["loc"] not in body
        assert "resource_key" not in body
    assert w["client"].get(f"{API}/fixes/{a['id']}", headers=_auth_header(w["owner"])).status_code == 404
    assert w["client"].get(f"{API}/fixes/{b['id']}", headers=_auth_header(other["owner"])).status_code == 404


# =========================================================================================== manual records (M2.5)
def test_a_manual_resolution_record_can_never_be_written_directly(w, twins):
    """M2.5: the record is written only together with its two-person approval (`test_gmb_fix_manual_resolution`);
    the database refuses a summary that no approved history row backs, so it can never release a blocker."""
    a, b = _deleted_unknown(w, twins, "P3")
    now = _now()
    with pytest.raises((IntegrityError, DBAPIError)):
        set_fix(w["client"], a["id"], manual_resolution="not_applied", manual_resolved_at=now,
                manual_requested_by=uuid.uuid4(), manual_approved_by=uuid.uuid4(), manual_evidence_ref="TICKET-123",
                manual_observed_at=now - timedelta(minutes=1), manual_reason="owner_confirmed")
    assert fix_row(w["client"], a["id"]).manual_resolution is None
    assert _claim(w) == []
    _assert_waiting(w, b["id"])


# =========================================================================================== logs
def test_no_raw_identifier_or_key_reaches_the_logs(w, twins, caplog):
    caplog.set_level(logging.DEBUG)
    a, b = _deleted_unknown(w, twins, "P2")
    _open_gate(w, a["id"], days=31)
    _pending_on_google(w, "P2", True)
    _pass(w)
    run(w["client"], lambda: _set_resource(w["loc"], "accounts/12345/locations/99999"))
    _due(w, b["id"])
    _pass(w)
    assert fix_row(w["client"], b["id"]).failure_code == "resource_changed"
    digest = fix_row(w["client"], b["id"]).resource_key
    worker = [r for r in caplog.records if r.name.startswith("gmb-service.fix_worker")]
    assert {"gmb_fix.checked_claim_pending_edits", "gmb_fix.manual_resolution_required",
            "gmb_fix.claim_refused"} <= {r.getMessage() for r in worker}
    dump = "\n".join(str(r.__dict__) for r in caplog.records)
    for forbidden in (PROFILE, "67890", "99999", digest, _V1.split(":", 1)[1], _V2.split(":", 1)[1]):
        assert forbidden not in dump
