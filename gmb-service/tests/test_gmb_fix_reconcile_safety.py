"""GMB-AUTOFIX P3.7.1: reconciliation can't crash-loop, can't starve, and never misreports a possibly-applied write.

Audit finding F1: `ServiceItemsFixKind.match` needs the stored original list and approved change (Content), which
the retention sweep clears even while a fix is UNKNOWN / ACCEPTED_PENDING_GOOGLE. `reconcile` used to call it
outside its error handling, the pass's transaction rolled back, the fix stayed due, and the worker counted it as
work — a no-sleep loop of Google reads that also held the head of the reconciliation queue.

The real worker pass and executor against the throwaway local Postgres / Redis through the P2 fix harness, with the
in-memory fake Google of the P3.6 tests. Never real Google; no migration.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import insert, select

from app.db.session import database
from app.models.gmb_audit_fix import GmbAuditFix
from app.schemas.service_fix import services_fix_dict
from app.services.fix.executor import FixExecutor
from app.services.fix.kinds import FixFail
from app.services.fix.service_kind import ServiceItemsFixKind
from app.workers import gmb_fix_worker
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import FakeGate, approve, create, fix_row, run, seed_action, set_fix
from tests.test_gmb_services_fix_execution import (  # noqa: F401 - `w` is the shared P3.6 fixture
    BOTH,
    _approved,
    _due,
    _events,
    _pass,
    w,
)

DESCRIPTION = "Skyra Dental is a dentist in Badlapur offering check-ups and cleaning."


def _now() -> datetime:
    return datetime.now(timezone.utc)


# =========================================================================================== helpers
def _unknown(w) -> dict:
    """A services fix whose write Google applied but whose answer never arrived: UNKNOWN, one write sent."""
    fix = _approved(w)
    w["g"].on_write = "apply_then_fail"
    w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None
    return fix


def _pending(w) -> dict:
    """A services fix Google accepted and is still reviewing: ACCEPTED_PENDING_GOOGLE, one write sent."""
    fix = _approved(w)
    w["g"].on_write = "pending"
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "ACCEPTED_PENDING_GOOGLE"
    return fix


def _count_service_reads(w) -> list:
    original, calls = w["g"].get_location_services, []

    async def counting(**kw):
        calls.append(kw["location_resource"])
        return await original(**kw)

    w["g"].get_location_services = counting
    return calls


def _no_more_writes(w) -> None:
    assert len(w["g"].writes_of("write")) == 1 and len(w["g"].writes_of("validate")) == 1


def _assert_unverifiable(w, fix_id: str, reason: str) -> None:
    code = f"outcome_unverifiable_{reason}"
    row = fix_row(w["client"], fix_id)
    assert row.status == "FAILED" and row.failure_code == code
    assert row.failure_retryable is False  # nothing may be re-sent
    assert row.google_request_started_at is not None  # the record still says a write was sent
    assert row.applied_at is None and row.next_attempt_at is None and row.completed_at is not None
    assert _events(w, fix_id)[-1] == ("FAILED", code)
    shown = services_fix_dict(row)  # what the existing API reports — no contract change
    assert shown["lifecycle"] == "failed" and shown["is_terminal"] is True
    assert shown["execution"]["sent_to_google"] is True and shown["execution"]["failure_code"] == code


def _description_in(w, status: str, **extra) -> dict:
    """A P2 description fix whose write Google applied, put in `status` (UNKNOWN / ACCEPTED_PENDING_GOOGLE)."""
    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    desc = create(w["client"], w["owner"], action, source="OWNER", text=DESCRIPTION).json()["data"]["fix"]
    assert approve(w["client"], w["owner"], desc).status_code == 200
    w["g"].set_description(fix_row(w["client"], desc["id"]).approved_value)  # Google shows the approved text
    set_fix(w["client"], desc["id"], status=status, google_request_started_at=_now() - timedelta(hours=1),
            next_attempt_at=_now() - timedelta(seconds=1), **extra)
    w["g"].fix_calls.clear()
    return desc


def _crash_on(monkeypatch, poisoned: set[str]) -> list[str]:
    """`reconcile` raises unexpectedly for these fixes (anything not anticipated: a bug, a driver error, …)."""
    original, calls = FixExecutor.reconcile, []

    async def reconcile(self, fix_id):
        calls.append(str(fix_id))
        if str(fix_id) in poisoned:
            raise RuntimeError("unexpected reconciliation failure")
        return await original(self, fix_id)

    monkeypatch.setattr(FixExecutor, "reconcile", reconcile)
    return calls


def _clone(w, fix_id: str, n: int, **values) -> list[str]:
    """`n` copies of a fix row (no action, no idempotency key, so no unique index applies)."""
    table = GmbAuditFix.__table__

    async def _impl():
        async with database.session_scope() as session:
            row = dict((await session.execute(select(table).where(table.c.id == uuid.UUID(fix_id)))).mappings().one())
            ids = []
            for _ in range(n):
                new = {**row, "id": uuid.uuid4(), "action_id": None, "idempotency_key": None, **values}
                await session.execute(insert(table).values(**new))
                ids.append(str(new["id"]))
            return ids

    return run(w["client"], _impl)


# =========================================================================================== F1: services
@pytest.mark.parametrize("state", ["UNKNOWN", "ACCEPTED_PENDING_GOOGLE"])
def test_services_content_cleared_during_reconciliation_ends_outcome_unverifiable(w, state):
    fix = _unknown(w) if state == "UNKNOWN" else _pending(w)
    reads = _count_service_reads(w)
    _due(w, fix["id"], content_expires_at=_now() - timedelta(seconds=1))
    _pass(w)  # the sweep clears the Content, then reconciliation runs in the same pass
    row = fix_row(w["client"], fix["id"])
    assert row.content_cleared_at is not None and row.before_value is None and row.approved_value is None
    _assert_unverifiable(w, fix["id"], "content_expired")
    assert ("FAILED", "outcome_unverifiable_content_expired") in _events(w, fix["id"])
    assert any(status == state for status, _ in _events(w, fix["id"]))  # the uncertain history is kept
    assert reads == []  # nothing left to compare with: Google isn't even read
    _no_more_writes(w)
    for _ in range(3):  # terminal: later passes leave it alone
        _pass(w)
    assert fix_row(w["client"], fix["id"]).failure_code == "outcome_unverifiable_content_expired" and reads == []
    _no_more_writes(w)


@pytest.mark.parametrize("field,value,reason", [
    ("before_value", None, "content_expired"),
    ("approved_value", None, "content_expired"),
    ("before_hash", None, "approval_record_incomplete"),
    ("approved_value_hash", None, "approval_record_incomplete"),
    ("approved_value_hash", "0" * 64, "approval_record_incomplete"),
    ("before_value", "[]", "approval_record_incomplete"),  # no longer the list the fingerprint was taken of
    ("before_value", "not json", "approval_unreadable"),
])
@pytest.mark.parametrize("state", ["UNKNOWN", "ACCEPTED_PENDING_GOOGLE"])
def test_an_incomplete_services_record_is_never_judged_and_never_crashes(w, state, field, value, reason):
    fix = _unknown(w) if state == "UNKNOWN" else _pending(w)
    reads = _count_service_reads(w)
    _due(w, fix["id"], **{field: value})
    _pass(w)
    _assert_unverifiable(w, fix["id"], reason)
    assert reads == []
    _no_more_writes(w)


def test_a_complete_services_record_still_reconciles_normally(w):
    fix = _unknown(w)
    reads = _count_service_reads(w)
    _due(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and len(reads) == 1
    _no_more_writes(w)


def test_reconcile_itself_never_raises_when_the_comparison_fails(w, monkeypatch):
    """Defence in depth: even if a kind's `unverifiable` misses a case, a `FixFail` from `match` after the read is
    handled inside `reconcile` (it used to escape, roll the pass back and leave the fix due forever)."""
    fix = _unknown(w)
    monkeypatch.setattr(ServiceItemsFixKind, "unverifiable", lambda self, f: None)
    set_fix(w["client"], fix["id"], before_value=None, approved_value=None, content_cleared_at=_now(),
            next_attempt_at=_now() - timedelta(seconds=1))
    reads = _count_service_reads(w)

    async def reconcile():
        async with database.session_scope() as session:
            return await gmb_fix_worker.build_executor(session, BOTH, google=w["g"], gate=FakeGate()).reconcile(
                uuid.UUID(fix["id"]))

    assert run(w["client"], reconcile) == "FAILED"
    _assert_unverifiable(w, fix["id"], "content_expired")
    assert len(reads) == 1  # it read (it couldn't know), then judged nothing
    _no_more_writes(w)


def test_a_comparison_failure_right_after_the_write_is_unverifiable_never_expired(w, monkeypatch):
    """Execution: a `FixFail("content_expired")` from the read-back comparison after the real write used to reach
    the execute handler and end EXPIRED — "never sent" — although Google had the write."""
    fix = _approved(w)
    original, calls = ServiceItemsFixKind.match, {"n": 0}

    def match(self, f, observation):
        calls["n"] += 1
        if calls["n"] >= 2:  # 1: the pre-write fingerprint check; 2: the read-back after the write
            raise FixFail("content_expired")
        return original(self, f, observation)

    monkeypatch.setattr(ServiceItemsFixKind, "match", match)
    _pass(w)
    _assert_unverifiable(w, fix["id"], "content_expired")
    assert fix_row(w["client"], fix["id"]).status != "EXPIRED"
    _no_more_writes(w)


# =========================================================================================== P2 unchanged
@pytest.mark.parametrize("cleared", [False, True])
@pytest.mark.parametrize("state,code", [("UNKNOWN", "readback_matches"), ("ACCEPTED_PENDING_GOOGLE", "google_review_done")])
def test_description_reconciliation_is_unchanged_when_content_is_cleared(w, state, code, cleared):
    """P2 compares durable hashes, so clearing Content changes nothing: same outcome with and without it."""
    extra = {"pending_recheck_until": _now() + timedelta(days=10)} if state == "ACCEPTED_PENDING_GOOGLE" else {}
    if cleared:
        extra["content_expires_at"] = _now() - timedelta(seconds=1)
    desc = _description_in(w, state, **extra)
    _pass(w)
    row = fix_row(w["client"], desc["id"])
    assert (row.content_cleared_at is not None) is cleared
    assert row.status == "APPLIED" and _events(w, desc["id"])[-1] == ("APPLIED", code)
    assert ("read", "locations/67890") in w["g"].fix_calls and w["g"].writes() == []  # read-only
    assert w["g"].svc_calls == []


def test_description_reconciliation_with_a_missing_hash_keeps_the_p2_rule(w):
    """No kind-specific `unverifiable` for DESCRIPTION: a missing approved hash is judged by the P2 comparison as
    before (neither value matches -> STALE), read-only, without an exception."""
    desc = _description_in(w, "UNKNOWN", approved_value_hash=None)
    _pass(w)
    row = fix_row(w["client"], desc["id"])
    assert row.status == "STALE" and row.failure_code == "google_value_changed"
    assert w["g"].writes() == []


# =========================================================================================== worker crash safety
def test_a_crashing_reconciliation_is_backed_off_exponentially_and_never_hot_loops(w, monkeypatch):
    fix = _unknown(w)
    calls = _crash_on(monkeypatch, {fix["id"]})
    _due(w, fix["id"])
    started = fix_row(w["client"], fix["id"]).google_request_started_at
    before = _now()
    for _ in range(5):  # back-to-back passes, as the loop runs while there is work
        _pass(w)
    assert calls.count(fix["id"]) == 1  # read once, then left alone until its backoff ends
    row = fix_row(w["client"], fix["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at == started  # nothing else touched
    assert timedelta(minutes=4) < row.next_attempt_at - before < timedelta(minutes=6)

    _due(w, fix["id"])
    before = _now()
    _pass(w)
    assert timedelta(minutes=9) < fix_row(w["client"], fix["id"]).next_attempt_at - before < timedelta(minutes=11)
    assert [e for e in _events(w, fix["id"]) if e[1] == "reconcile_crashed"] == [("UNKNOWN", "reconcile_crashed")] * 2
    _no_more_writes(w)


def test_the_crash_backoff_is_capped(w, monkeypatch):
    fix = _unknown(w)
    _crash_on(monkeypatch, {fix["id"]})
    for _ in range(9):  # 5, 10, 20, 40, 80, 160, 320 min, then 6 h
        _due(w, fix["id"])
        before = _now()
        _pass(w)
    assert timedelta(hours=5, minutes=59) < fix_row(w["client"], fix["id"]).next_attempt_at - before \
        < timedelta(hours=6, minutes=1)


def test_a_crashed_reconciliation_counts_as_work_only_once_deferred(w, monkeypatch):
    """`run_forever` sleeps only when a pass reports no work: a crash that couldn't even be deferred reports none."""
    fix = _unknown(w)
    _crash_on(monkeypatch, {fix["id"]})

    async def nothing(self, now=None):
        return 0

    async def no_claims(self, now=None):
        return []

    async def only_this(self, now=None):
        return [uuid.UUID(fix["id"])]

    for name in ("sweep", "enqueue_reaudits", "schedule_services"):
        monkeypatch.setattr(FixExecutor, name, nothing)
    monkeypatch.setattr(FixExecutor, "claim_due", no_claims)
    monkeypatch.setattr(FixExecutor, "due_reconciliations", only_this)
    assert _pass(w) == 1  # deferred: the next pass selects other fixes

    async def broken(self, fix_id, now=None):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(FixExecutor, "defer_crashed_reconciliation", broken)
    assert _pass(w) == 0  # neither reconciled nor deferred: no work, so the loop sleeps instead of spinning


