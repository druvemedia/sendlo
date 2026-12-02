"""GMB-AUTOFIX M3 follow-up: exact attribution of post-resolution gate events, reopening after a reconciliation-proven
`write_not_applied`, and the second received 401 on the retried write.

After a `not_applied` resolution of A, a waiting fix B may write a field of the same Google profile only after a fresh
read shows `hasPendingEdits` EXPLICITLY false; B's write start records that as `pending_gate_cleared` on A with
`related_fix_id = B` (migration a7e2c9d4b3f1). If B's write proves not to be on Google — a definitive refusal (R1, now
including a second received 401 after the token refresh) or a reconciliation that proves `write_not_applied` —
exactly B's outstanding clearings are reopened (`pending_gate_reopened`, `related_fix_id = B`) in the transaction of
B's requeue / failure, and the next write of that profile and field needs a fresh explicit false again. While B is
UNKNOWN nothing is reopened (its write may still be on Google) and the field stays blocked.

Both kinds (P2 descriptions, P3 services), on the disposable local Postgres (`gmbtest-m22-pg`) with fake Google
clients. Every assertion reads committed state from a separate session. All flows are sequential simulations: the
worker passes run one after another, never truly concurrently.
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.db.session import database
from app.models.gmb_audit_fix import GmbAuditFix, GmbAuditFixEvent
from app.services.google_client import GoogleAuthExpiredError, GoogleOAuthTransientError
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import fix_row, run, set_fix
from tests.test_gmb_fix_cross_account import (
    KINDS,
    _fix,
    _mine,
    _mutate_reads,
    _no_metadata,
    _pending_on_google,
    _requeued_by_checked_claim,
    _reset_calls,
    _string_flag,
    _writes,
)
from tests.test_gmb_fix_location_concurrency import _assert_waiting, _executor
from tests.test_gmb_fix_manual_resolution import (  # noqa: F401 - `res` / `twins` / `w` are fixtures
    _drop_pending_flag,
    _gate,
    _gate_open_in_sql,
    _next_attempt,
    _not_applied,
    _rate_limited,
    _real_writes,
    _write_errors,
    res,
    twins,
    w,
)
from tests.test_gmb_services_fix_execution import ORIGINAL, _events, _pass

CLEARED, REOPENED = "pending_gate_cleared", "pending_gate_reopened"


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _gate_events_async(fix_id: str) -> list[tuple[str, str | None]]:
    async with database.session_scope() as session:
        rows = (await session.execute(select(GmbAuditFixEvent.code, GmbAuditFixEvent.related_fix_id).where(
            GmbAuditFixEvent.fix_id == uuid.UUID(fix_id), GmbAuditFixEvent.code.in_((CLEARED, REOPENED)))
            .order_by(GmbAuditFixEvent.created_at, GmbAuditFixEvent.code))).all()
    return [(code, str(related) if related else None) for code, related in rows]


def _gate_events(res, fix_id: str) -> list[tuple[str, str | None]]:
    """The gate events of resolved fix `fix_id`, committed, read from a separate session."""
    return run(res["client"], lambda: _gate_events_async(fix_id))


def _count(res, fix_id: str, code: str, related: str | None = "any") -> int:
    return sum(1 for c, r in _gate_events(res, fix_id) if c == code and (related == "any" or r == related))


def _add_gate_event(res, fix_id: str, code: str, related: str | None) -> None:
    async def _impl():
        async with database.session_scope() as session:
            session.add(GmbAuditFixEvent(fix_id=uuid.UUID(fix_id), from_status="CANCELLED", to_status="CANCELLED",
                                         actor="SYSTEM", code=code,
                                         related_fix_id=uuid.UUID(related) if related else None))
    run(res["client"], _impl)


def _ambiguous_write(res, kind: str, b_id: str, exc=None) -> None:
    """B's write start clears the gate; the one real write ends ambiguous (raised before the fake applies it)."""
    _write_errors(res, kind).append(exc or ExternalServiceException("503"))
    _reset_calls(res)
    _pass(res)
    row = fix_row(res["client"], b_id)
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None and len(_real_writes(res)) == 1


