"""GMB-AUTOFIX-P2 worker tests: the real worker pass (`gmb_fix_worker.run_once`) against real Postgres/Redis and
`FixFakeGoogle` — never real Google. Covers the execution sequence (read, precondition, validateOnly, marked
write, read-back), APPLIED / ACCEPTED_PENDING_GOOGLE / REVERTED_BY_GOOGLE / STALE / UNKNOWN, 401 refresh, dead
grants, definitive vs retryable errors, bounded attempts, the edit budget, every pre-write re-check, leases,
sweeps (expiry, interrupted generation, content clearing with hashes kept, metadata deletion), re-audit
enqueueing, and the flag-off guarantee (no Google call at all)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_account import GmbAccount
from app.models.gmb_audit import GmbAudit
from app.models.gmb_audit_fix import GmbAuditFix
from app.models.gmb_location import GmbLocation
from app.services.fix import description as D
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
)
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import (
    ENABLED,
    NOW,
    FakeGate,
    FixFakeGoogle,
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


@pytest.fixture()
def w(monkeypatch):
    owner, g = uuid.uuid4(), FixFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g)
    try:
        with TestClient(app) as client:
            action = seed_action(client, owner, loc)
            grant_plan(client, redis, owner)
            run(client, lambda: redis.client.delete(f"ratelimit:gmb-fix-edits:{loc}"))
            yield {"client": client, "owner": owner, "loc": loc, "action": action, "g": g}
    finally:
        uninstall()
        _cleanup(loc)


def _approved(w) -> dict:
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    out = approve(w["client"], w["owner"], fix)
    assert out.status_code == 200, out.text
    w["g"].fix_calls.clear()
    return out.json()["data"]


def _pass(w, **kw) -> None:
    worker_pass(w["client"], w["g"], **kw)


def _due_now(w, fix_id: str) -> None:
    set_fix(w["client"], fix_id, next_attempt_at=NOW - timedelta(seconds=1))


# ================================================================================ happy paths
def test_approved_fix_is_validated_written_read_back_and_applied(w):
    fix = _approved(w)
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPLIED" and row.applied_at is not None and row.google_request_started_at is not None
    assert [k for k, _ in w["g"].fix_calls] == ["read", "validate", "patch", "read"]
    assert {r for _, r in w["g"].fix_calls} == {"locations/67890"}  # the bare resource, only
    assert w["g"].patched_values == [fix["values"]["approved"]]
    assert D.content_hash(w["g"].fix_profile["profile"]["description"]) == row.approved_value_hash
    assert row.content_expires_at <= row.applied_at + timedelta(days=30)
    assert [e[1] for e in events(w["client"], fix["id"])][-2:] == ["EXECUTING", "APPLIED"]


def test_applied_fix_queues_one_reaudit(w):
    fix = _approved(w)
    _pass(w)
    _pass(w)

    async def _audits():
        async with database.session_scope() as s:
            return await s.scalar(select(func.count()).select_from(GmbAudit).where(GmbAudit.gmb_location_id == uuid.UUID(w["loc"])))

    assert run(w["client"], _audits) == 1 and fix_row(w["client"], fix["id"]).reaudit_queued_at is not None


def test_pending_google_review_then_applied(w):
    fix = _approved(w)
    w["g"].pending_after_patch = True
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "ACCEPTED_PENDING_GOOGLE" and row.pending_recheck_until is not None
    w["g"].fix_calls.clear()
    _due_now(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "ACCEPTED_PENDING_GOOGLE"  # still pending: no write, just a read
    assert w["g"].writes() == []
    w["g"].fix_profile["metadata"]["hasPendingEdits"] = False
    _due_now(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and w["g"].writes() == []


def test_a_change_google_reverts_is_reported_and_never_reapplied(w):
    fix = _approved(w)
    w["g"].pending_after_patch = True
    _pass(w)
    w["g"].set_description(D.normalize(fix["values"]["current"]), pending=False)  # Google rejected the edit
    w["g"].fix_calls.clear()
    _due_now(w, fix["id"])
    _pass(w)
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "REVERTED_BY_GOOGLE" and w["g"].writes() == []


def test_already_live_value_is_applied_without_writing(w):
    fix = _approved(w)
    w["g"].set_description(fix["values"]["approved"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and w["g"].writes() == []


# ================================================================================ never overwrite
def test_an_intervening_edit_makes_the_fix_stale_without_writing(w):
    fix = _approved(w)
    w["g"].set_description("The owner changed this on Google.")
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "STALE" and row.failure_code == "google_value_changed" and w["g"].writes() == []


def test_a_definitive_validate_only_rejection_fails_without_patching(w):
    fix = _approved(w)
    w["g"].fix_errors["validate"].append(GoogleInvalidRequestError("400", status_code=400, google_status="INVALID_ARGUMENT"))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "google_rejected" and not row.failure_retryable
    assert w["g"].writes() == ["validate"] and row.google_result_code == "INVALID_ARGUMENT"


@pytest.mark.parametrize("exc,code", [
    (GooglePermissionDeniedError("403"), "permission_denied"),
    (GoogleInvalidRequestError("400", status_code=400, google_status="FAILED_PRECONDITION"), "google_rejected"),
])
def test_definitive_patch_errors_fail_and_are_not_retried(w, exc, code):
    fix = _approved(w)
    w["g"].fix_errors["patch"].append(exc)
    _pass(w)
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == code and w["g"].writes() == ["validate", "patch"]


# ================================================================================ ambiguity
def test_an_ambiguous_write_becomes_unknown_and_is_resolved_by_reading(w):
    fix = _approved(w)
    w["g"].apply_patch = True
    w["g"].fix_errors["patch"].append(None)  # the write lands…
    original_patch = w["g"].patch_location_description

    async def flaky(**kw):
        out = await original_patch(**kw)
        if not kw["validate_only"]:
            raise ExternalServiceException("timeout after send")  # …but the answer is lost
        return out

    w["g"].patch_location_description = flaky
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "UNKNOWN"
    w["g"].fix_calls.clear()
    _due_now(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and w["g"].writes() == []  # read only


def test_unknown_with_the_original_value_stays_unknown_and_is_never_written_again(w):
    """P3.7.4 (audit M1): an early read-back still showing the original text does not prove the write absent. The
    fix stays UNKNOWN with its write marker kept — it used to be requeued, the marker cleared and the text sent
    again — and is only ever read until its text appears (APPLIED)."""
    fix = _approved(w)
    w["g"].fix_errors["patch"].append(ExternalServiceException("503"))
    w["g"].apply_patch = False
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "UNKNOWN"
    _due_now(w, fix["id"])
    _pass(w)  # read-back shows the original: still UNKNOWN, read again later
    row = fix_row(w["client"], fix["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None
    assert w["g"].writes() == ["validate", "patch"]  # the one write; never re-sent
    w["g"].set_description(row.approved_value)  # Google applies the delayed write
    _due_now(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and w["g"].writes() == ["validate", "patch"]


def test_unknown_with_a_different_value_becomes_stale(w):
    fix = _approved(w)
    w["g"].fix_errors["patch"].append(ExternalServiceException("timeout"))
    w["g"].apply_patch = False
    _pass(w)
    w["g"].set_description("Somebody else's text.")
    _due_now(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "STALE"


# ================================================================================ auth + retries
def test_a_401_gets_one_forced_refresh_and_one_retry(w):
    fix = _approved(w)
    w["g"].fix_errors["patch"].append(GoogleAuthExpiredError("401"))
    before = w["g"].refresh_calls
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and w["g"].refresh_calls == before + 1
    assert w["g"].writes() == ["validate", "patch", "patch"]


def test_a_dead_grant_fails_permanently_with_google_auth_failed(w):
    fix = _approved(w)
    w["g"].fix_errors["read"].append(GoogleAuthExpiredError("401"))
    w["g"].refresh_should_fail = True
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "google_auth_failed" and not row.failure_retryable
    assert w["g"].writes() == []


def test_rate_limit_requeues_after_retry_after_and_attempts_are_bounded(w):
    fix = _approved(w)
    for _ in range(3):
        w["g"].fix_errors["patch"].append(GoogleRateLimitedError("429", retry_after_seconds=120))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.next_attempt_at >= NOW + timedelta(seconds=110)
    for _ in range(2):
        _due_now(w, fix["id"])
        _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "attempts_exhausted" and row.failure_retryable
    assert row.attempt_count == 3


def test_transient_read_failures_retry_with_backoff(w):
    fix = _approved(w)
    w["g"].fix_errors["read"].append(ExternalServiceException("503"))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.next_attempt_at > NOW and w["g"].writes() == []


def test_the_per_location_edit_budget_defers_without_spending_an_attempt(w):
    fix = _approved(w)
    run(w["client"], lambda: _fill_budget(w["loc"]))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0 and w["g"].writes() == []


async def _fill_budget(loc: str) -> None:
    from sendlo_shared.redis import RedisClient

    redis = RedisClient(get_settings().redis_url)
    for _ in range(6):
        await redis.is_rate_limited(f"gmb-fix-edits:{loc}", limit=6, window_seconds=60)


# ================================================================================ pre-write re-checks
def test_flag_off_means_no_google_call_at_all(w):
    fix = _approved(w)
    _pass(w, settings=get_settings())  # GMB_FIX_ENABLED=false
    assert fix_row(w["client"], fix["id"]).status == "APPROVED" and w["g"].fix_calls == []


def test_a_restricted_owner_is_never_written_for(w):
    fix = _approved(w)
    _pass(w, gate=FakeGate(RestrictionState.RESTRICTED))
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "account_restricted" and w["g"].fix_calls == []


def test_unknown_restriction_state_defers(w):
    fix = _approved(w)
    _pass(w, gate=FakeGate(RestrictionState.UNKNOWN))
    assert fix_row(w["client"], fix["id"]).status == "APPROVED" and w["g"].fix_calls == []


def test_expired_location_content_fails_with_location_content_expired(w):
    fix = _approved(w)

    async def _expire():
        async with database.session_scope() as s:
            await s.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(w["loc"]))
                            .values(google_content_expires_at=NOW - timedelta(seconds=1)))

    run(w["client"], _expire)
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "LOCATION_CONTENT_EXPIRED" and w["g"].fix_calls == []


def test_ownership_change_or_lost_verification_stops_the_write(w):
    fix = _approved(w)

    async def _unverify():
        async with database.session_scope() as s:
            await s.execute(update(GmbLocation).where(GmbLocation.id == uuid.UUID(w["loc"])).values(is_verified=False))

    run(w["client"], _unverify)
    _pass(w)
    assert fix_row(w["client"], fix["id"]).failure_code == "profile_not_verified" and w["g"].fix_calls == []


def test_tampered_consent_or_mask_is_refused(w):
    fix = _approved(w)
    set_fix(w["client"], fix["id"], approved_value=fix["values"]["approved"] + " extra")  # hash no longer matches
    _pass(w)
    assert fix_row(w["client"], fix["id"]).failure_code == "consent_invalid" and w["g"].fix_calls == []
    other = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_003")
    f2 = approve(w["client"], w["owner"], create(w["client"], w["owner"], other).json()["data"]["fix"]).json()["data"]
    set_fix(w["client"], f2["id"], update_mask="title")
    w["g"].fix_calls.clear()
    _pass(w)
    assert fix_row(w["client"], f2["id"]).failure_code == "mask_invalid" and w["g"].fix_calls == []


def test_an_approved_value_that_no_longer_validates_is_not_sent(w):
    fix = _approved(w)
    bad = "The best dentist in Badlapur!"
    set_fix(w["client"], fix["id"], approved_value=bad, approved_value_hash=D.content_hash(bad))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.failure_code == "validation_failed" and w["g"].writes() == []


def test_only_one_fix_per_location_executes_at_a_time(w):
    a = _approved(w)
    other = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_003")
    b = approve(w["client"], w["owner"], create(w["client"], w["owner"], other).json()["data"]["fix"]).json()["data"]
    # A FRESH lease: the module-level NOW is fixed at import, so in a long run (> GMB_FIX_CLAIM_TTL_SECONDS) the
    # sweep would rightly recover this "dead" lease first (M2.5: surfaced by the longer combined suite).
    set_fix(w["client"], a["id"], status="EXECUTING", claimed_at=datetime.now(timezone.utc), claim_token=uuid.uuid4())
    _pass(w)
    assert fix_row(w["client"], b["id"]).status == "APPROVED"  # waits for the location's in-flight write


# ================================================================================ leases + sweeps
def test_a_dead_lease_before_the_write_is_requeued(w):
    fix = _approved(w)
    set_fix(w["client"], fix["id"], status="EXECUTING", claimed_at=NOW - timedelta(hours=1), claim_token=uuid.uuid4(),
            attempt_count=1, next_attempt_at=None)
    _pass(w, settings=get_settings())  # sweeps run with the flag off too
    assert fix_row(w["client"], fix["id"]).status == "APPROVED"


def test_a_dead_lease_after_the_write_started_becomes_unknown(w):
    fix = _approved(w)
    set_fix(w["client"], fix["id"], status="EXECUTING", claimed_at=NOW - timedelta(hours=1), claim_token=uuid.uuid4(),
            google_request_started_at=NOW - timedelta(hours=1))
    _pass(w, settings=get_settings())
    assert fix_row(w["client"], fix["id"]).status == "UNKNOWN"


def test_sweeps_expire_proposals_and_interrupted_generations(w):
    fix = create(w["client"], w["owner"], w["action"]).json()["data"]["fix"]
    set_fix(w["client"], fix["id"], proposal_expires_at=NOW - timedelta(seconds=1))
    _pass(w, settings=get_settings())
    assert fix_row(w["client"], fix["id"]).status == "EXPIRED"
    other = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_003")
    g = create(w["client"], w["owner"], other).json()["data"]["fix"]
    set_fix(w["client"], g["id"], status="GENERATING", created_at=NOW - timedelta(hours=1))
    _pass(w, settings=get_settings())
    assert fix_row(w["client"], g["id"]).failure_code == "generation_interrupted"


def test_content_is_cleared_at_expiry_and_hashes_are_kept(w):
    fix = _approved(w)
    _pass(w)
    set_fix(w["client"], fix["id"], content_expires_at=NOW - timedelta(seconds=1))
    _pass(w, settings=get_settings())
    row = fix_row(w["client"], fix["id"])
    assert row.before_value is None and row.proposed_value is None and row.approved_value is None
    assert row.content_cleared_at is not None and row.before_hash and row.approved_value_hash
    assert row.status == "APPLIED"


def test_metadata_is_deleted_after_its_retention_but_never_while_active(w):
    done = _approved(w)
    _pass(w)
    set_fix(w["client"], done["id"], metadata_expires_at=NOW - timedelta(seconds=1))
    other = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_003")
    live = create(w["client"], w["owner"], other).json()["data"]["fix"]
    set_fix(w["client"], live["id"], metadata_expires_at=NOW - timedelta(seconds=1))
    _pass(w, settings=get_settings())
    assert fix_row(w["client"], done["id"]) is None and events(w["client"], done["id"]) == []
    assert fix_row(w["client"], live["id"]) is not None  # an active fix is never deleted


def test_an_approved_fix_whose_content_expired_is_expired_not_sent(w):
    fix = _approved(w)
    set_fix(w["client"], fix["id"], content_expires_at=NOW - timedelta(seconds=1))
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "EXPIRED" and w["g"].fix_calls == []


def test_a_deleted_account_cannot_be_written_for(w):
    fix = _approved(w)

    async def _detach():
        async with database.session_scope() as s:
            await s.execute(update(GmbAccount).where(GmbAccount.user_id == w["owner"])
                            .values(google_user_id=f"deleted-account:{uuid.uuid4()}", connected=False, refresh_token=None))

    run(w["client"], _detach)
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "account_deleted" and w["g"].fix_calls == []


def test_the_worker_never_rechecks_the_plan(w):
    from tests.fix_test_utils import drop_plan

    fix = _approved(w)
    from sendlo_shared.redis import RedisClient

    drop_plan(w["client"], RedisClient(get_settings().redis_url), w["owner"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED"  # approval + consent authorised execution


def test_no_fix_ever_targets_a_protected_field():
    import inspect

    from app.services.fix import executor

    src = inspect.getsource(executor)
    for forbidden in ("title", "categories", "storefrontAddress", "openInfo", "regularHours", "phoneNumbers"):
        assert f"update_mask=\"{forbidden}" not in src and f"'{forbidden}'" not in src
    assert ENABLED.gmb_fix_enabled and not get_settings().gmb_fix_enabled
    assert GmbAuditFix.__tablename__ == "gmb_audit_fixes"


# ================================================================================ audit M3 / L2 / malformed reads
STUFFED = "Skyra Dental is a dentist in Badlapur. Badlapur families trust our Badlapur clinic for dental care."


def test_worker_and_approval_give_the_same_verdict_for_the_same_text(w):
    """The text approval rejects (test_gmb_fix_api) is rejected by the worker too, with no Google write."""
    fix = _approved(w)
    set_fix(w["client"], fix["id"], approved_value=STUFFED, approved_value_hash=D.content_hash(STUFFED))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "validation_failed" and w["g"].writes() == []
    facts = D.validation_facts(w["g"].fix_profile, before_value=fix["values"]["current"])
    assert "keyword_stuffing" in D.validate_description(STUFFED, facts).codes  # the shared builder agrees


def test_a_malformed_google_read_is_never_interpreted(w):
    fix = _approved(w)
    saved = dict(w["g"].fix_profile)
    w["g"].fix_profile.clear()
    try:
        _pass(w)
    finally:
        w["g"].fix_profile.update(saved)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.failure_code is None and w["g"].writes() == []  # not STALE, not sent


def test_oauth_misconfiguration_is_retried_then_owner_retryable(w):
    """Audit L2: a Sendlo-side OAuth client misconfiguration is retried automatically (nothing was sent, the
    grant and consent stay valid); after the bounded attempts the owner may retry. Never a permanent failure."""
    from app.services.google_client import GoogleOAuthConfigurationError
    from tests.fix_test_utils import API, _auth_header

    fix = _approved(w)

    async def _expire_token():
        async with database.session_scope() as s:
            await s.execute(update(GmbAccount).where(GmbAccount.user_id == w["owner"])
                            .values(token_expires_at=NOW - timedelta(hours=1)))

    run(w["client"], _expire_token)
    w["g"].refresh_error = GoogleOAuthConfigurationError("invalid_client", grant_type="refresh_token",
                                                         oauth_error="invalid_client")
    for _ in range(3):
        _due_now(w, fix["id"])
        _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "attempts_exhausted" and row.failure_retryable
    assert w["g"].fix_calls == []  # nothing reached the profile
    assert "google_oauth_configuration" in [e[3] for e in events(w["client"], fix["id"])]
    w["g"].refresh_error = None
    r = w["client"].post(f"{API}/fixes/{fix['id']}/retry", json={}, headers=_auth_header(w["owner"]))
    assert r.status_code == 200 and r.json()["data"]["status"] == "APPROVED"
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED"
