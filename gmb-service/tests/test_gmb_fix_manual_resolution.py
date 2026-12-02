"""GMB-AUTOFIX M2.5: two-person manual resolution of W5 fixes, write-once audit protection and W5 retention safety.

A W5 fix's write may be on Google but can no longer be reconciled by reading (e.g. its account was deleted while the
outcome was UNKNOWN). Two DIFFERENT administrators, each authenticated by admin-service in a separate request, record
what was verified (`applied` | `not_applied`) through `POST /api/v1/internal/gmb/fixes/{id}/resolution`; the
database makes the record append-only and write-once. A resolution never calls Google and never claims or executes
the waiting fix: the worker does that later, with its own fresh read.

Runs on the disposable local Postgres (`gmbtest-m22-pg`) / Redis through the P2/P3 fix harness, with fake Google
clients. The teardown scrub needs `session_replication_role` (the disposable container's test role is a superuser):
the protection under test makes the rows otherwise undeletable — by design.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, exists, insert, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.config import get_settings
from app.db.session import database
from app.models.gmb_audit_fix import GmbAuditFix, GmbAuditFixEvent
from app.models.gmb_audit_fix_resolution import GmbAuditFixResolution
from app.models.gmb_location import GmbLocation
from app.services.fix.resolution import AdminActor, GmbFixResolutionService
from app.api.v1.internal_fix_resolutions import ResolutionApproveBody, ResolutionRequestBody
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import API, _auth_header, fix_row, run, set_fix, set_fix_as_maintenance
from tests.test_gmb_fix_cross_account import (  # noqa: F401 - `twins` / `w` are fixtures
    KINDS,
    PROFILE,
    V2_ONLY,
    _mutate_reads,
    _other_name,
    _add_event,
    _as,
    _deleted_pending,
    _deleted_unknown,
    _fix,
    _mine,
    _open_gate,
    _pending_on_google,
    _requeued_by_checked_claim,
    _reset_calls,
    _writes,
    twins,
)
from tests.test_gmb_fix_location_concurrency import _assert_superseded, _assert_waiting, _claim, _executor
from tests.test_gmb_services_fix_execution import BOTH, ORIGINAL, _due, _events, _pass, w  # noqa: F401

INTERNAL = "/api/v1/internal/gmb"
ALICE, BOB, CAROL = (str(uuid.uuid4()) for _ in range(3))


def _now() -> datetime:
    return datetime.now(timezone.utc)


# =========================================================================================== harness
async def _scrub_all() -> None:
    async with database.session_scope() as session:
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(delete(GmbAuditFixResolution))
        await session.execute(update(GmbAuditFix).where(GmbAuditFix.manual_resolution.is_not(None)).values(
            manual_resolution=None, manual_resolved_at=None, manual_requested_by=None, manual_approved_by=None,
            manual_evidence_ref=None, manual_observed_at=None, manual_reason=None))


@pytest.fixture()
def res(w, twins):
    """Requested after `w` and `twins`, so its teardown (the scrub) runs before they delete their locations."""
    yield w
    run(w["client"], _scrub_all)


def _headers(admin: str | None, *, credential: str | None = None, identity: str | None = "admin-service",
             action_id: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {credential or get_settings().admin_service_credential}"}
    if identity is not None:
        headers["X-Admin-Service-Identity"] = identity
    if admin is not None:
        headers["X-Admin-User-ID"] = admin
    if action_id is not None:
        headers["X-Admin-Action-ID"] = action_id
    return headers


def _post(w, fix_id: str, body: dict, admin: str | None = ALICE, **header_kw):
    return w["client"].post(f"{INTERNAL}/fixes/{fix_id}/resolution", json=body, headers=_headers(admin, **header_kw))


def _request_body(outcome: str = "not_applied", **over) -> dict:
    body = {"action": "request", "outcome": outcome, "evidence_method": "google_support_case",
            "evidence_ref": "GCASE-4821.7", "observed_at": _now().isoformat(), "reason": "google_support_confirmed"}
    body.update(over)
    return body


def _request(w, fix_id: str, outcome: str = "not_applied", admin: str = ALICE, **over) -> str:
    done = _post(w, fix_id, _request_body(outcome, **over), admin)
    assert done.status_code == 201, done.text
    return done.json()["data"]["fix"]["open_request"]["id"]


def _approve(w, fix_id: str, request_id: str, outcome: str = "not_applied", admin: str = BOB):
    return _post(w, fix_id, {"action": "approve", "request_id": request_id, "outcome": outcome}, admin)


def _resolve(w, fix_id: str, outcome: str = "not_applied") -> dict:
    request_id = _request(w, fix_id, outcome)
    done = _approve(w, fix_id, request_id, outcome)
    assert done.status_code == 201, done.text
    return done.json()["data"]["fix"]


def _code(response) -> str | None:
    errors = (response.json() or {}).get("errors") or []
    return errors[0].get("code") if errors else None


def _history(w, fix_id: str) -> list[tuple[str, str]]:
    async def _impl():
        async with database.session_scope() as session:
            rows = await session.scalars(select(GmbAuditFixResolution).where(
                GmbAuditFixResolution.fix_id == uuid.UUID(fix_id)).order_by(GmbAuditFixResolution.created_at))
            return [(r.action, str(r.admin_user_id)) for r in rows]
    return run(w["client"], _impl)


async def _sql(statement, **params):
    async with database.session_scope() as session:
        result = await session.execute(text(statement) if isinstance(statement, str) else statement, params)
        return result.all() if result.returns_rows else None


def _db(w, statement, **params):
    return run(w["client"], lambda: _sql(statement, **params))


def _unverifiable(w, kind: str = "P3") -> dict:
    """Our own fix, written and then FAILED outcome_unverifiable (W5, unknown-origin)."""
    fix = _mine(w, kind)
    _as(w, fix["id"], "FAILED", failure_code="outcome_unverifiable_content_expired", completed_at=_now(),
        came_from="UNKNOWN")
    return fix


# =========================================================================================== authorization
@pytest.mark.parametrize("headers", [
    {},
    {"credential": "wrong-credential"},
    {"identity": None},
    {"identity": "auth-service"},
    {"admin": None},
    {"admin": "not-a-uuid"},
], ids=["no_credential", "wrong_credential", "no_identity", "wrong_identity", "no_admin", "bad_admin"])
def test_every_route_requires_admin_services_credential_and_an_admin_identity(res, twins, headers):
    a, _ = _deleted_unknown(res, twins, "P3")
    admin = headers.pop("admin", ALICE)
    if not headers and admin == ALICE:
        given = {}  # no Authorization at all
    else:
        given = _headers(admin, **headers)
    for method, url, body in (("POST", f"{INTERNAL}/fixes/{a['id']}/resolution", _request_body()),
                              ("GET", f"{INTERNAL}/fixes/{a['id']}/resolution", None),
                              ("GET", f"{INTERNAL}/fix-resolutions", None)):
        response = res["client"].request(method, url, json=body, headers=given)
        assert response.status_code == 401, (method, url, response.text)
    assert _history(res, a["id"]) == []


def test_an_owner_token_never_reaches_the_internal_routes(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    response = res["client"].post(f"{INTERNAL}/fixes/{a['id']}/resolution", json=_request_body(),
                                  headers=_auth_header(res["owner"]))
    assert response.status_code == 401 and _history(res, a["id"]) == []


def test_administrator_identities_can_never_come_from_the_body(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    for extra in ({"requested_by": BOB}, {"approved_by": BOB}, {"admin_user_id": BOB}):
        assert _post(res, a["id"], _request_body(**extra)).status_code == 422
    request_id = _request(res, a["id"])
    sneaky = _post(res, a["id"], {"action": "approve", "request_id": request_id, "outcome": "not_applied",
                                  "approved_by": BOB}, ALICE)
    assert sneaky.status_code == 422 and fix_row(res["client"], a["id"]).manual_resolution is None


# =========================================================================================== eligibility
def test_an_unknown_fix_is_not_found(res):
    assert _post(res, str(uuid.uuid4()), _request_body()).status_code == 404


@pytest.mark.parametrize("state", ["approved", "unknown_live", "write_not_applied", "applied", "rejected_write"])
def test_only_an_unresolved_w5_fix_can_be_resolved(res, state):
    fix = _mine(res, "P3")
    if state == "unknown_live":
        _as(res, fix["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))
    elif state == "write_not_applied":
        _as(res, fix["id"], "FAILED", failure_code="write_not_applied", completed_at=_now(), came_from="UNKNOWN")
    elif state == "applied":
        _as(res, fix["id"], "APPLIED", completed_at=_now(), applied_at=_now())
    elif state == "rejected_write":
        _as(res, fix["id"], "FAILED", failure_code="google_rejected", completed_at=_now(), came_from="EXECUTING")
    refused = _post(res, fix["id"], _request_body())
    assert refused.status_code == 409 and _code(refused) == "FIX_NOT_UNRESOLVED_WRITE"
    assert _history(res, fix["id"]) == []


@pytest.mark.parametrize("w5", ["cancelled_from_unknown", "failed_from_pending", "outcome_unverifiable",
                                "pending_review_timeout"])
def test_every_kind_of_w5_fix_can_be_resolved(res, twins, w5):
    if w5 == "cancelled_from_unknown":
        a, _ = _deleted_unknown(res, twins, "P3")
    elif w5 == "failed_from_pending":
        a, _ = _deleted_pending(res, twins, "P3", deadline=_now() + timedelta(days=3))
    elif w5 == "outcome_unverifiable":
        a = _unverifiable(res)
    else:
        a = _mine(res, "P3")
        _as(res, a["id"], "FAILED", failure_code="pending_review_timeout", completed_at=_now(),
            pending_recheck_until=_now() - timedelta(seconds=1), came_from="ACCEPTED_PENDING_GOOGLE")
    view = _resolve(res, a["id"])
    assert view["resolution"]["outcome"] == "not_applied" and view["unresolved_write"] is False


# =========================================================================================== two people
def test_the_requester_can_never_approve_their_own_request(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"], admin=ALICE)
    refused = _approve(res, a["id"], request_id, admin=ALICE)
    assert refused.status_code == 409 and _code(refused) == "SAME_ADMINISTRATOR"
    assert fix_row(res["client"], a["id"]).manual_resolution is None


def test_the_database_refuses_a_self_approval_and_a_second_open_request(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"], admin=ALICE)
    row = dict(fix_id=uuid.UUID(a["id"]), request_id=uuid.UUID(request_id), action="approved",
               admin_user_id=uuid.UUID(ALICE), outcome="not_applied")
    with pytest.raises((IntegrityError, DBAPIError)):
        _db(res, insert(GmbAuditFixResolution).values(id=uuid.uuid4(), **row))
    second = uuid.uuid4()
    with pytest.raises((IntegrityError, DBAPIError)):
        _db(res, insert(GmbAuditFixResolution).values(
            id=second, request_id=second, fix_id=uuid.UUID(a["id"]), action="requested",
            admin_user_id=uuid.UUID(BOB), outcome="applied", evidence_method="google_support_case",
            evidence_ref="GCASE-1", observed_at=_now(), reason="other_request"))
    assert _history(res, a["id"]) == [("requested", ALICE)]


def test_the_approver_must_confirm_the_requested_outcome(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"], "not_applied")
    refused = _approve(res, a["id"], request_id, "applied")
    assert refused.status_code == 409 and _code(refused) == "RESOLUTION_OUTCOME_MISMATCH"


# =========================================================================================== evidence
@pytest.mark.parametrize("over", [
    {"outcome": "maybe"}, {"outcome": "APPLIED"}, {"evidence_method": "phone_call"}, {"evidence_method": None},
    {"evidence_ref": "The owner says the text now reads ..."}, {"evidence_ref": "https://example.com/x"},
    {"evidence_ref": "ab"}, {"evidence_ref": "-SUP-1"}, {"evidence_ref": "SUP-1\n"}, {"reason": "Owner said so"},
    {"reason": "x"}, {"observed_at": "2026-12-01T10:00:00"}, {"observed_at": "yesterday"}, {"observed_at": None},
    {"unexpected": "field"},
], ids=lambda o: "-".join(f"{k}={str(v)[:12]}" for k, v in o.items()))
def test_malformed_evidence_is_refused(res, twins, over):
    a, _ = _deleted_unknown(res, twins, "P3")
    assert _post(res, a["id"], _request_body(**over)).status_code == 422
    assert _history(res, a["id"]) == []


@pytest.mark.parametrize("when,code", [("future", "OBSERVED_IN_FUTURE"), ("before_write", "OBSERVED_BEFORE_WRITE")])
def test_the_observation_must_follow_the_write_and_precede_the_request(res, twins, when, code):
    a, _ = _deleted_unknown(res, twins, "P3")
    marker = fix_row(res["client"], a["id"]).google_request_started_at
    observed = _now() + timedelta(hours=1) if when == "future" else marker - timedelta(minutes=1)
    refused = _post(res, a["id"], _request_body(observed_at=observed.isoformat()))
    assert refused.status_code == 422 and code in refused.text


def test_an_invalid_admin_action_id_is_refused(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    assert _post(res, a["id"], _request_body(), action_id="bad id with spaces").status_code == 422
    ok = _post(res, a["id"], _request_body(), action_id="op-2026.12.02:7")
    assert ok.status_code == 201 and ok.json()["data"]["fix"]["open_request"]["admin_action_id"] == "op-2026.12.02:7"


# =========================================================================================== not_applied
@pytest.mark.parametrize("kind", KINDS)
def test_not_applied_releases_the_profile_and_the_waiting_fix_makes_its_own_fresh_read(res, twins, kind):
    a, b = _deleted_unknown(res, twins, kind)  # unknown-origin W5, gate closed (marker + 24 h)
    request_id = _request(res, a["id"], "not_applied")
    _pass(res)
    _assert_waiting(res, b["id"])  # a request alone releases nothing
    _reset_calls(res)
    done = _approve(res, a["id"], request_id, "not_applied")
    assert done.status_code == 201
    assert _writes(res) == [] and res["g"].fix_calls == [] and res["g"].svc_calls == []  # no Google call
    _assert_waiting(res, b["id"])  # the resolution itself claims and executes nothing
    row = fix_row(res["client"], a["id"])
    assert row.status == "CANCELLED" and row.manual_resolution == "not_applied"
    assert row.manual_requested_by == uuid.UUID(ALICE) and row.manual_approved_by == uuid.UUID(BOB)
    assert ("CANCELLED", "manual_resolution_not_applied") in _events(res, a["id"])
    _pass(res)  # the worker claims B; B reads Google itself and writes
    assert fix_row(res["client"], b["id"]).status == "APPLIED"
    assert any(k in ("patch", "write") for k in _writes(res))
    assert ("STALE", "base_superseded") not in _events(res, b["id"])


@pytest.mark.parametrize("kind", KINDS)
def test_not_applied_never_supersedes_even_a_base_seen_before_the_write_ended(res, twins, kind):
    """Without the resolution, B (base seen BEFORE A became unreadable) would go STALE once A's gate opens: A "may be
    applied". Verified not applied, A no longer replaces anything — B proceeds on its own fresh read."""
    a, b = _deleted_unknown(res, twins, kind, b_before_deletion=True)
    _resolve(res, a["id"], "not_applied")
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "APPLIED" and ("STALE", "base_superseded") not in _events(res, b["id"])