def _window_elapsed(res, fix_id: str) -> None:
    """The 24 h `unchanged_window` after the write started has passed; the fix is due for reconciliation."""
    set_fix(res["client"], fix_id, google_request_started_at=_now() - timedelta(hours=25),
            next_attempt_at=_now() - timedelta(minutes=1))


def _reconcile_pass(res, fix_id: str) -> None:
    _window_elapsed(res, fix_id)
    _reset_calls(res)
    _pass(res)
    assert _real_writes(res) == []  # reconciliation only ever reads


def _reconcile_direct(res, fix_id: str) -> str:
    async def _impl():
        async with database.session_scope() as session:
            return await _executor(session, res).reconcile(uuid.UUID(fix_id))
    return run(res["client"], _impl)


def _reopen_direct(res, fix_id: str) -> int:
    async def _impl():
        async with database.session_scope() as session:
            fix = await session.get(GmbAuditFix, uuid.UUID(fix_id))
            return await _executor(session, res)._reopen_gates(fix, "test_repeat")
    return run(res["client"], _impl)


def _write_not_applied(res, twins, kind):
    """A not_applied; B clears the gate, writes ambiguously, and 24 h later reconciliation proves it not applied."""
    a, b = _not_applied(res, twins, kind)
    _ambiguous_write(res, kind, b["id"])
    _reconcile_pass(res, b["id"])
    row = fix_row(res["client"], b["id"])
    assert row.status == "FAILED" and row.failure_code == "write_not_applied"
    assert row.google_request_started_at is not None  # the marker stays: it is history, not a live write
    return a, b


def _later_proposal_needs_a_fresh_explicit_false(res, a, c, kind):
    """C (a later proposal of the same profile and field) is held by the reopened gate for every answer that is not
    an explicit boolean false, writes nothing meanwhile, and proceeds — clearing the gate for itself — once it is."""
    _pending_on_google(res, kind, True)
    _reset_calls(res)
    _pass(res)
    _requeued_by_checked_claim(res, c["id"], "checked_claim_pending_edits")
    assert _writes(res) == []
    _pending_on_google(res, kind, False)
    for mutate, code in ((_drop_pending_flag, "post_resolution_pending_unconfirmed"),
                         (_string_flag, "checked_claim_ambiguous"), (_null_flag, "checked_claim_ambiguous"),
                         (_no_metadata, "checked_claim_ambiguous")):
        name = "get_location_profile" if kind == "P2" else "get_location_services"
        plain = getattr(res["g"], name)
        _mutate_reads(res, kind, mutate)
        _next_attempt(res, kind, c["id"])
        _requeued_by_checked_claim(res, c["id"], code)
        assert _writes(res) == [], mutate.__name__
        setattr(res["g"], name, plain)
    assert _gate(res, a["id"]) == "open"
    _next_attempt(res, kind, c["id"])  # explicit false
    assert fix_row(res["client"], c["id"]).status == "APPLIED" and len(_real_writes(res)) == 1
    assert _gate_events(res, a["id"])[-1] == (CLEARED, c["id"]) and _gate(res, a["id"]) == "cleared"


def _null_flag(raw):
    raw["metadata"]["hasPendingEdits"] = None
    return raw


