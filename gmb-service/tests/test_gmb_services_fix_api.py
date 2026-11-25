"""GMB-AUTOFIX P3.5: the services fix API and the owner approval workflow (`app/api/v1/service_fixes.py`).

Real routes over HTTP (TestClient) against real Postgres / Redis through the P2 fix harness, with the P3.4 fake
Google client (services served from memory; its write methods only record and must stay unused). Never real
Google, never a Google write, never the executor or worker acting on an approval.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.core.account_restriction as account_restriction
from app.api import deps
from app.db.session import database
from app.main import app
from app.models.gmb_audit_fix import GmbAuditFix, GmbAuditFixEvent
from app.services.fix.service_proposals import SERVICES_CONSENT_TEXT_VERSION, proposal_hash
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.exceptions import AppException, ExternalServiceException
from tests.fix_test_utils import (
    API,
    NOW,
    FakeGate,
    _auth_header,
    _cleanup,
    _seed,
    create,
    drop_plan,
    fix_row,
    grant_plan,
    install,
    run,
    seed_action,
    set_fix,
    uninstall,
    worker_pass,
)
from tests.test_gmb_services_fix_proposals import (
    CLEANING,
    DENTIST,
    EXISTING_ITEMS,
    FINGERPRINT,
    IMPLANTS,
    SERVICES_ON,
    ServicesFakeGoogle,
)

CREATE_BODY = {
    "base_fingerprint": FINGERPRINT,
    "catalogue": [{"service_type_id": IMPLANTS, "description": {"mode": "AI"}}],
    "custom": [{"display_name": "Sports mouthguards", "category": DENTIST, "category_confirmed": True,
                "description": {"mode": "OWNER", "text": "Mouthguards fitted for contact sports."}}],
    "fills": [{"index": 1, "description": {"mode": "AI"}}],
}


@pytest.fixture()
def w(monkeypatch):
    owner, g = uuid.uuid4(), ServicesFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g, settings=SERVICES_ON)
    try:
        with TestClient(app) as client:
            action = seed_action(client, owner, loc, check_id="SVC_003")
            grant_plan(client, redis, owner)
            yield {"client": client, "owner": owner, "loc": loc, "action": action, "g": g, "redis": redis}
    finally:
        uninstall()
        _cleanup(loc)
    assert g.services_writes == [] and g.writes() == []  # no test ever reaches a Google write


def _h(w, user=None):
    return _auth_header(user or w["owner"])


def _create(w, body=None, *, headers=None):
    return w["client"].post(f"{API}/actions/{w['action']}/services-fixes", json=body or CREATE_BODY,
                            headers={**_h(w), **(headers or {})})


def _proposal(w) -> dict:
    r = _create(w)
    assert r.status_code == 201, r.text
    return r.json()["data"]["fix"]


def _approve_body(fix, **over):
    return {"expected_version": fix["version"], "approved_fingerprint": fix["services"]["base_fingerprint"],
            "proposal_hash": fix["services"]["proposal_hash"], "consent": True, **over}


def _approve(w, fix, *, user=None, **over):
    return w["client"].post(f"{API}/fixes/{fix['id']}/approve-services", json=_approve_body(fix, **over),
                            headers=_h(w, user))


def _code(response) -> str | None:
    errors = response.json().get("errors") or []
    return errors[0].get("code") if errors else None


def _events(w, fix_id) -> list[tuple[str, str]]:
    async def _impl():
        async with database.session_scope() as session:
            rows = await session.scalars(select(GmbAuditFixEvent).where(GmbAuditFixEvent.fix_id == uuid.UUID(fix_id))
                                         .order_by(GmbAuditFixEvent.created_at))
            return [(e.to_status, e.code) for e in rows]

    return run(w["client"], _impl)


# =========================================================================================== options
def test_options_show_the_list_the_owner_chooses_against(w):
    r = w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["fingerprint"] == FINGERPRINT
    assert [(s["position"], s["kind"], s["service_type_id"], s["has_price"]) for s in data["services"]] == [
        (0, "catalogue", CLEANING, True), (1, "custom", None, False)]
    assert data["services"][1]["name"] == "Night guards" and "price" not in data["services"][0]
    assert data["categories"] == [{"name": DENTIST, "primary": True}]
    assert {(c["service_type_id"], c["already_on_profile"]) for c in data["catalogue"]} == {(CLEANING, True),
                                                                                           (IMPLANTS, False)}
    assert data["catalogue_complete"] is True and data["limits"]["max_new_services"] == 10


def test_options_report_an_unreadable_catalogue_instead_of_guessing(w):
    w["g"].get_categories_should_raise = ExternalServiceException("down")
    data = w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w)).json()["data"]
    assert data["catalogue"] is None and data["catalogue_complete"] is False


def test_options_are_the_owners_only(w):
    r = w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w, uuid.uuid4()))
    assert r.status_code == 404 and w["g"].services_reads == 0


def test_options_refuse_a_restricted_owner_before_reading_google(w, monkeypatch):
    monkeypatch.setattr(account_restriction, "restriction_gate", FakeGate(RestrictionState.RESTRICTED))
    r = w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w))
    assert r.status_code == 403 and _code(r) == "ACCOUNT_RESTRICTED" and w["g"].services_reads == 0
    monkeypatch.setattr(account_restriction, "restriction_gate", FakeGate(RestrictionState.UNKNOWN))
    r = w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w))
    assert r.status_code == 503 and _code(r) == "TEMPORARILY_UNAVAILABLE" and w["g"].services_reads == 0


# =========================================================================================== create + read shape
def test_a_created_proposal_is_shown_as_structured_services_never_as_description_text(w):
    r = _create(w)
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    fix = data["fix"]
    assert data["created"] is True and data["quota"]["used"] == 1  # one unit for two AI descriptions
    assert fix["fix_kind"] == "SERVICE_ITEMS" and fix["status"] == "PROPOSED" and fix["lifecycle"] == "pending_approval"
    assert fix["values"] is None and fix["proposed_value_hash"] is None
    services = fix["services"]
    assert services["base_fingerprint"] == FINGERPRINT
    assert [row["position"] for row in services["current"]] == [0, 1]
    additions = services["proposed"]["additions"]
    assert [(a["type"], a["description_source"]) for a in additions] == [("catalogue", "template"), ("custom", "owner")]
    assert additions[1]["display_name"] == "Sports mouthguards"
    assert services["proposed"]["fills"][0]["index"] == 1
    assert fix["allowed"] == {"edit": False, "approve": True, "reject": True, "cancel": True, "retry": False,
                              "regenerate": False}
    assert fix["consent"]["version"] == SERVICES_CONSENT_TEXT_VERSION
    assert "replaces the whole services list" in fix["consent"]["text"]
    assert fix["execution"] == {"scheduled": False, "sent_to_google": False, "attempt_count": 0, "failure_code": None,
                                "applied_at": None}
    # GET by id and the location history show the same services shape.
    got = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w)).json()["data"]
    assert got["services"] == services and got["values"] is None
    history = w["client"].get(f"{API}/locations/{w['loc']}/fixes", headers=_h(w)).json()["data"]
    assert [h["id"] for h in history] == [fix["id"]] and history[0]["services"]["proposal_hash"] == services["proposal_hash"]


def test_a_description_fix_keeps_exactly_its_p2_shape(w):
    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    r = create(w["client"], w["owner"], action, source="OWNER",
               text="Skyra Dental is a dentist in Badlapur offering check-ups and cleaning.")
    assert r.status_code == 201, r.text
    fix = r.json()["data"]["fix"]
    assert fix["fix_kind"] == "DESCRIPTION" and "services" not in fix and "lifecycle" not in fix
    assert fix["values"]["proposed"] and fix["proposed_value_hash"]


def test_an_idempotent_replay_answers_200_with_the_same_proposal(w):
    first = _create(w, headers={"Idempotency-Key": "svc-1"})
    second = _create(w, headers={"Idempotency-Key": "svc-1"})
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["data"]["created"] is False
    assert second.json()["data"]["fix"]["id"] == first.json()["data"]["fix"]["id"]
    assert second.json()["data"]["quota"]["used"] == 1


@pytest.mark.parametrize("body, status", [
    ({**CREATE_BODY, "base_fingerprint": "not-hex"}, 422),
    ({**CREATE_BODY, "catalogue": [{"service_type_id": IMPLANTS, "description": {"mode": "OWNER"}}]}, 422),
    ({**CREATE_BODY, "catalogue": [{"service_type_id": IMPLANTS, "description": {"mode": "AI", "text": "x"}}]}, 422),
    ({**CREATE_BODY, "fills": [{"index": 1, "description": {"mode": "NONE"}}]}, 422),
    ({**CREATE_BODY, "unexpected": True}, 422),
    ({**CREATE_BODY, "catalogue": [{"service_type_id": IMPLANTS}] * 11, "custom": []}, 422),
])
def test_malformed_create_requests_are_refused(w, body, status):
    assert _create(w, body).status_code == status
    assert w["client"].get(f"{API}/locations/{w['loc']}/fixes", headers=_h(w)).json()["data"] == []


def test_owner_text_is_normalised_never_truncated(w):
    body = {"base_fingerprint": FINGERPRINT, "custom": [{"display_name": "  Sports mouthguards  ", "category": DENTIST,
            "category_confirmed": True, "description": {"mode": "OWNER", "text": " Mouthguards fitted for sports. "}}]}
    fix = _create(w, body).json()["data"]["fix"]
    added = fix["services"]["proposed"]["additions"][0]
    assert added["display_name"] == "Sports mouthguards" and added["description"] == "Mouthguards fitted for sports."
    too_long = {**body, "custom": [{**body["custom"][0], "display_name": "x" * 141}]}
    r = w["client"].post(f"{API}/actions/{seed_action(w['client'], w['owner'], w['loc'], check_id='SVC_004')}"
                         "/services-fixes", json=too_long, headers=_h(w))
    assert r.status_code == 422 and "too_long" in [e["code"] for e in r.json()["errors"]]


@pytest.mark.parametrize("update", [{"gmb_services_fix_enabled": False},
                                    {"gmb_services_fix_enabled": False, "gmb_fix_enabled": True}])
def test_the_services_flag_alone_gates_the_api(w, monkeypatch, update):
    fix = _proposal(w)
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update=update))
    assert _code(_create(w)) == "SERVICES_FIX_DISABLED"
    assert _code(_approve(w, fix)) == "SERVICES_FIX_DISABLED"
    assert _code(w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w))) == "SERVICES_FIX_DISABLED"
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


# =========================================================================================== approval: success
def test_approval_records_consent_only_and_never_reaches_google_or_the_worker(w):
    fix = _proposal(w)
    reads_before = w["g"].services_reads
    r = _approve(w, fix)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["message"] == "Approved. Nothing has been sent to Google yet."
    approved = body["data"]
    assert approved["status"] == "APPROVED" and approved["lifecycle"] == "approved_not_sent"
    assert approved["execution"]["scheduled"] is False and approved["execution"]["sent_to_google"] is False
    assert approved["approval"]["consent_text_version"] == SERVICES_CONSENT_TEXT_VERSION
    assert approved["allowed"]["approve"] is False and approved["allowed"]["cancel"] is True
    assert approved["in_progress"] is False
    row = fix_row(w["client"], fix["id"])
    assert row.next_attempt_at is None and row.attempt_count == 0 and row.claimed_at is None
    assert row.approved_value == row.proposed_value and row.approved_value_hash == proposal_hash(row.proposed_value)
    assert row.approved_by == w["owner"] and row.google_request_started_at is None
    assert w["g"].services_reads == reads_before + 1  # one fresh READ to confirm the list; no write
    assert ("APPROVED", "owner_services_consent") in _events(w, fix["id"])
    # The P2 worker (GMB_FIX_ENABLED on) never claims it: nothing is scheduled.
    worker_pass(w["client"], w["g"])
    after = fix_row(w["client"], fix["id"])
    assert after.status == "APPROVED" and after.attempt_count == 0 and after.claimed_at is None


# =========================================================================================== approval: refusals
@pytest.mark.parametrize("over, status, code", [
    ({"consent": False}, 422, "CONSENT_REQUIRED"),
    ({"consent": None}, 422, "CONSENT_REQUIRED"),
    ({"expected_version": None}, 422, "APPROVAL_INCOMPLETE"),
    ({"approved_fingerprint": None}, 422, "APPROVAL_INCOMPLETE"),
    ({"proposal_hash": None}, 422, "APPROVAL_INCOMPLETE"),
    ({"expected_version": 999}, 409, "VERSION_CONFLICT"),
    ({"approved_fingerprint": "0" * 64}, 409, "FINGERPRINT_MISMATCH"),
    ({"proposal_hash": "0" * 64}, 409, "VALUE_CHANGED"),
])
def test_approval_must_bind_to_the_exact_version_list_and_proposal(w, over, status, code):
    fix = _proposal(w)
    r = _approve(w, fix, **over)
    assert (r.status_code, _code(r)) == (status, code), r.text
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


def test_a_list_changed_on_google_makes_the_proposal_stale(w):
    fix = _proposal(w)
    w["g"].service_items[0]["price"]["units"] = "900"  # edited on Google after the proposal
    r = _approve(w, fix)
    assert r.status_code == 409 and _code(r) == "SERVICES_CHANGED"
    stale = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w)).json()["data"]
    assert stale["status"] == "STALE" and stale["lifecycle"] == "stale"
    assert stale["allowed"]["approve"] is False and stale["allowed"]["reject"] is True
    assert fix_row(w["client"], fix["id"]).approved_at is None


@pytest.mark.parametrize("metadata, code", [({"canModifyServiceList": False}, "SERVICES_NOT_EDITABLE"),
                                            ({}, "SERVICES_EDITABILITY_UNKNOWN")])
def test_approval_needs_google_to_still_allow_service_edits(w, metadata, code):
    fix = _proposal(w)
    w["g"].services_metadata = metadata
    assert _code(_approve(w, fix)) == code
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


def test_approval_revalidates_against_fresh_facts(w):
    fix = _proposal(w)
    w["g"].get_categories_should_raise = ExternalServiceException("catalogue down")
    r = _approve(w, fix)
    assert r.status_code == 422 and "category_eligibility_unknown" in [e["code"] for e in r.json()["errors"]]
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


@pytest.mark.parametrize("column", ["proposal_expires_at", "content_expires_at"])
def test_an_expired_proposal_cannot_be_approved(w, column):
    fix = _proposal(w)
    set_fix(w["client"], fix["id"], **{column: NOW - timedelta(minutes=1)})
    current = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w)).json()["data"]
    assert current["allowed"]["approve"] is False
    if column == "proposal_expires_at":
        assert current["lifecycle"] == "expired"
    else:
        assert current["services"] is None  # an expired content window hides the content
    # The client still holds what the owner reviewed; approving it is refused all the same.
    r = _approve(w, fix, expected_version=current["version"])
    assert r.status_code == 409 and _code(r) == "PROPOSAL_EXPIRED"
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


def test_a_repeated_approval_is_refused(w):
    fix = _proposal(w)
    assert _approve(w, fix).status_code == 200
    replay = _approve(w, fix)  # the same body again
    assert replay.status_code == 409 and _code(replay) == "VERSION_CONFLICT"
    current = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w)).json()["data"]
    again = w["client"].post(f"{API}/fixes/{fix['id']}/approve-services", headers=_h(w),
                             json={**_approve_body(fix), "expected_version": current["version"]})
    assert again.status_code == 409 and _code(again) == "INVALID_STATUS_TRANSITION"
    assert [e for e in _events(w, fix["id"]) if e[0] == "APPROVED"] == [("APPROVED", "owner_services_consent")]


def test_concurrent_approvals_approve_once(w):
    fix = _proposal(w)

    async def one():
        try:
            async with database.session_scope() as session:
                await deps.get_services_fix_service(db=session).approve(
                    user_id=w["owner"], fix_id=uuid.UUID(fix["id"]), expected_version=fix["version"],
                    approved_fingerprint=fix["services"]["base_fingerprint"],
                    approved_proposal_hash=fix["services"]["proposal_hash"], consent=True)
            return "approved"
        except AppException as exc:
            return (exc.errors or [{}])[0].get("code")

    async def race():
        return await asyncio.gather(one(), one(), one())

    outcomes = run(w["client"], race)
    assert outcomes.count("approved") == 1
    assert set(outcomes) - {"approved"} <= {"VERSION_CONFLICT", "INVALID_STATUS_TRANSITION"}
    assert [e for e in _events(w, fix["id"]) if e[0] == "APPROVED"] == [("APPROVED", "owner_services_consent")]


@pytest.mark.parametrize("terminal", ["REJECTED", "CANCELLED", "FAILED", "EXPIRED", "SUPERSEDED"])
def test_a_proposal_in_another_state_cannot_be_approved(w, terminal):
    fix = _proposal(w)
    set_fix(w["client"], fix["id"], status=terminal)
    current = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w)).json()["data"]
    r = _approve(w, current)
    assert r.status_code == 409 and _code(r) == "INVALID_STATUS_TRANSITION"
    assert current["allowed"]["approve"] is False


def test_reject_and_cancel_work_for_services_fixes(w):
    fix = _proposal(w)
    r = w["client"].post(f"{API}/fixes/{fix['id']}/reject", json={"expected_version": fix["version"]}, headers=_h(w))
    assert r.status_code == 200 and r.json()["data"]["lifecycle"] == "rejected"
    assert _code(_approve(w, r.json()["data"])) == "INVALID_STATUS_TRANSITION"

    other = seed_action(w["client"], w["owner"], w["loc"], check_id="SVC_004")
    second = w["client"].post(f"{API}/actions/{other}/services-fixes", json=CREATE_BODY, headers=_h(w)).json()["data"]["fix"]
    approved = _approve(w, second).json()["data"]
    cancelled = w["client"].post(f"{API}/fixes/{second['id']}/cancel", json={"expected_version": approved["version"]},
                                 headers=_h(w))
    assert cancelled.status_code == 200 and cancelled.json()["data"]["lifecycle"] == "cancelled"


def test_approval_needs_an_active_plan(w):
    fix = _proposal(w)
    drop_plan(w["client"], w["redis"], w["owner"])
    assert _code(_approve(w, fix)) == "PLAN_REQUIRED"
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


def test_a_restricted_owner_cannot_approve(w, monkeypatch):
    fix = _proposal(w)
    monkeypatch.setattr(account_restriction, "restriction_gate", FakeGate(RestrictionState.RESTRICTED))
    assert _approve(w, fix).status_code == 403
    monkeypatch.setattr(account_restriction, "restriction_gate", FakeGate(RestrictionState.UNKNOWN))
    assert _approve(w, fix).status_code == 503
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


# =========================================================================================== authorization
def test_another_user_can_neither_read_nor_approve_nor_stop_the_fix(w):
    fix = _proposal(w)
    stranger = uuid.uuid4()
    assert w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w, stranger)).status_code == 404
    assert _approve(w, fix, user=stranger).status_code == 404
    for route in ("reject", "cancel"):
        r = w["client"].post(f"{API}/fixes/{fix['id']}/{route}", json={"expected_version": fix["version"]},
                             headers=_h(w, stranger))
        assert r.status_code == 404
    assert w["client"].post(f"{API}/actions/{w['action']}/services-fixes", json=CREATE_BODY,
                            headers=_h(w, stranger)).status_code == 404
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


@pytest.fixture()
def other_owner():
    """A second owner with a location of their own (seeded before the test client starts)."""
    owner = uuid.uuid4()
    loc = _seed(owner, ServicesFakeGoogle())
    yield {"owner": owner, "loc": loc}
    _cleanup(loc)


def test_an_owner_of_another_location_cannot_reach_this_one(other_owner, w):
    fix = _proposal(w)
    them = other_owner["owner"]
    assert w["client"].get(f"{API}/fixes/{fix['id']}", headers=_h(w, them)).status_code == 404
    assert _approve(w, fix, user=them).status_code == 404
    assert w["client"].get(f"{API}/locations/{w['loc']}/services-fix/options", headers=_h(w, them)).status_code == 404
    assert w["client"].get(f"{API}/locations/{w['loc']}/fixes", headers=_h(w, them)).status_code == 404
    # ...and their own location's history doesn't contain this owner's fix.
    theirs = w["client"].get(f"{API}/locations/{other_owner['loc']}/fixes", headers=_h(w, them)).json()["data"]
    assert theirs == []
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"


# =========================================================================================== P2 routes vs services fixes
@pytest.mark.parametrize("method, route, body", [
    ("PUT", "", {"text": "A description.", "expected_version": None}),
    ("POST", "/approve", {"approved_value_hash": "0" * 64, "consent": True}),
    ("POST", "/regenerate", None),
    ("POST", "/retry", {}),
])
def test_description_routes_refuse_a_services_fix(w, method, route, body):
    fix = _proposal(w)
    payload = None if body is None else {**body, **({"expected_version": fix["version"]}
                                                     if "expected_version" in body or route == "/approve" else {})}
    r = w["client"].request(method, f"{API}/fixes/{fix['id']}{route}", json=payload, headers=_h(w))
    assert r.status_code == 409 and _code(r) == "FIX_KIND_MISMATCH", r.text
    row = fix_row(w["client"], fix["id"])
    assert row.status == "PROPOSED" and row.fix_kind == "SERVICE_ITEMS"
    assert json.loads(row.proposed_value)["base_fingerprint"] == FINGERPRINT  # untouched


def test_the_services_approval_refuses_a_description_fix(w):
    action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    desc = create(w["client"], w["owner"], action, source="OWNER",
                  text="Skyra Dental is a dentist in Badlapur offering check-ups and cleaning.").json()["data"]["fix"]
    r = w["client"].post(f"{API}/fixes/{desc['id']}/approve-services", headers=_h(w),
                         json={"expected_version": desc["version"], "approved_fingerprint": "0" * 64,
                               "proposal_hash": "0" * 64, "consent": True})
    assert r.status_code == 409 and _code(r) == "FIX_KIND_MISMATCH"
    assert fix_row(w["client"], desc["id"]).status == "PROPOSED"


def test_the_stored_google_list_is_what_the_proposal_was_pinned_to(w):
    fix = _proposal(w)
    row = fix_row(w["client"], fix["id"])
    assert json.loads(row.before_value) == EXISTING_ITEMS and row.before_hash == FINGERPRINT