def test_not_applied_never_clears_another_blocker(res, twins):
    a, b = _deleted_unknown(res, twins, "P3")
    other = twins()
    c = _fix(res, "P3", other["owner"], other["loc"], 3)
    _as(res, c["id"], "UNKNOWN", next_attempt_at=_now() + timedelta(days=1))  # a live, unrelated unresolved write
    _resolve(res, a["id"], "not_applied")
    assert _claim(res) == []
    _assert_waiting(res, b["id"])


# =========================================================================================== M3: post-resolution gate
# Owner decision (M3): after `not_applied`, the pending-edits safety check stays until a FRESH read shows
# `hasPendingEdits` EXPLICITLY false; an absent flag is not enough. Then the gate is recorded cleared, once.
def _not_applied(res, twins, kind):
    a, b = _deleted_unknown(res, twins, kind)
    _resolve(res, a["id"], "not_applied")
    return a, b


def _drop_pending_flag(raw):
    raw["metadata"].pop("hasPendingEdits", None)  # `metadata` present, the flag itself absent
    return raw


def _gate(res, fix_id: str) -> str | None:
    view = res["client"].get(f"{INTERNAL}/fixes/{fix_id}/resolution", headers=_headers(ALICE)).json()["data"]
    return view["pending_gate"]


def _gate_open_in_sql(res, fix_id: str) -> bool:
    from app.services.fix.executor import _post_resolution_gate

    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(exists().where(GmbAuditFix.id == uuid.UUID(fix_id),
                                                              _post_resolution_gate(GmbAuditFix))))
    return bool(run(res["client"], _impl))