def test_a_batch_of_crashing_fixes_cannot_starve_later_fixes_of_either_kind(w, monkeypatch):
    svc = _unknown(w)  # Google applied it: reconciles to APPLIED once it gets a slot
    desc = _description_in(w, "UNKNOWN")  # likewise for the P2 kind
    for fix_id in (svc["id"], desc["id"]):
        set_fix(w["client"], fix_id, next_attempt_at=_now() - timedelta(days=1))
    poisoned = _clone(w, svc["id"], 5, next_attempt_at=_now() - timedelta(days=30))  # always first in the queue
    calls = _crash_on(monkeypatch, set(poisoned))
    small = BOTH.model_copy(update={"gmb_fix_batch_size": 3})  # fewer slots than crashing fixes
    for _ in range(8):
        _pass(w, settings=small)
        if {fix_row(w["client"], i).status for i in (svc["id"], desc["id"])} == {"APPLIED"}:
            break
    assert fix_row(w["client"], svc["id"]).status == "APPLIED"
    assert fix_row(w["client"], desc["id"]).status == "APPLIED"
    assert all(calls.count(p) == 1 for p in poisoned)  # each crashed once, then waited its turn
    assert all(fix_row(w["client"], p).status == "UNKNOWN" for p in poisoned)
    _no_more_writes(w)
    assert w["g"].writes() == []