# =========================================================================================== attribution
@pytest.mark.parametrize("kind", KINDS)
def test_clearing_and_reopening_events_carry_the_exact_waiting_fix(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    _write_errors(res, kind).append(_rate_limited())
    _reset_calls(res)
    _pass(res)  # cleared by B's write start, reopened by its 429
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"])]
    _next_attempt(res, kind, b["id"])  # explicit false: cleared again, written
    assert fix_row(res["client"], b["id"]).status == "APPLIED"
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"]), (CLEARED, b["id"])]
    assert _gate(res, a["id"]) == "cleared"


@pytest.mark.parametrize("kind", KINDS)
def test_a_waiting_fix_never_reopens_another_waiting_fixs_clearing(res, twins, kind):
    """An outstanding clearing attributed to another waiting fix X (another account) is not B's: B, finding the gate
    cleared, clears nothing — so neither B's 429 nor B's proven `write_not_applied` reopens anything, and a direct
    reopen for B appends nothing. (X is put in REJECTED with no write marker so that it neither blocks nor
    supersedes B; only the attribution of its clearing matters here.)"""
    a, b = _not_applied(res, twins, kind)
    other = twins()
    x = _fix(res, kind, other["owner"], other["loc"], 3)
    set_fix(res["client"], x["id"], status="REJECTED", next_attempt_at=None)
    _add_gate_event(res, a["id"], CLEARED, x["id"])  # a clearing attributed to X, not to B
    assert _gate(res, a["id"]) == "cleared"
    _write_errors(res, kind).append(_rate_limited())
    _reset_calls(res)
    _pass(res)
    assert fix_row(res["client"], b["id"]).status == "APPROVED" and len(_real_writes(res)) == 1  # not gated
    assert _gate_events(res, a["id"]) == [(CLEARED, x["id"])]  # B's 429 reopened nothing of X's
    assert _reopen_direct(res, b["id"]) == 0
    set_fix(res["client"], b["id"], next_attempt_at=_now() - timedelta(minutes=1))
    _ambiguous_write(res, kind, b["id"])
    _reconcile_pass(res, b["id"])
    assert fix_row(res["client"], b["id"]).failure_code == "write_not_applied"
    assert _gate_events(res, a["id"]) == [(CLEARED, x["id"])] and _gate(res, a["id"]) == "cleared"


@pytest.mark.parametrize("kind", KINDS)
def test_an_unattributed_legacy_clearing_is_never_reopened_automatically(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    _add_gate_event(res, a["id"], CLEARED, None)  # written before the attribution existed
    _ambiguous_write(res, kind, b["id"])  # gate already cleared: B is not gated and clears nothing
    _reconcile_pass(res, b["id"])
    assert fix_row(res["client"], b["id"]).failure_code == "write_not_applied"
    assert _gate_events(res, a["id"]) == [(CLEARED, None)] and _gate(res, a["id"]) == "cleared"


@pytest.mark.parametrize("kind", KINDS)
def test_repeated_clear_reopen_cycles_and_a_final_write_not_applied_balance_exactly(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    for _ in range(2):  # explicit false -> cleared -> 429 -> reopened
        _write_errors(res, kind).append(_rate_limited())
        set_fix(res["client"], b["id"], next_attempt_at=_now() - timedelta(minutes=1))
        _reset_calls(res)
        _pass(res)
        assert fix_row(res["client"], b["id"]).status == "APPROVED"
    set_fix(res["client"], b["id"], next_attempt_at=_now() - timedelta(minutes=1), attempt_count=0)
    _ambiguous_write(res, kind, b["id"])  # third clearing; ambiguous: stays cleared while UNKNOWN
    assert (_count(res, a["id"], CLEARED, b["id"]), _count(res, a["id"], REOPENED, b["id"])) == (3, 2)
    assert _gate(res, a["id"]) == "cleared"
    _reconcile_pass(res, b["id"])
    assert (_count(res, a["id"], CLEARED, b["id"]), _count(res, a["id"], REOPENED, b["id"])) == (3, 3)
    assert _gate(res, a["id"]) == "open" and _gate_open_in_sql(res, a["id"])


@pytest.mark.parametrize("kind", KINDS)
def test_a_duplicate_reconciliation_or_reopen_appends_nothing_more(res, twins, kind):
    a, b = _write_not_applied(res, twins, kind)
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"])]
    assert _reconcile_direct(res, b["id"]) == "skipped"  # FAILED: never reconciled again
    assert _reopen_direct(res, b["id"]) == 0  # balanced: a repeat appends nothing
    _window_elapsed(res, b["id"])
    _pass(res)
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"])]


# =========================================================================================== reconciliation
@pytest.mark.parametrize("kind", KINDS)
def test_while_unknown_the_gate_stays_cleared_and_the_field_stays_blocked(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    _ambiguous_write(res, kind, b["id"])
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"])] and _gate(res, a["id"]) == "cleared"
    other = twins()
    c = _fix(res, kind, other["owner"], other["loc"], 3)  # another account, same profile and field
    _reset_calls(res)
    _pass(res)  # B is reconciled (inside its window: stays UNKNOWN); C is held by B's unresolved write
    assert fix_row(res["client"], b["id"]).status == "UNKNOWN"
    _assert_waiting(res, c["id"])
    assert _real_writes(res) == [] and _gate_events(res, a["id"]) == [(CLEARED, b["id"])]
    # B is reconciled INSIDE its 24 h window: the read is conclusive-looking (exactly the original value, nothing
    # pending) but the window hasn't passed — B stays UNKNOWN, reads again later, and nothing is reopened.
    set_fix(res["client"], b["id"], next_attempt_at=_now() - timedelta(minutes=1))
    _reset_calls(res)
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "UNKNOWN" and row.failure_code is None and row.next_attempt_at > _now()
    assert row.readback_checked_at is not None  # it WAS read (not merely skipped)
    _assert_waiting(res, c["id"])
    assert _real_writes(res) == [] and _gate_events(res, a["id"]) == [(CLEARED, b["id"])]
    assert _gate(res, a["id"]) == "cleared"


def _read_fails(res, kind):
    if kind == "P2":
        res["g"].fix_errors["read"].append(ExternalServiceException("503"))
    else:
        res["g"].read_errors.append(ExternalServiceException("503"))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("outcome", ["read_failed", "malformed", "pending", "other_value"])
def test_an_inconclusive_reconciliation_never_reopens(res, twins, kind, outcome):
    a, b = _not_applied(res, twins, kind)
    _ambiguous_write(res, kind, b["id"])
    if outcome == "read_failed":
        _read_fails(res, kind)
    elif outcome == "malformed":
        _mutate_reads(res, kind, lambda raw: {})
    elif outcome == "pending":
        _pending_on_google(res, kind, True)  # the original value, but edits under review: never "not applied"
    elif kind == "P2":
        res["g"].set_description("Someone else's text on Google.")
    else:
        res["g"].service_items = copy.deepcopy(ORIGINAL)[:-1]
    _reconcile_pass(res, b["id"])
    row = fix_row(res["client"], b["id"])
    assert row.failure_code != "write_not_applied", outcome
    if outcome in ("read_failed", "malformed"):
        assert row.status == "UNKNOWN" and row.next_attempt_at > _now()
    if outcome == "pending":
        assert row.status == "ACCEPTED_PENDING_GOOGLE"
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"])]


@pytest.mark.parametrize("kind", KINDS)
def test_a_successful_reconciliation_never_reopens(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    if kind == "P3":
        res["g"].on_write = "apply_then_fail"  # Google applied it, the answer never arrived
    _ambiguous_write(res, kind, b["id"])
    if kind == "P2":
        res["g"].set_description(fix_row(res["client"], b["id"]).approved_value)  # it landed after all
    _reconcile_pass(res, b["id"])
    assert fix_row(res["client"], b["id"]).status == "APPLIED"
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"])] and _gate(res, a["id"]) == "cleared"


@pytest.mark.parametrize("kind", KINDS)
def test_write_not_applied_reopens_exactly_the_waiting_fixs_clearing_with_the_terminal_transition(res, twins, kind):
    a, b = _write_not_applied(res, twins, kind)
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"])]
    assert _events(res, b["id"])[-1] == ("FAILED", "write_not_applied")
    assert _gate(res, a["id"]) == "open" and _gate_open_in_sql(res, a["id"])
    assert fix_row(res["client"], a["id"]).status == "CANCELLED"  # A itself untouched; its history only grows


@pytest.mark.parametrize("kind", KINDS)
def test_a_failed_commit_leaves_neither_the_terminal_transition_nor_the_reopening(res, twins, monkeypatch, kind):
    from app.services.fix.executor import FixExecutor

    a, b = _not_applied(res, twins, kind)
    _ambiguous_write(res, kind, b["id"])
    original = FixExecutor._finish

    async def broken(self, fix, *, to, code, now):
        await original(self, fix, to=to, code=code, now=now)
        if code == "write_not_applied":
            await self._db.execute(text("SELECT 1 / 0"))  # a real error inside the transaction holding both

    monkeypatch.setattr(FixExecutor, "_finish", broken)
    _reconcile_pass(res, b["id"])  # reconcile crashes; the worker rolls back and defers it
    row = fix_row(res["client"], b["id"])
    assert row.status == "UNKNOWN" and row.failure_code is None and row.google_request_started_at is not None
    assert ("UNKNOWN", "reconcile_crashed") in _events(res, b["id"])
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"])] and _gate(res, a["id"]) == "cleared"
    monkeypatch.setattr(FixExecutor, "_finish", original)
    _reconcile_pass(res, b["id"])  # the next reconciliation commits both together
    assert fix_row(res["client"], b["id"]).failure_code == "write_not_applied"
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"])]


@pytest.mark.parametrize("kind", KINDS)
def test_after_write_not_applied_a_later_proposal_of_the_same_account_needs_a_fresh_explicit_false(res, twins, kind):
    a, _ = _write_not_applied(res, twins, kind)
    _later_proposal_needs_a_fresh_explicit_false(res, a, _mine(res, kind, 3), kind)


@pytest.mark.parametrize("kind", KINDS)
def test_after_write_not_applied_a_later_proposal_of_another_account_needs_a_fresh_explicit_false(res, twins, kind):
    a, _ = _write_not_applied(res, twins, kind)
    other = twins()  # a third account, same Google profile
    _later_proposal_needs_a_fresh_explicit_false(res, a, _fix(res, kind, other["owner"], other["loc"], 3), kind)


# =========================================================================================== the second 401
@pytest.mark.parametrize("kind", KINDS)
def test_a_401_then_a_successful_retry_after_the_refresh_is_unchanged(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    refreshes = res["g"].refresh_calls
    _write_errors(res, kind).append(GoogleAuthExpiredError("401"))
    _reset_calls(res)
    _pass(res)
    assert fix_row(res["client"], b["id"]).status == "APPLIED"
    assert len(_real_writes(res)) == 2 and res["g"].refresh_calls == refreshes + 1  # one refresh, one retry
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"])]


@pytest.mark.parametrize("kind", KINDS)
def test_a_second_received_401_is_a_definitive_refusal_and_reopens_the_gate(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    refreshes = res["g"].refresh_calls
    _write_errors(res, kind).extend([GoogleAuthExpiredError("401"), GoogleAuthExpiredError("401")])
    _reset_calls(res)
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "FAILED" and row.failure_code == "google_auth_failed" and not row.failure_retryable
    assert row.google_request_started_at is not None  # as every definitive write failure: the marker is history
    assert len(_real_writes(res)) == 2 and res["g"].refresh_calls == refreshes + 1  # no extra retry or refresh
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"]), (REOPENED, b["id"])] and _gate(res, a["id"]) == "open"
    c = _mine(res, kind, 3)
    _pending_on_google(res, kind, True)
    _reset_calls(res)
    _pass(res)
    _requeued_by_checked_claim(res, c["id"], "checked_claim_pending_edits")
    assert _writes(res) == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("second", ["refresh_transport_failure", "retry_timeout", "retry_malformed_answer"])
def test_anything_but_a_received_second_401_stays_ambiguous(res, twins, kind, second):
    a, b = _not_applied(res, twins, kind)
    refreshes = res["g"].refresh_calls
    if second == "refresh_transport_failure":  # the retried write is never sent
        _write_errors(res, kind).append(GoogleAuthExpiredError("401"))
        res["g"].refresh_error = GoogleOAuthTransientError("token endpoint unreachable", grant_type="refresh_token")
    elif second == "retry_timeout":
        _write_errors(res, kind).extend([GoogleAuthExpiredError("401"), ExternalServiceException("timeout")])
    else:  # what `_request` raises for a 200 whose body is not JSON
        _write_errors(res, kind).extend([GoogleAuthExpiredError("401"),
                                         ExternalServiceException("Google API response was not valid JSON")])
    _reset_calls(res)
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None, second
    assert _events(res, b["id"])[-1] == ("UNKNOWN", "ambiguous_write")
    assert res["g"].refresh_calls == refreshes + 1
    assert len(_real_writes(res)) == (1 if second == "refresh_transport_failure" else 2)
    assert _gate_events(res, a["id"]) == [(CLEARED, b["id"])] and _gate(res, a["id"]) == "cleared"