@pytest.mark.parametrize("kind", KINDS)
def test_m3_pending_edits_after_not_applied_hold_the_write_across_restarts_without_attempts(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    _pending_on_google(res, kind, True)
    _reset_calls(res)
    _pass(res)
    _requeued_by_checked_claim(res, b["id"], "checked_claim_pending_edits")  # APPROVED, attempt 0, no marker
    assert _writes(res) == [] and _gate(res, a["id"]) == "open"
    for _ in range(2):  # a worker restart: every new pass (new session, new executor) meets the same gate
        _due(res, b["id"])
        _pass(res)
        _requeued_by_checked_claim(res, b["id"], "checked_claim_pending_edits")
    assert _writes(res) == [] and ("CANCELLED", "pending_gate_cleared") not in _events(res, a["id"])
    _pending_on_google(res, kind, False)  # Google now says, explicitly, no pending edits
    _due(res, b["id"])
    _pass(res)
    assert fix_row(res["client"], b["id"]).status == "APPLIED"
    assert _events(res, a["id"]).count(("CANCELLED", "pending_gate_cleared")) == 1
    assert _gate(res, a["id"]) == "cleared" and not _gate_open_in_sql(res, a["id"])  # cleared for good


@pytest.mark.parametrize("kind", KINDS)
def test_m3_an_absent_pending_flag_is_not_enough_after_not_applied(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    _mutate_reads(res, kind, _drop_pending_flag)
    _reset_calls(res)
    _pass(res)
    _requeued_by_checked_claim(res, b["id"], "post_resolution_pending_unconfirmed")
    assert _writes(res) == [] and _gate(res, a["id"]) == "open"


@pytest.mark.parametrize("kind", KINDS)
def test_m3_an_explicit_false_clears_the_gate_once_and_lets_the_ordinary_execution_write(res, twins, kind):
    a, b = _not_applied(res, twins, kind)  # the fakes report `hasPendingEdits: false` explicitly
    _reset_calls(res)
    _pass(res)
    assert fix_row(res["client"], b["id"]).status == "APPLIED"
    assert any(k in ("patch", "write") for k in _writes(res))
    assert _events(res, a["id"]).count(("CANCELLED", "pending_gate_cleared")) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_m3_a_base_changed_while_pending_makes_the_waiting_fix_stale(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    if kind == "P2":
        res["g"].set_description("Someone else's text on Google.", pending=True)
    else:
        res["g"].service_items = copy.deepcopy(ORIGINAL)[:-1]
        _pending_on_google(res, kind, True)
    _reset_calls(res)
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "STALE" and row.failure_code == "google_value_changed" and _writes(res) == []
    assert _gate(res, a["id"]) == "open"  # a STALE verdict never clears the gate


@pytest.mark.parametrize("kind", KINDS)
def test_m3_a_failed_or_misidentified_read_writes_nothing_and_keeps_the_gate(res, twins, kind):
    a, b = _not_applied(res, twins, kind)
    if kind == "P2":
        res["g"].fix_errors["read"].append(ExternalServiceException("503"))
    else:
        res["g"].read_errors.append(ExternalServiceException("503"))
    _reset_calls(res)
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "APPROVED" and row.google_request_started_at is None and _writes(res) == []
    attempts = row.attempt_count  # a failed READ is retried with backoff and counts, as it always has
    _mutate_reads(res, kind, _other_name)  # the read now names another profile: ambiguous, never clear
    _due(res, b["id"])
    _pass(res)
    row = fix_row(res["client"], b["id"])
    assert row.status == "APPROVED" and row.google_request_started_at is None
    assert row.attempt_count == attempts  # the ambiguous checked read uses no attempt
    assert _events(res, b["id"])[-1] == ("APPROVED", "checked_claim_ambiguous")
    assert _writes(res) == [] and _gate(res, a["id"]) == "open"


@pytest.mark.parametrize("kind", KINDS)
def test_m3_another_unresolved_w5_write_still_blocks_after_a_not_applied_resolution(res, twins, kind):
    a, b = _not_applied(res, twins, kind)  # A: another account, same profile and field, resolved not_applied
    other = twins()
    c = _fix(res, kind, other["owner"], other["loc"], 3)  # C: a third account, same profile and field ...
    _as(res, c["id"], "FAILED", failure_code="outcome_unverifiable_content_expired", completed_at=_now(),
        came_from="UNKNOWN")  # ... whose write is W5 and unresolved (gate closed)
    _reset_calls(res)
    _pass(res)
    _assert_waiting(res, b["id"])  # held at the claim by C, across accounts; nothing read, nothing written
    assert res["g"].fix_calls == [] and res["g"].svc_calls == []


# =========================================================================================== applied
@pytest.mark.parametrize("kind", KINDS)
def test_applied_supersedes_a_base_seen_before_the_observation_and_writes_nothing(res, twins, kind):
    a, b = _deleted_unknown(res, twins, kind)  # B's base was seen AFTER A became unreadable ...
    _resolve(res, a["id"], "applied")  # ... but BEFORE the operator saw A's value live
    _reset_calls(res)
    _pass(res)
    _assert_superseded(res, b["id"])
    assert res["g"].fix_calls == [] and res["g"].svc_calls == []
    assert fix_row(res["client"], a["id"]).status == "CANCELLED"  # nothing re-sent, nothing created
    assert ("CANCELLED", "manual_resolution_applied") in _events(res, a["id"])


@pytest.mark.parametrize("kind", KINDS)
def test_applied_lets_a_proposal_made_after_the_observation_proceed_on_its_own_read(res, twins, kind):
    a, b = _deleted_unknown(res, twins, kind)
    _resolve(res, a["id"], "applied")
    set_fix(res["client"], b["id"], status="REJECTED", next_attempt_at=None)  # the owner moved on
    c = _mine(res, kind, 3)  # proposed after the applied value was observed
    _pass(res)
    assert fix_row(res["client"], c["id"]).status == "APPLIED"


# =========================================================================================== idempotency, conflicts
def test_identical_repeats_are_idempotent_and_conflicts_are_refused(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    body = _request_body("not_applied")
    first = _post(res, a["id"], body, ALICE)
    again = _post(res, a["id"], body, ALICE)
    assert first.status_code == 201 and again.status_code == 200 and again.json()["data"]["created"] is False
    request_id = first.json()["data"]["fix"]["open_request"]["id"]
    for admin, changed in ((BOB, body), (ALICE, {**body, "evidence_ref": "GCASE-OTHER"})):
        conflict = _post(res, a["id"], changed, admin)
        assert conflict.status_code == 409 and _code(conflict) == "RESOLUTION_REQUEST_PENDING"
    approved = _approve(res, a["id"], request_id)
    repeat = _approve(res, a["id"], request_id)
    assert approved.status_code == 201 and repeat.status_code == 200 and repeat.json()["data"]["created"] is False
    assert _post(res, a["id"], body, ALICE).status_code == 200  # the approved request, repeated: no change
    for attempt in (_post(res, a["id"], _request_body("applied"), CAROL),
                    _approve(res, a["id"], request_id, admin=CAROL),
                    _post(res, a["id"], {"action": "reject", "request_id": request_id, "reason": "too_late"}, CAROL)):
        assert attempt.status_code == 409 and _code(attempt) == "FIX_ALREADY_RESOLVED"
    assert _history(res, a["id"]) == [("requested", ALICE), ("approved", BOB)]


def test_a_rejected_request_can_be_replaced_but_never_approved(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"], "applied")
    reject = {"action": "reject", "request_id": request_id, "reason": "wrong_outcome"}
    assert _post(res, a["id"], reject, BOB).status_code == 201
    assert _post(res, a["id"], reject, BOB).status_code == 200  # idempotent
    closed = _approve(res, a["id"], request_id, "applied")
    assert closed.status_code == 409 and _code(closed) == "RESOLUTION_REQUEST_CLOSED"
    assert fix_row(res["client"], a["id"]).manual_resolution is None
    second = _request(res, a["id"], "not_applied", admin=BOB)
    assert _approve(res, a["id"], second, "not_applied", admin=ALICE).status_code == 201
    assert _history(res, a["id"]) == [("requested", ALICE), ("rejected", BOB), ("requested", BOB),
                                      ("approved", ALICE)]


def test_any_resolver_may_reject_an_open_request_including_its_own_requester(res, twins):
    """The rejection rule as implemented (runbook §3.3): any administrator holding the resolve permission may close
    an open request — a third administrator, or the requester withdrawing it. A rejection resolves nothing."""
    a, _ = _deleted_unknown(res, twins, "P3")
    first = _request(res, a["id"], "applied", admin=ALICE)
    by_third = _post(res, a["id"], {"action": "reject", "request_id": first, "reason": "wrong_evidence"}, CAROL)
    assert by_third.status_code == 201
    second = _request(res, a["id"], "not_applied", admin=ALICE)
    by_requester = _post(res, a["id"], {"action": "reject", "request_id": second, "reason": "withdrawn"}, ALICE)
    assert by_requester.status_code == 201
    assert _history(res, a["id"]) == [("requested", ALICE), ("rejected", CAROL), ("requested", ALICE),
                                      ("rejected", ALICE)]
    row = fix_row(res["client"], a["id"])
    assert row.manual_resolution is None and row.status == "CANCELLED"  # still an unresolved W5 fix


async def _lock_waiters() -> int:
    async with database.session_scope() as session:
        return int(await session.scalar(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' "
            "AND pid <> pg_backend_pid()")))


def _contend(res, monkeypatch, fix_id: str, calls) -> list[str]:
    """Runs `calls` ((admin, body), (admin, body)) at the same time, each in its own session and transaction, and
    FORCES the overlap: both wait at a barrier just before the fix row lock; the one that gets the lock then waits,
    inside its transaction, until the other is OBSERVED blocked on that lock (pg_stat_activity), and only then goes
    on. Bounded by timeouts so a regression can never hang the suite."""
    barrier, holder = asyncio.Barrier(2), []
    original_act, original_history = GmbFixResolutionService.act, GmbFixResolutionService._history

    async def act(self, **kw):
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return await original_act(self, **kw)

    async def history(self, fix_id_):
        if not holder:  # the lock holder, right after taking the row lock
            holder.append(True)
            for _ in range(200):
                if await _lock_waiters() >= 1:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the other transaction never queued on the fix row lock")
        return await original_history(self, fix_id_)

    monkeypatch.setattr(GmbFixResolutionService, "act", act)
    monkeypatch.setattr(GmbFixResolutionService, "_history", history)

    async def both():
        async def one(admin, body):
            async with database.session_scope() as session:
                try:
                    _, created = await GmbFixResolutionService(session).act(
                        fix_id=uuid.UUID(fix_id), actor=AdminActor(admin, None), body=body)
                    return "created" if created else "repeat"
                except Exception as exc:  # noqa: BLE001
                    return type(exc).__name__
        return await asyncio.wait_for(asyncio.gather(*(one(admin, body) for admin, body in calls)), timeout=30)

    try:
        return run(res["client"], both)
    finally:
        monkeypatch.setattr(GmbFixResolutionService, "act", original_act)
        monkeypatch.setattr(GmbFixResolutionService, "_history", original_history)


def test_two_approvers_at_the_same_time_record_exactly_one_resolution(res, twins, monkeypatch):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"])
    approve = ResolutionApproveBody(action="approve", request_id=uuid.UUID(request_id), outcome="not_applied")
    outcomes = _contend(res, monkeypatch, a["id"], [(BOB, approve), (CAROL, approve)])
    assert sorted(outcomes) == ["ConflictException", "created"]
    history = _history(res, a["id"])
    approvals = [admin for action, admin in history if action == "approved"]
    assert len(approvals) == 1 and approvals[0] in (BOB, CAROL)
    row = fix_row(res["client"], a["id"])  # the summary is exactly the one stored approval
    assert row.manual_resolution == "not_applied" and str(row.manual_approved_by) == approvals[0]
    assert str(row.manual_requested_by) == ALICE


def test_two_requesters_at_the_same_time_open_exactly_one_request(res, twins, monkeypatch):
    a, _ = _deleted_unknown(res, twins, "P3")
    outcomes = _contend(res, monkeypatch, a["id"], [
        (ALICE, ResolutionRequestBody(**_request_body("applied"))),
        (BOB, ResolutionRequestBody(**_request_body("not_applied")))])
    assert sorted(outcomes) == ["ConflictException", "created"]
    history = _history(res, a["id"])
    assert len(history) == 1 and history[0][0] == "requested" and history[0][1] in (ALICE, BOB)
    assert fix_row(res["client"], a["id"]).manual_resolution is None


# =========================================================================================== atomicity
def test_a_failure_inside_the_approval_leaves_nothing_behind(res, twins, monkeypatch):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"])
    original = GmbFixResolutionService._event

    def broken(self, fix, code):
        if code.startswith("manual_resolution_not_applied"):
            raise RuntimeError("crash after the approval row and the summary were written")
        return original(self, fix, code)

    monkeypatch.setattr(GmbFixResolutionService, "_event", broken)
    with pytest.raises(RuntimeError):
        _approve(res, a["id"], request_id)
    monkeypatch.setattr(GmbFixResolutionService, "_event", original)
    assert fix_row(res["client"], a["id"]).manual_resolution is None
    assert _history(res, a["id"]) == [("requested", ALICE)]  # the request is still open ...
    assert _approve(res, a["id"], request_id).status_code == 201  # ... and can still be approved


def test_the_database_refuses_an_approval_without_its_summary_and_a_summary_without_its_approval(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    request_id = _request(res, a["id"])
    with pytest.raises((IntegrityError, DBAPIError)):  # deferred: fails at COMMIT
        _db(res, insert(GmbAuditFixResolution).values(
            id=uuid.uuid4(), fix_id=uuid.UUID(a["id"]), request_id=uuid.UUID(request_id), action="approved",
            admin_user_id=uuid.UUID(BOB), outcome="not_applied"))
    now = _now()
    with pytest.raises((IntegrityError, DBAPIError)):
        set_fix(res["client"], a["id"], manual_resolution="not_applied", manual_resolved_at=now,
                manual_requested_by=uuid.UUID(ALICE), manual_approved_by=uuid.UUID(BOB),
                manual_evidence_ref="GCASE-4821.7", manual_observed_at=now - timedelta(minutes=1),
                manual_reason="google_support_confirmed")
    assert fix_row(res["client"], a["id"]).manual_resolution is None
    assert _history(res, a["id"]) == [("requested", ALICE)]


# =========================================================================================== write-once
def test_a_recorded_resolution_and_its_history_are_immutable_even_to_direct_sql(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    _resolve(res, a["id"], "not_applied")
    for values in ({"manual_reason": "edited_later"}, {"manual_resolution": "applied"},
                   {"manual_approved_by": uuid.UUID(CAROL)}, {"manual_resolution": None}):
        with pytest.raises((IntegrityError, DBAPIError)):
            set_fix(res["client"], a["id"], **values)
    for statement in ("update gmb.gmb_audit_fix_resolutions set reason = 'edited' where fix_id = :f",
                      "delete from gmb.gmb_audit_fix_resolutions where fix_id = :f",
                      "truncate gmb.gmb_audit_fix_resolutions",
                      "delete from gmb.gmb_audit_fixes where id = :f",
                      "delete from gmb.gmb_locations where id = (select gmb_location_id from gmb.gmb_audit_fixes "
                      "where id = :f)"):
        with pytest.raises((IntegrityError, DBAPIError)):
            _db(res, statement, f=uuid.UUID(a["id"]))
    row = fix_row(res["client"], a["id"])
    assert row.manual_resolution == "not_applied" and row.manual_reason == "google_support_confirmed"
    assert _history(res, a["id"]) == [("requested", ALICE), ("approved", BOB)]
    set_fix(res["client"], a["id"], next_attempt_at=None)  # other columns of the fix stay writable


def test_a_fix_with_only_an_open_request_cannot_be_deleted_either(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    _request(res, a["id"])
    with pytest.raises((IntegrityError, DBAPIError)):
        _db(res, "delete from gmb.gmb_audit_fixes where id = :f", f=uuid.UUID(a["id"]))


# =========================================================================================== retention
def _sweep(w, settings=BOTH):
    async def _impl():
        async with database.session_scope() as session:
            return await _executor(session, w, settings).sweep()
    return run(w["client"], _impl)


def _expire(w, fix_id: str) -> None:
    set_fix(w["client"], fix_id, content_expires_at=_now() - timedelta(days=400),
            metadata_expires_at=_now() - timedelta(days=1))


def _exists(w, fix_id: str) -> bool:
    return fix_row(w["client"], fix_id) is not None


@pytest.mark.parametrize("kind", KINDS)
def test_an_unresolved_w5_fix_keeps_its_coordination_metadata_past_every_retention_limit(res, twins, kind):
    a, b = _deleted_unknown(res, twins, kind)
    before = fix_row(res["client"], a["id"])
    ordinary = _mine(res, kind, 3)
    _as(res, ordinary["id"], "FAILED", failure_code="write_not_applied", completed_at=_now(), came_from="UNKNOWN")
    for fix_id in (a["id"], ordinary["id"]):
        _expire(res, fix_id)
    _sweep(res)
    assert not _exists(res, ordinary["id"])  # an ordinary finished fix: its metadata expires as before
    after = fix_row(res["client"], a["id"])
    assert after is not None and after.content_cleared_at is not None  # Content goes, coordination stays:
    assert after.before_value is None and after.approved_value is None
    for column in ("resource_key", "resource_key_version", "fix_kind", "update_mask", "status", "failure_code",
                   "google_request_started_at", "pending_recheck_until", "before_hash", "completed_at"):
        assert getattr(after, column) == getattr(before, column), column
    assert ("CANCELLED", "ACCOUNT_DELETED") in _events(res, a["id"])  # the event that makes it W5
    _pass(res)
    _assert_waiting(res, b["id"])  # ... so it still holds the field: no release by age


def test_a_pending_origin_w5_fix_keeps_its_deadline_and_still_blocks_after_expiry(res, twins):
    a, b = _deleted_pending(res, twins, "P3", deadline=_now() + timedelta(days=3))
    _expire(res, a["id"])
    _sweep(res)
    row = fix_row(res["client"], a["id"])
    assert row is not None and row.pending_recheck_until is not None
    _pass(res)
    _assert_waiting(res, b["id"])


@pytest.mark.parametrize("step", ["requested", "resolved"])
def test_resolution_evidence_is_never_swept(res, twins, step):
    a, _ = _deleted_unknown(res, twins, "P3")
    if step == "requested":
        _request(res, a["id"])
    else:
        _resolve(res, a["id"], "not_applied")
    _expire(res, a["id"])
    _sweep(res)
    assert _exists(res, a["id"]) and len(_history(res, a["id"])) == (1 if step == "requested" else 2)


def _key_versions(res) -> dict[str, int]:
    listed = res["client"].get(f"{INTERNAL}/fix-resolutions", headers=_headers(ALICE))
    assert listed.status_code == 200, listed.text
    return {v["version"]: v["fixes"] for v in listed.json()["data"]["key_versions_in_use"]}


def _all_stored_versions(res) -> dict[str, int]:
    rows = _db(res, "select resource_key_version, count(*) from gmb.gmb_audit_fixes "
                    "where resource_key_version is not null group by 1")
    return {f"v{v}": n for v, n in rows}


def test_a_retained_record_keeps_its_key_version_required(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")  # keyed v1
    _expire(res, a["id"])
    _sweep(res)
    assert "v1" in _key_versions(res)
    s = _mine(res, "P2", 2)
    assert _claim(res, V2_ONLY) == []  # v1 can't be retired while the record needs it: claims stop
    assert fix_row(res["client"], s["id"]).status == "APPROVED"


@pytest.mark.parametrize("holder", ["APPROVED", "PROPOSED", "EXECUTING", "UNKNOWN", "APPLIED", "STALE", "resolved",
                                    "retained_w5"])
def test_the_key_version_report_lists_every_version_claims_require(res, twins, holder):
    """L5: the report uses the claims' own scope — EVERY stored version on any retained fix — so a version held only
    by an ordinary fix is listed too, and an unlisted version is carried by no fix at all."""
    from tests.test_gmb_fix_cross_account import ROTATED, _rekey

    if holder in ("resolved", "retained_w5"):
        fix, _ = _deleted_unknown(res, twins, "P3")
        if holder == "resolved":
            _resolve(res, fix["id"], "not_applied")
        else:
            _expire(res, fix["id"])
            _sweep(res)
        # Its key under v2: privileged maintenance, the record's coordination columns are frozen.
        from app.services.fix.resource_key import ResourceKeyring
        key = ResourceKeyring.from_settings(ROTATED).current_key(PROFILE)
        set_fix_as_maintenance(res["client"], fix["id"], resource_key=key.digest, resource_key_version=2)
    else:
        fix = _mine(res, "P3")
        if holder != "APPROVED":
            set_fix(res["client"], fix["id"], status=holder, next_attempt_at=None,
                    **({"claim_token": uuid.uuid4(), "claimed_at": _now()} if holder == "EXECUTING" else {}))
        _rekey(res, fix["id"], ROTATED)  # the only fix keyed v2
    candidate = _mine(res, "P2")  # an ordinary, claimable description fix (keyed v1)
    listed = _key_versions(res)
    assert listed == _all_stored_versions(res) and listed.get("v2") == 1  # same scope as the claims
    assert _claim(res, V2_ONLY) == []  # v1 (other rows) missing: fail closed
    assert _claim(res, BOTH) == []  # v2 missing: fail closed — the listed version really is required
    assert fix_row(res["client"], candidate["id"]).status == "APPROVED"
    if holder != "EXECUTING":  # (an EXECUTING fix of the location holds every field)
        assert _claim(res, ROTATED) != []  # every listed version loaded: claims resume


# =========================================================================================== visibility
def test_administrators_can_list_each_state_and_owners_see_nothing(res, twins):
    a, _ = _deleted_unknown(res, twins, "P3")
    pending = _unverifiable(res, "P2")
    resolved = _unverifiable(res, "P3")
    _request(res, pending["id"])
    _resolve(res, resolved["id"], "applied")
    _add_event(res, a["id"], "CANCELLED", "CANCELLED", "manual_resolution_required")

    def ids(state):
        got = res["client"].get(f"{INTERNAL}/fix-resolutions", params={"state": state}, headers=_headers(ALICE))
        assert got.status_code == 200, got.text
        return {item["fix_id"]: item for item in got.json()["data"]["items"]}

    assert set(ids("unresolved")) >= {a["id"]} and pending["id"] not in ids("unresolved")
    assert pending["id"] in ids("awaiting_approval") and resolved["id"] in ids("resolved")
    item = ids("all")[a["id"]]
    assert item["unresolved_write"] is True and item["escalated"] is True and item["origin"] == "unknown"
    assert item["gate_open"] is False and item["age_seconds"] >= 0 and item["escalation_at"]
    digest = fix_row(res["client"], a["id"]).resource_key  # the stored key itself is never shown (its version is)
    assert digest not in str(item) and "before_value" not in str(item) and item["resource_key_version"] == "v1"
    detail = res["client"].get(f"{INTERNAL}/fixes/{resolved['id']}/resolution", headers=_headers(BOB)).json()["data"]
    assert detail["resolution"]["evidence_ref"] == "GCASE-4821.7"
    assert [h["action"] for h in detail["history"]] == ["requested", "approved"]
    assert res["client"].get(f"{INTERNAL}/fix-resolutions", params={"state": "bogus"},
                             headers=_headers(ALICE)).status_code == 422
    # The owner's own API never shows any of it.
    for url in (f"{API}/fixes/{resolved['id']}", f"{API}/locations/{res['loc']}/fixes"):
        body = res["client"].get(url, headers=_auth_header(res["owner"]))
        assert body.status_code == 200, body.text
        for secret in ("GCASE-4821.7", ALICE, BOB, "manual_", "evidence", "google_support"):
            assert secret not in body.text


def test_logs_never_carry_evidence_or_administrator_identities(res, twins, caplog):
    caplog.set_level(logging.DEBUG)
    a, _ = _deleted_unknown(res, twins, "P3")
    _resolve(res, a["id"], "not_applied")
    lines = [str(r.__dict__) for r in caplog.records if r.name.startswith("gmb-service.fix_resolution")]
    assert lines, "the resolution is logged"
    dump = "\n".join(str(r.__dict__) for r in caplog.records)
    for secret in ("GCASE-4821.7", ALICE, BOB, PROFILE):
        assert secret not in dump
