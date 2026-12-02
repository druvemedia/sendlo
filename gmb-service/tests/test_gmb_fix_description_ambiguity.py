"""GMB-AUTOFIX P3.7.4 (audit finding M1): a description write whose outcome is ambiguous keeps the field blocked
until it is resolved — it is never requeued, its write marker is never cleared, and it is never sent again.

The race this closes: description fix A sends a write; the request times out (or Google answers 200 but the text
isn't visible yet); A goes UNKNOWN; an early read-back still shows the original text. P2 used to requeue A to
APPROVED and clear `google_request_started_at` at that point, so description fix B for the same location and base
became claimable and wrote its own full-field replacement — and A's request, landing later, overwrote B while both
reported APPLIED. Now A stays UNKNOWN (which blocks same-field claims, P3.7.2) and is only read: APPLIED when its
text appears, FAILED `write_not_applied` once 24 h after its write the original text is still there.

The real worker pass and executor against the throwaway local Postgres / Redis through the P2 fix harness, with the
in-memory fake Google. Never real Google; no migration.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.db.session import database
from app.models.gmb_audit_fix import GmbAuditFix
from app.services.fix.kinds import DescriptionFixKind, FixFail
from app.services.google_client import GoogleInvalidRequestError, GoogleRateLimitedError
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import (API, _auth_header, create, fix_row, run, seed_action, set_fix,
                                  set_fix_as_maintenance)
from tests.test_gmb_fix_account_deletion import _purge
from tests.test_gmb_fix_location_concurrency import (  # noqa: F401 - `loc2` / `w` are fixtures
    DESCRIPTION_A,
    DESCRIPTION_B,
    _assert_superseded,
    _assert_waiting,
    _claim,
    _description,
    _with_plan,
    loc2,
)
from tests.test_gmb_services_fix_execution import ONLY_P2, _approved, _due, _events, _pass, w  # noqa: F401


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _p2(w) -> int:
    return _pass(w, settings=ONLY_P2)


def _ambiguous_a(w) -> dict:
    """Description fix A: its write times out without Google showing the text — UNKNOWN `ambiguous_write`."""
    a = _description(w, "PRF_002", DESCRIPTION_A)
    w["g"].apply_patch = False
    w["g"].fix_errors["patch"].append(ExternalServiceException("timeout"))
    _p2(w)
    row = fix_row(w["client"], a["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None
    assert ("UNKNOWN", "ambiguous_write") in _events(w, a["id"])
    return a


def _writes(w) -> list[str]:
    return w["g"].writes()


def _assert_a_unresolved(w, a_id: str) -> None:
    row = fix_row(w["client"], a_id)
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None  # durable evidence kept
    assert row.claim_token is None and ("APPROVED", "readback_unchanged") not in _events(w, a_id)


# =========================================================================================== A. the race
def test_a_an_early_unchanged_read_never_releases_the_field(w):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)  # same location, field and base (Google still shows CURRENT)
    for _ in range(3):  # repeated reconciliation reads of the original value
        _due(w, a["id"])
        _p2(w)
        _assert_a_unresolved(w, a["id"])
        _assert_waiting(w, b["id"])
    assert _writes(w) == ["validate", "patch"]  # A's one write; never re-sent, and B wrote nothing
    assert w["g"].patched_values == []  # (the timed-out request never reached the fake's store)


def test_a_also_after_a_200_whose_effect_is_not_visible_yet(w):
    """Google answered the write, but the read-back still shows the original text: UNKNOWN `readback_unchanged`
    (P2 used to requeue and send it again)."""
    a = _description(w, "PRF_002", DESCRIPTION_A)
    w["g"].apply_patch = False
    _p2(w)
    row = fix_row(w["client"], a["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None
    assert ("UNKNOWN", "readback_unchanged") in _events(w, a["id"])
    b = _description(w, "PRF_003", DESCRIPTION_B)
    _due(w, a["id"])
    _p2(w)
    _assert_a_unresolved(w, a["id"])
    _assert_waiting(w, b["id"])
    assert _writes(w) == ["validate", "patch"] and w["g"].patched_values == [DESCRIPTION_A]


# =========================================================================================== B. not applied
def test_b_confirmed_non_application_releases_the_field_to_the_normal_workflow(w):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)
    set_fix(w["client"], a["id"], google_request_started_at=_now() - timedelta(hours=25),
            next_attempt_at=_now() - timedelta(seconds=1))  # 24 h of read-backs later: still the original text
    w["g"].apply_patch = True
    _p2(w)  # claims first (A still UNKNOWN: B waits), then reconciles A
    row = fix_row(w["client"], a["id"])
    assert row.status == "FAILED" and row.failure_code == "write_not_applied" and not row.failure_retryable
    _assert_waiting(w, b["id"])
    _p2(w)
    assert fix_row(w["client"], b["id"]).status == "APPLIED"
    assert ("STALE", "base_superseded") not in _events(w, b["id"])
    assert _writes(w) == ["validate", "patch", "validate", "patch"]  # A's one, then B's normal dry run + write
    assert w["g"].fix_profile["profile"]["description"] == DESCRIPTION_B


# =========================================================================================== C. delayed application
def test_c_a_delayed_application_is_never_overwritten_and_never_misreported(w):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)
    _due(w, a["id"])
    _p2(w)  # early read: original text — still UNKNOWN
    _assert_waiting(w, b["id"])
    w["g"].set_description(DESCRIPTION_A)  # A's request lands late
    _due(w, a["id"])
    _p2(w)
    assert fix_row(w["client"], a["id"]).status == "APPLIED"  # true: Google shows A's text
    _p2(w)
    _assert_superseded(w, b["id"])  # B's base is gone: STALE, no read, no write
    assert w["g"].fix_profile["profile"]["description"] == DESCRIPTION_A
    assert _writes(w) == ["validate", "patch"]  # the single (timed-out) write of A; B never wrote


# =========================================================================================== D. restart / lease
def test_d_a_worker_that_died_after_sending_keeps_the_protection_across_restart(w):
    a = _description(w, "PRF_002", DESCRIPTION_A)
    b = _description(w, "PRF_003", DESCRIPTION_B)
    set_fix(w["client"], b["id"], next_attempt_at=_now() + timedelta(hours=1))  # A is claimed first
    _claim(w, ONLY_P2)
    # The worker died after committing the write marker (its connection, and so its row lock, are gone).
    set_fix(w["client"], a["id"], claimed_at=_now() - timedelta(hours=2),
            google_request_started_at=_now() - timedelta(hours=2))
    _due(w, b["id"])
    for _ in range(3):  # each pass is a fresh set of sessions: all state comes from the database
        _p2(w)  # sweep: A -> UNKNOWN lease_expired; reconcile reads the original text: stays UNKNOWN
        _assert_a_unresolved(w, a["id"])
        _assert_waiting(w, b["id"])
        _due(w, a["id"])
    assert ("UNKNOWN", "lease_expired") in _events(w, a["id"])
    assert _writes(w) == []  # nothing was ever sent by a worker in these passes, and nothing re-sent


# =========================================================================================== E. scope
def test_e_services_and_other_locations_are_unaffected(loc2, w):
    loc2 = _with_plan(w, loc2)
    a = _ambiguous_a(w)
    s = _approved(w)  # a services fix on the same location: another field
    elsewhere = _description(w, "PRF_002", DESCRIPTION_B, owner=loc2["owner"], loc=loc2["loc"])
    run(w["client"], lambda: w["redis"].client.delete(f"ratelimit:gmb-fix-edits:{loc2['loc']}"))
    w["g"].apply_patch = True  # the other location's description write is applied normally
    _pass(w)  # both kinds on
    assert fix_row(w["client"], s["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 1
    assert fix_row(w["client"], elsewhere["id"]).status == "APPLIED"
    _assert_a_unresolved(w, a["id"])


# =========================================================================================== F. definitive outcomes
def test_f_a_definitive_rejection_creates_no_blocker(w):
    a = _description(w, "PRF_002", DESCRIPTION_A)
    w["g"].fix_errors["patch"].append(GoogleInvalidRequestError("bad", status_code=400, google_status="INVALID_ARGUMENT"))
    _p2(w)
    row = fix_row(w["client"], a["id"])
    assert row.status == "FAILED" and row.failure_code == "google_rejected" and not row.failure_retryable
    b = _description(w, "PRF_003", DESCRIPTION_B)  # same base
    _p2(w)
    assert fix_row(w["client"], b["id"]).status == "APPLIED"  # neither blocked nor superseded
    assert _writes(w) == ["validate", "patch", "validate", "patch"]


def test_f_a_rate_limited_write_changed_nothing_and_retries_normally(w):
    a = _description(w, "PRF_002", DESCRIPTION_A)
    w["g"].fix_errors["patch"].append(GoogleRateLimitedError("429"))
    _p2(w)
    row = fix_row(w["client"], a["id"])
    assert row.status == "APPROVED" and row.google_request_started_at is None  # a 429 applied nothing
    _due(w, a["id"])
    _p2(w)
    assert fix_row(w["client"], a["id"]).status == "APPLIED"
    assert _writes(w) == ["validate", "patch", "validate", "patch"]  # the retry: a fresh read, dry run and write


# =========================================================================================== more interactions
def test_a_failed_reconciliation_read_keeps_the_field_blocked(w):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)
    w["g"].fix_errors["read"].append(ExternalServiceException("503"))
    _due(w, a["id"])
    _p2(w)
    _assert_a_unresolved(w, a["id"])
    assert fix_row(w["client"], a["id"]).next_attempt_at > _now()  # read again later
    _assert_waiting(w, b["id"])
    assert _writes(w) == ["validate", "patch"]


def test_a_failed_read_back_right_after_the_write_keeps_the_field_blocked(w):
    a = _description(w, "PRF_002", DESCRIPTION_A)
    w["g"].fix_errors["read"].extend([None, ExternalServiceException("503")])  # pre-write read ok, read-back fails
    _p2(w)
    assert ("UNKNOWN", "readback_failed") in _events(w, a["id"])
    b = _description(w, "PRF_003", DESCRIPTION_B)
    _p2(w)
    _assert_waiting(w, b["id"])
    assert _writes(w) == ["validate", "patch"]


def test_a_post_write_comparison_failure_is_unverifiable_and_supersedes_the_waiting_fix(w, monkeypatch):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)

    original, failures = DescriptionFixKind.match, [FixFail("content_expired")]

    def broken_once(self, fix, observation):
        if failures and str(fix.id) == a["id"]:
            raise failures.pop()
        return original(self, fix, observation)

    monkeypatch.setattr(DescriptionFixKind, "match", broken_once)
    _due(w, a["id"])
    _p2(w)
    row = fix_row(w["client"], a["id"])
    assert row.status == "FAILED" and row.failure_code == "outcome_unverifiable_content_expired"
    _p2(w)
    _assert_waiting(w, b["id"])  # M2.4: A is W5 (unreadable, unresolved): B waits until A's gate (marker + 24 h) ...
    set_fix_as_maintenance(w["client"], a["id"], google_request_started_at=_now() - timedelta(hours=25))
    _p2(w)
    _assert_superseded(w, b["id"])  # ... and A may be on Google: B never overwrites it
    assert _writes(w) == ["validate", "patch"]


def test_content_expiry_never_resolves_the_ambiguity(w):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)
    set_fix(w["client"], a["id"], content_expires_at=_now() - timedelta(seconds=1))
    _due(w, a["id"])
    _p2(w)  # the sweep clears A's text; A is still judged by its durable hashes
    row = fix_row(w["client"], a["id"])
    assert row.content_cleared_at is not None and row.approved_value is None
    _assert_a_unresolved(w, a["id"])
    set_fix(w["client"], b["id"], content_expires_at=_now() - timedelta(seconds=1))
    _p2(w)
    row = fix_row(w["client"], b["id"])
    assert row.status == "EXPIRED" and row.failure_code is None  # the waiting fix expires, nothing sent
    assert _writes(w) == ["validate", "patch"]


def test_cancellation_and_account_deletion(w):
    a = _ambiguous_a(w)
    b = _description(w, "PRF_003", DESCRIPTION_B)
    refused = w["client"].post(f"{API}/fixes/{a['id']}/cancel", headers=_auth_header(w["owner"]),
                               json={"expected_version": fix_row(w["client"], a["id"]).version})
    assert refused.status_code == 409  # an UNKNOWN write can't be cancelled away
    _assert_a_unresolved(w, a["id"])
    _purge(w["client"], w["owner"])  # account deletion: every open fix of the location is cancelled
    assert {fix_row(w["client"], f).status for f in (a["id"], b["id"])} == {"CANCELLED"}
    assert fix_row(w["client"], a["id"]).google_request_started_at is not None  # the record still says "sent"
    _p2(w)
    assert _writes(w) == ["validate", "patch"]


def test_waiting_consumes_no_further_proposal_quota(w):
    a = _ambiguous_a(w)
    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_003")
    created = create(w["client"], w["owner"], action, source="AI")  # one AI proposal: one quota unit
    assert created.status_code == 201, created.text
    b = created.json()["data"]["fix"]
    assert w["client"].post(f"{API}/fixes/{b['id']}/approve", headers=_auth_header(w["owner"]), json={
        "expected_version": b["version"], "approved_value_hash": b["proposed_value_hash"], "consent": True},
    ).status_code == 200

    def units() -> int:
        async def _impl():
            async with database.session_scope() as session:
                return await session.scalar(select(func.count()).select_from(GmbAuditFix).where(
                    GmbAuditFix.gmb_location_id == uuid.UUID(w["loc"]), GmbAuditFix.ai_requested_at.is_not(None)))
        return run(w["client"], _impl)

    used = units()
    for _ in range(3):
        _due(w, a["id"])
        _p2(w)
    _assert_waiting(w, b["id"])
    assert units() == used and _writes(w) == ["validate", "patch"]
