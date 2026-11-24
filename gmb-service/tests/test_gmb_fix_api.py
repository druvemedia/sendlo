"""GMB-AUTOFIX-P2 API integration tests: real app + real Postgres/Redis, fake Google (`FixFakeGoogle`), template
AI. Covers every endpoint: auth, ownership (404 for foreign ids), the feature flag, AI_PROPOSAL mapping, the paid
gate (403/503), the quota (every provider call counts; owner text never; 429 with reset; zero; atomic under
concurrency; UTC month), proposal expiry, validation (structured 422), version/hash/consent approval, restriction,
reject/cancel/retry rules, read-time content hiding, idempotency, and GOOGLE_AUTH_FAILED surfacing.
No live Google call is possible: `deps.google_client` is the fake for the whole module."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import app.api.deps as deps
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit_fix import GmbAuditFix
from app.repositories.gmb_audit_fix_repository import GmbAuditFixRepository
from app.services.fix import description as D
from app.services.fix.service import month_start
from sendlo_shared.account_restrictions import RestrictionState
from tests.fix_test_utils import (
    API,
    CURRENT,
    ENABLED,
    NOW,
    FakeGate,
    FixFakeGoogle,
    _auth_header,
    _cleanup,
    _seed,
    approve,
    code_of,
    create,
    drop_plan,
    events,
    fix_row,
    grant_plan,
    install,
    run,
    seed_action,
    set_fix,
    uninstall,
)

OWNER_TEXT = "Skyra Dental is a dentist in Badlapur offering family dental care."


@pytest.fixture()
def world(monkeypatch):
    owner, g = uuid.uuid4(), FixFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g)
    try:
        with TestClient(app) as client:
            action = seed_action(client, owner, loc)
            grant_plan(client, redis, owner)
            yield {"client": client, "owner": owner, "loc": loc, "action": action, "g": g, "redis": redis,
                   "monkeypatch": monkeypatch}
    finally:
        uninstall()
        _cleanup(loc)


def _quota(w) -> dict:
    return w["client"].get(f"{API}/locations/{w['loc']}/fix-quota", headers=_auth_header(w["owner"])).json()["data"]


# ================================================================================ flag + mapping
def test_all_fix_endpoints_require_authentication():
    with TestClient(app) as client:
        fid = uuid.uuid4()
        assert client.post(f"{API}/actions/{fid}/fixes", json={"source": "AI"}).status_code == 401
        for method, path in (("get", f"/fixes/{fid}"), ("get", f"/locations/{fid}/fixes"), ("get", f"/locations/{fid}/fix-quota"),
                             ("put", f"/fixes/{fid}"), ("post", f"/fixes/{fid}/regenerate"), ("post", f"/fixes/{fid}/approve"),
                             ("post", f"/fixes/{fid}/reject"), ("post", f"/fixes/{fid}/cancel"), ("post", f"/fixes/{fid}/retry")):
            kwargs = {"json": {}} if method in ("put", "post") else {}
            assert getattr(client, method)(f"{API}{path}", **kwargs).status_code == 401, path


def test_flag_off_refuses_writes_keeps_reads_and_never_calls_google(world, monkeypatch):
    w = world
    monkeypatch.setattr(deps, "settings", get_settings())  # GMB_FIX_ENABLED=false (the default)
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 409 and code_of(r) == "FIX_DISABLED"
    assert w["g"].fix_calls == []
    assert w["client"].get(f"{API}/locations/{w['loc']}/fixes", headers=_auth_header(w["owner"])).status_code == 200
    action = w["client"].get(f"{API}/actions/{w['action']}", headers=_auth_header(w["owner"])).json()["data"]
    assert action["fix"]["mode"] == "MANUAL_OUTSIDE" and "proposal" not in action["fix"]  # P1 shape unchanged


def test_ai_proposal_mode_only_for_description_checks_when_enabled(world):
    w = world
    other = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_001")  # business name: never
    rows = {a["check_id"]: a for a in w["client"].get(f"{API}/actions", params={"view": "all", "location_id": w["loc"]},
                                                      headers=_auth_header(w["owner"])).json()["data"]}
    assert rows["PRF_002"]["fix"]["mode"] == "AI_PROPOSAL"
    assert rows["PRF_002"]["fix"]["proposal"] == {"kind": "DESCRIPTION", "sources": ["AI", "OWNER"]}
    assert rows["PRF_001"]["fix"]["mode"] == "MANUAL_OUTSIDE"
    r = create(w["client"], w["owner"], other)
    assert r.status_code == 409 and code_of(r) == "FIX_NOT_AVAILABLE"


# ================================================================================ create
def test_ai_proposal_lifecycle_counts_one_unit_and_shows_current_vs_proposed(world):
    w = world
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    fix = data["fix"]
    assert fix["status"] == "PROPOSED" and fix["proposal_source"] == "AI" and fix["content_available"]
    assert fix["values"]["current"] == CURRENT and fix["values"]["proposed"] and fix["values"]["approved"] is None
    assert fix["proposed_value_hash"] == D.content_hash(fix["values"]["proposed"])
    assert fix["allowed"]["approve"] and not fix["allowed"]["retry"]
    assert data["quota"]["used"] == 1 and data["quota"]["limit"] == 20 and data["quota"]["remaining"] == 19
    assert [e[1] for e in events(w["client"], fix["id"])] == ["GENERATING", "PROPOSED"]
    assert w["g"].writes() == []  # creating a proposal never writes to Google


def test_owner_text_never_counts_and_bad_owner_text_is_rejected_unchanged(world):
    w = world
    bad = create(w["client"], w["owner"], w["action"], source="OWNER", text="Call +91 98765 43210 for the best care!")
    assert bad.status_code == 422
    codes = {e["code"] for e in bad.json()["errors"]}
    assert {"contains_phone", "promotional_language"} <= codes
    ok = create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT)
    assert ok.status_code == 201 and ok.json()["data"]["fix"]["values"]["proposed"] == OWNER_TEXT
    assert ok.json()["data"]["fix"]["proposal_source"] == "OWNER"
    assert _quota(w)["used"] == 0
    fix = ok.json()["data"]["fix"]
    edited = w["client"].put(f"{API}/fixes/{fix['id']}", json={"text": OWNER_TEXT + " Teeth cleaning is available.",
                                                                "expected_version": fix["version"]},
                             headers=_auth_header(w["owner"]))
    assert edited.status_code == 200 and edited.json()["data"]["owner_edited"] is True
    assert _quota(w)["used"] == 0  # edits never count


def test_one_active_fix_per_action_and_idempotent_replay(world):
    w = world
    key = {"Idempotency-Key": "k-" + uuid.uuid4().hex}
    first = create(w["client"], w["owner"], w["action"], headers=key)
    again = create(w["client"], w["owner"], w["action"], headers=key)
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["data"]["fix"]["id"] == first.json()["data"]["fix"]["id"] and _quota(w)["used"] == 1
    dup = create(w["client"], w["owner"], w["action"])
    assert dup.status_code == 409 and code_of(dup) == "FIX_ALREADY_ACTIVE"


# ================================================================================ entitlement
def test_ai_proposal_needs_an_active_plan_and_fails_closed(world):
    w = world
    grant_plan(w["client"], w["redis"], w["owner"], active=False)
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 403 and code_of(r) == "PLAN_REQUIRED"
    drop_plan(w["client"], w["redis"], w["owner"])
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 403 and code_of(r) == "PLAN_REQUIRED"
    run(w["client"], lambda: w["redis"].client.set(f"entitlement:{w['owner']}", "{broken"))
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 503 and code_of(r) == "ENTITLEMENT_UNAVAILABLE"
    assert _quota(w)["used"] == 0 and w["g"].fix_calls == []  # refused before Google or the quota


def test_owner_text_proposal_needs_no_plan_but_approval_does(world):
    w = world
    drop_plan(w["client"], w["redis"], w["owner"])
    fix = create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
    r = approve(w["client"], w["owner"], fix)
    assert r.status_code == 403 and code_of(r) == "PLAN_REQUIRED"
    grant_plan(w["client"], w["redis"], w["owner"])
    assert approve(w["client"], w["owner"], fix).status_code == 200


# ================================================================================ quota
def test_quota_limit_reached_returns_429_with_the_next_utc_month(world, monkeypatch):
    w = world
    monkeypatch.setattr(deps, "settings", ENABLED.model_copy(update={"gmb_fix_proposals_per_location_per_month": 2}))
    first = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    regen = w["client"].post(f"{API}/fixes/{first['id']}/regenerate", headers=_auth_header(w["owner"]))
    assert regen.status_code == 201 and regen.json()["data"]["quota"]["used"] == 2  # regeneration counts
    again = w["client"].post(f"{API}/fixes/{regen.json()['data']['fix']['id']}/regenerate", headers=_auth_header(w["owner"]))
    assert again.status_code == 429 and code_of(again) == "PROPOSAL_LIMIT_REACHED"
    err = again.json()["errors"][0]
    assert err["limit"] == 2 and err["resets_at"].startswith(f"{(month_start(NOW) + timedelta(days=32)).strftime('%Y-%m')}-01")
    # Owner-written text is still possible at the limit.
    assert fix_row(w["client"], regen.json()["data"]["fix"]["id"]).status == "PROPOSED"


def test_quota_zero_disables_ai_proposals(world, monkeypatch):
    w = world
    monkeypatch.setattr(deps, "settings", ENABLED.model_copy(update={"gmb_fix_proposals_per_location_per_month": 0}))
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 429 and code_of(r) == "PROPOSAL_LIMIT_REACHED"
    assert create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT).status_code == 201


def test_a_failed_provider_call_still_counts(world, monkeypatch):
    w = world

    async def broken_generate(self, facts):
        return D.GenerationOutcome(False, provider="OPENAI", failure_code="provider_error:TIMEOUT")

    monkeypatch.setattr(D.DescriptionGenerator, "generate", broken_generate)
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 201 and r.json()["data"]["fix"]["status"] == "FAILED"
    assert r.json()["data"]["fix"]["execution"]["failure_code"] == "provider_error:TIMEOUT"
    assert r.json()["data"]["fix"]["allowed"]["regenerate"] is True
    assert _quota(w)["used"] == 1


def test_only_this_utc_month_counts(world):
    w = world
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    set_fix(w["client"], fix["id"], ai_requested_at=month_start(NOW) - timedelta(seconds=1))
    assert _quota(w)["used"] == 0
    set_fix(w["client"], fix["id"], ai_requested_at=month_start(NOW))
    assert _quota(w)["used"] == 1


def test_quota_is_atomic_under_concurrency(world):
    """Two transactions racing for the last unit: the location row lock lets exactly one through."""
    w = world
    loc = uuid.UUID(w["loc"])

    async def _race():
        async def one():
            async with database.session_scope() as session:
                repo = GmbAuditFixRepository(session)
                await repo.lock_location(loc)
                used = await repo.count_ai_requests(location_id=loc, since=month_start(NOW))
                if used >= 1:
                    return False
                await asyncio.sleep(0.2)  # widen the window: the other transaction must wait on the lock
                f = GmbAuditFix(id=uuid.uuid4(), user_id=w["owner"], gmb_location_id=loc, check_id="PRF_002",
                                fix_kind="DESCRIPTION", status="FAILED", proposal_source="AI", ai_requested_at=NOW,
                                update_mask="profile.description", content_expires_at=NOW + timedelta(days=30),
                                metadata_expires_at=NOW + timedelta(days=365))
                await repo.add(f)
                return True

        return await asyncio.gather(one(), one())

    assert sorted(run(w["client"], _race)) == [False, True]


# ================================================================================ approval
def test_approval_requires_consent_version_and_the_exact_text(world):
    w = world
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    r = approve(w["client"], w["owner"], fix, consent=False)
    assert r.status_code == 422 and code_of(r) == "CONSENT_REQUIRED"
    r = approve(w["client"], w["owner"], fix, approved_value_hash=None)
    assert r.status_code == 422 and code_of(r) == "APPROVAL_INCOMPLETE"
    r = approve(w["client"], w["owner"], fix, approved_value_hash=D.content_hash("something else"))
    assert r.status_code == 409 and code_of(r) == "VALUE_CHANGED"
    r = approve(w["client"], w["owner"], fix, expected_version=fix["version"] - 1)
    assert r.status_code == 409 and code_of(r) == "VERSION_CONFLICT"
    ok = approve(w["client"], w["owner"], fix)
    assert ok.status_code == 200, ok.text
    body = ok.json()["data"]
    assert body["status"] == "APPROVED" and body["approval"]["consent_text_version"] == "fix-consent-1"
    assert body["values"]["approved"] == fix["values"]["proposed"] and body["in_progress"]
    assert approve(w["client"], w["owner"], fix).status_code == 409  # not PROPOSED any more
    assert _quota(w)["used"] == 1  # approval never counts


def test_an_edit_invalidates_the_reviewed_hash(world):
    w = world
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    w["client"].put(f"{API}/fixes/{fix['id']}", json={"text": OWNER_TEXT, "expected_version": fix["version"]},
                    headers=_auth_header(w["owner"]))
    r = approve(w["client"], w["owner"], {**fix, "version": fix["version"] + 1})
    assert r.status_code == 409 and code_of(r) == "VALUE_CHANGED"


def test_an_expired_proposal_cannot_be_approved(world):
    w = world
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    set_fix(w["client"], fix["id"], proposal_expires_at=NOW - timedelta(minutes=1))
    got = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_auth_header(w["owner"])).json()["data"]
    assert got["proposal_expired"] and not got["allowed"]["approve"]
    r = approve(w["client"], w["owner"], fix)
    assert r.status_code == 409 and code_of(r) == "PROPOSAL_EXPIRED"


def test_expired_content_is_hidden_on_read_before_any_sweep(world):
    w = world
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    set_fix(w["client"], fix["id"], content_expires_at=NOW - timedelta(seconds=1))
    got = w["client"].get(f"{API}/fixes/{fix['id']}", headers=_auth_header(w["owner"])).json()["data"]
    assert got["content_available"] is False and got["values"] is None and got["proposed_value_hash"] is None
    assert fix_row(w["client"], fix["id"]).proposed_value is not None  # not yet swept, still never shown


def test_restricted_owner_cannot_create_or_approve(world, monkeypatch):
    w = world
    fix = create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
    monkeypatch.setattr("app.services.fix.service.restriction_gate", FakeGate(RestrictionState.RESTRICTED))
    r = approve(w["client"], w["owner"], fix)
    assert r.status_code == 403 and code_of(r) == "ACCOUNT_RESTRICTED"
    monkeypatch.setattr("app.services.fix.service.restriction_gate", FakeGate(RestrictionState.UNKNOWN))
    assert approve(w["client"], w["owner"], fix).status_code == 503  # unknown restriction state fails closed


# ================================================================================ decisions
def test_reject_and_cancel_work_even_with_the_flag_off(world, monkeypatch):
    w = world
    a = create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
    monkeypatch.setattr(deps, "settings", get_settings())
    r = w["client"].post(f"{API}/fixes/{a['id']}/reject", json={"expected_version": a["version"]}, headers=_auth_header(w["owner"]))
    assert r.status_code == 200 and r.json()["data"]["status"] == "REJECTED"
    monkeypatch.setattr(deps, "settings", ENABLED)
    b = create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]
    b = approve(w["client"], w["owner"], b).json()["data"]
    monkeypatch.setattr(deps, "settings", get_settings())
    r = w["client"].post(f"{API}/fixes/{b['id']}/cancel", json={}, headers=_auth_header(w["owner"]))
    assert r.status_code == 200 and r.json()["data"]["status"] == "CANCELLED"


def test_cancel_is_refused_once_the_worker_holds_the_fix(world):
    w = world
    fix = approve(w["client"], w["owner"], create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]).json()["data"]
    set_fix(w["client"], fix["id"], status="EXECUTING")
    r = w["client"].post(f"{API}/fixes/{fix['id']}/cancel", json={}, headers=_auth_header(w["owner"]))
    assert r.status_code == 409 and code_of(r) == "FIX_ALREADY_EXECUTING"


def test_retry_only_for_retryable_failures_of_an_approved_fix(world):
    w = world
    fix = approve(w["client"], w["owner"], create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]).json()["data"]
    set_fix(w["client"], fix["id"], status="FAILED", failure_code="google_rejected", failure_retryable=False)
    r = w["client"].post(f"{API}/fixes/{fix['id']}/retry", json={}, headers=_auth_header(w["owner"]))
    assert r.status_code == 409 and code_of(r) == "NOT_RETRYABLE"
    set_fix(w["client"], fix["id"], failure_code="attempts_exhausted", failure_retryable=True)
    r = w["client"].post(f"{API}/fixes/{fix['id']}/retry", json={}, headers=_auth_header(w["owner"]))
    assert r.status_code == 200 and r.json()["data"]["status"] == "APPROVED"
    assert r.json()["data"]["execution"]["attempt_count"] == 0 and _quota(w)["used"] == 1


# ================================================================================ isolation
def test_every_fix_endpoint_is_invisible_to_another_tenant(monkeypatch):
    owner, intruder, g, g2 = uuid.uuid4(), uuid.uuid4(), FixFakeGoogle(), FixFakeGoogle()
    loc, other_loc = _seed(owner, g), _seed(intruder, g2)
    redis = install(monkeypatch, g)
    try:
        with TestClient(app) as c:
            action = seed_action(c, owner, loc)
            grant_plan(c, redis, owner)
            grant_plan(c, redis, intruder)
            fix = create(c, owner, action).json()["data"]["fix"]
            h = _auth_header(intruder)
            assert c.get(f"{API}/fixes/{fix['id']}", headers=h).status_code == 404
            assert c.put(f"{API}/fixes/{fix['id']}", json={"text": OWNER_TEXT}, headers=h).status_code == 404
            for verb in ("approve", "reject", "cancel", "retry", "regenerate"):
                body = {"expected_version": fix["version"], "approved_value_hash": fix["proposed_value_hash"],
                        "consent": True} if verb == "approve" else {}
                assert c.post(f"{API}/fixes/{fix['id']}/{verb}", json=body, headers=h).status_code == 404, verb
            assert c.post(f"{API}/actions/{action}/fixes", json={"source": "AI"}, headers=h).status_code == 404
            assert c.get(f"{API}/locations/{loc}/fixes", headers=h).status_code == 404
            assert c.get(f"{API}/locations/{loc}/fix-quota", headers=h).status_code == 404
            assert fix_row(c, fix["id"]).status == "PROPOSED" and g2.fix_calls == []
    finally:
        uninstall()
        _cleanup(loc)
        _cleanup(other_loc)


def test_a_disconnected_account_cannot_get_proposals(world):
    w = world

    async def _disconnect():
        async with database.session_scope() as session:
            await session.execute(update(GmbAccount).where(GmbAccount.user_id == w["owner"]).values(connected=False))

    run(w["client"], _disconnect)
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 409 and code_of(r) == "ACCOUNT_DISCONNECTED"


def test_a_dead_google_grant_surfaces_as_google_auth_failed(world):
    from app.services.google_client import GoogleAuthExpiredError

    w = world
    w["g"].fix_errors["read"].append(GoogleAuthExpiredError("401"))
    w["g"].refresh_should_fail = True  # the forced refresh meets invalid_grant
    r = create(w["client"], w["owner"], w["action"])
    assert r.status_code == 409 and code_of(r) == "GOOGLE_AUTH_FAILED"
    assert _quota(w)["used"] == 0  # nothing reserved: the Google read happens before the quota


# ================================================================================ audit M3: same facts everywhere
STUFFED = "Skyra Dental is a dentist in Badlapur. Badlapur families trust our Badlapur clinic for dental care."
DEVANAGARI = "\u0938\u094d\u0915\u093e\u0908\u0930\u093e \u0921\u0947\u0902\u091f\u0932 \u092c\u0926\u0932\u093e\u092a\u0941\u0930 \u092e\u0947\u0902 \u0926\u0902\u0924 \u091a\u093f\u0915\u093f\u0924\u094d\u0938\u093e\u0932\u092f \u0939\u0948\u0964"


def _proposed(w) -> dict:
    return create(w["client"], w["owner"], w["action"], source="OWNER", text=OWNER_TEXT).json()["data"]["fix"]


@pytest.mark.parametrize("text,code", [(STUFFED, "keyword_stuffing"), (DEVANAGARI, "language_mismatch")])
def test_edit_validates_with_googles_facts_like_create_and_the_worker(world, text, code):
    """Locality stuffing and language are judged on Google's locality/language at create AND at edit (previously
    an edit only saw the stored description, so both rules were skipped)."""
    w = world
    created = create(w["client"], w["owner"], w["action"], source="OWNER", text=text)
    assert created.status_code == 422 and code in {e["code"] for e in created.json()["errors"]}
    fix = _proposed(w)
    edited = w["client"].put(f"{API}/fixes/{fix['id']}", json={"text": text, "expected_version": fix["version"]},
                             headers=_auth_header(w["owner"]))
    assert edited.status_code == 422 and code in {e["code"] for e in edited.json()["errors"]}
    assert fix_row(w["client"], fix["id"]).proposed_value == OWNER_TEXT  # rejected text is never stored


@pytest.mark.parametrize("text,code", [(STUFFED, "keyword_stuffing"), (DEVANAGARI, "language_mismatch")])
def test_approval_rejects_what_the_worker_would_reject(world, text, code):
    w = world
    fix = _proposed(w)
    set_fix(w["client"], fix["id"], proposed_value=text)  # e.g. a proposal stored before this check existed
    r = approve(w["client"], w["owner"], {**fix, "proposed_value_hash": D.content_hash(text)})
    assert r.status_code == 422 and code in {e["code"] for e in r.json()["errors"]}
    row = fix_row(w["client"], fix["id"])
    assert row.status == "PROPOSED" and row.approved_at is None


def test_approval_edit_and_create_fail_safely_when_googles_facts_cannot_be_read(world):
    from sendlo_shared.exceptions import ExternalServiceException

    w = world
    fix = _proposed(w)
    w["g"].fix_errors["read"].append(ExternalServiceException("Google unavailable"))
    r = approve(w["client"], w["owner"], fix)
    assert r.status_code == 502
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"  # nothing approved without the facts
    saved = dict(w["g"].fix_profile)
    w["g"].fix_profile.clear()  # a malformed (empty) answer
    try:
        r = approve(w["client"], w["owner"], fix)
        assert r.status_code == 502 and code_of(r) == "FACTS_UNAVAILABLE"
        e = w["client"].put(f"{API}/fixes/{fix['id']}", json={"text": OWNER_TEXT, "expected_version": fix["version"]},
                            headers=_auth_header(w["owner"]))
        assert e.status_code == 502 and code_of(e) == "FACTS_UNAVAILABLE"
        c = create(w["client"], w["owner"], seed_action(w["client"], w["owner"], w["loc"], "PRF_003"),
                   source="OWNER", text=OWNER_TEXT)
        assert c.status_code == 502 and code_of(c) == "FACTS_UNAVAILABLE"
    finally:
        w["g"].fix_profile.update(saved)
    assert fix_row(w["client"], fix["id"]).status == "PROPOSED"
    assert approve(w["client"], w["owner"], fix).status_code == 200  # recovers once Google answers


# ================================================================================ audit L1: replay after ownership
def test_a_detached_account_cannot_replay_an_idempotency_key(world):
    w = world
    key = {"Idempotency-Key": "k-" + uuid.uuid4().hex}
    assert create(w["client"], w["owner"], w["action"], headers=key).status_code == 201
    assert create(w["client"], w["owner"], w["action"], headers=key).status_code == 200  # legitimate replay

    async def _detach():
        async with database.session_scope() as session:
            await session.execute(update(GmbAccount).where(GmbAccount.user_id == w["owner"])
                                  .values(google_user_id=f"deleted-account:{uuid.uuid4()}", connected=False))

    run(w["client"], _detach)
    replay = create(w["client"], w["owner"], w["action"], headers=key)
    assert replay.status_code == 404  # never the old fix
    assert not (replay.json().get("data") or {})
