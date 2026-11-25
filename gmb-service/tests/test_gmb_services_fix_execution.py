"""GMB-AUTOFIX P3.6: executing approved services fixes — scheduler, worker integration, the strict read-back policy,
one potentially-applied write per approval, and the independence of the P2 and P3 flags.

The real worker pass (`gmb_fix_worker.run_once`) and executor against real Postgres / Redis through the P2 fix
harness, with an in-memory fake Google whose services list changes only as the test scripts it. Never real Google.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.session import database
from app.main import app
from app.models.gmb_audit_fix import GmbAuditFixEvent
from app.services.fix.service_items import Editability, ServicesReadState
from app.services.fix.service_merge import (
    DescriptionFill,
    NewCatalogueService,
    NewCustomService,
    Readback,
    ServicesChange,
    merge,
    services_fingerprint,
    verify_readback,
)
from app.services.google_client import GoogleInvalidRequestError, GoogleRateLimitedError
from app.workers import gmb_fix_worker
from sendlo_shared.exceptions import ExternalServiceException
from tests.fix_test_utils import (
    API,
    ENABLED,
    FakeGate,
    _auth_header,
    _cleanup,
    _seed,
    approve,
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
    DENTIST,
    EXISTING_ITEMS,
    FINGERPRINT,
    IMPLANTS,
    SERVICES_ON,
    ServicesFakeGoogle,
)

BOTH = SERVICES_ON  # GMB_FIX_ENABLED and GMB_SERVICES_FIX_ENABLED
ONLY_P2 = SERVICES_ON.model_copy(update={"gmb_services_fix_enabled": False})
ONLY_P3 = SERVICES_ON.model_copy(update={"gmb_fix_enabled": False})
NEITHER = SERVICES_ON.model_copy(update={"gmb_fix_enabled": False, "gmb_services_fix_enabled": False})

# Existing list with a price, an unknown field, a described and an undescribed service.
ORIGINAL = copy.deepcopy(EXISTING_ITEMS)
ORIGINAL[0]["futureGoogleField"] = {"keep": [1, 2]}
ORIGINAL_FP = services_fingerprint(ORIGINAL)

BODY = {
    "base_fingerprint": ORIGINAL_FP,
    "catalogue": [{"service_type_id": IMPLANTS,
                   "description": {"mode": "OWNER", "text": "Replaces missing teeth with dental implants."}}],
    "custom": [{"display_name": "Sports mouthguards", "category": DENTIST, "category_confirmed": True,
                "description": {"mode": "OWNER", "text": "Mouthguards fitted for contact sports."}}],
    "fills": [{"index": 1, "description": {"mode": "OWNER", "text": "Custom night guards that protect teeth."}}],
}
CHANGE = ServicesChange(
    additions=(NewCatalogueService(IMPLANTS, "Replaces missing teeth with dental implants."),
               NewCustomService(DENTIST, "Sports mouthguards", "Mouthguards fitted for contact sports.", "en")),
    fills=(DescriptionFill(1, "Custom night guards that protect teeth."),))


def _state(items, **over) -> ServicesReadState:
    base = dict(items=tuple(copy.deepcopy(items)), editability=Editability.EDITABLE, pending=False, language_code="en",
                primary_category=DENTIST, additional_categories=())
    base.update(over)
    return ServicesReadState(**base)


EXPECTED = merge(_state(ORIGINAL), CHANGE)


# =========================================================================================== the read-back policy
def test_readback_exactly_as_expected_is_verified():
    assert verify_readback(ORIGINAL, CHANGE, _state(EXPECTED)) is Readback.VERIFIED


def test_readback_identical_to_the_original_is_unchanged():
    assert verify_readback(ORIGINAL, CHANGE, _state(ORIGINAL)) is Readback.UNCHANGED


def _tampered(how):
    items = copy.deepcopy(EXPECTED)
    if how == "price":
        items[0]["price"]["units"] = "801"
    elif how == "unknown_field_dropped":
        del items[0]["futureGoogleField"]
    elif how == "field_added_by_google":
        items[1]["freeFormServiceItem"]["label"]["normalizedBy"] = "google"
    elif how == "existing_description_changed":
        items[0]["structuredServiceItem"]["description"] = "Scale and polish!"
    elif how == "reordered":
        items[0], items[1] = items[1], items[0]
    elif how == "existing_removed":
        items.pop(0)
    elif how == "addition_missing":
        items.pop()
    elif how == "deduplicated_by_google":  # Google's documented automatic de-duplication of service items
        items[-1] = copy.deepcopy(items[-2])
        items.pop()
    elif how == "fill_missing":
        del items[1]["freeFormServiceItem"]["label"]["description"]
    elif how == "unexpected_item":
        items.append({"structuredServiceItem": {"serviceTypeId": "job_type_id:something_else"}})
    elif how == "addition_rewritten":
        items[-1]["freeFormServiceItem"]["label"]["displayName"] = "Sports Mouthguards"
    return items


@pytest.mark.parametrize("how", ["price", "unknown_field_dropped", "field_added_by_google",
                                 "existing_description_changed", "reordered", "existing_removed",
                                 "addition_missing", "deduplicated_by_google", "fill_missing", "unexpected_item",
                                 "addition_rewritten"])
def test_any_other_readback_is_a_mismatch_never_success(how):
    assert verify_readback(ORIGINAL, CHANGE, _state(_tampered(how))) is Readback.MISMATCH


def test_a_custom_addition_under_a_category_google_no_longer_lists_cannot_be_verified():
    assert verify_readback(ORIGINAL, CHANGE, _state(EXPECTED, primary_category="categories/gcid:bakery")) \
        is Readback.MISMATCH


def test_the_expected_list_preserves_every_existing_item_exactly():
    assert EXPECTED[0] == ORIGINAL[0]  # price and unknown field untouched
    assert EXPECTED[1]["freeFormServiceItem"]["label"]["description"] == "Custom night guards that protect teeth."
    assert {k: v for k, v in EXPECTED[1]["freeFormServiceItem"]["label"].items() if k != "description"} == \
        ORIGINAL[1]["freeFormServiceItem"]["label"]
    assert len(EXPECTED) == len(ORIGINAL) + 2


# =========================================================================================== fake Google
class ExecGoogle(ServicesFakeGoogle):
    """`on_write`: apply | noop | dedupe | pending | apply_then_fail. `svc_errors[validate|write]`: FIFO of
    exceptions for the next dry run / write (None = succeed). `read_errors`: FIFO for the next services reads."""

    def __init__(self):
        super().__init__()
        self.service_items = copy.deepcopy(ORIGINAL)
        self.svc_calls: list[tuple[str, list]] = []
        self.svc_errors = {"validate": [], "write": []}
        self.read_errors: list = []
        self.on_write = "apply"

    async def get_location_services(self, *, access_token, location_resource):
        if self.read_errors:
            exc = self.read_errors.pop(0)
            if exc is not None:
                raise exc
        return await super().get_location_services(access_token=access_token, location_resource=location_resource)

    async def patch_location_service_items(self, *, access_token, location_resource, service_items, validate_only):
        kind = "validate" if validate_only else "write"
        self.svc_calls.append((kind, copy.deepcopy(service_items)))
        queue = self.svc_errors[kind]
        if validate_only:
            if queue and (exc := queue.pop(0)) is not None:
                raise exc
            return {}
        if queue and queue[0] is not None and self.on_write != "apply_then_fail":
            raise queue.pop(0)  # rejected before anything was applied
        if self.on_write in ("apply", "apply_then_fail", "pending"):
            self.service_items = copy.deepcopy(service_items)
        elif self.on_write == "dedupe":
            self.service_items = copy.deepcopy(service_items)[:-1]
        if self.on_write == "pending":
            self.services_metadata = {**self.services_metadata, "hasPendingEdits": True}
        if queue and (exc := queue.pop(0)) is not None:
            raise exc  # apply_then_fail: Google applied it, but the answer never arrived
        return {}

    def writes_of(self, kind: str) -> list[list]:
        return [items for k, items in self.svc_calls if k == kind]


@pytest.fixture()
def w(monkeypatch):
    owner, g = uuid.uuid4(), ExecGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g, settings=SERVICES_ON)
    try:
        with TestClient(app) as client:
            action = seed_action(client, owner, loc, check_id="SVC_003")
            grant_plan(client, redis, owner)
            run(client, lambda: redis.client.delete(f"ratelimit:gmb-fix-edits:{loc}"))
            yield {"client": client, "owner": owner, "loc": loc, "action": action, "g": g, "redis": redis}
    finally:
        uninstall()
        _cleanup(loc)


def _approved(w, body=None) -> dict:
    created = w["client"].post(f"{API}/actions/{w['action']}/services-fixes", json=body or BODY,
                               headers=_auth_header(w["owner"]))
    assert created.status_code == 201, created.text
    fix = created.json()["data"]["fix"]
    approved = w["client"].post(f"{API}/fixes/{fix['id']}/approve-services", headers=_auth_header(w["owner"]), json={
        "expected_version": fix["version"], "approved_fingerprint": fix["services"]["base_fingerprint"],
        "proposal_hash": fix["services"]["proposal_hash"], "consent": True})
    assert approved.status_code == 200, approved.text
    w["g"].svc_calls.clear()
    return approved.json()["data"]


def _pass(w, settings=BOTH, gate=None) -> int:
    run(w["client"], lambda: w["redis"].client.delete(f"ratelimit:gmb-fix-edits:{w['loc']}"))
    return worker_pass(w["client"], w["g"], settings=settings, gate=gate)


def _events(w, fix_id) -> list[tuple[str, str]]:
    async def _impl():
        async with database.session_scope() as session:
            rows = await session.scalars(select(GmbAuditFixEvent).where(GmbAuditFixEvent.fix_id == uuid.UUID(fix_id))
                                         .order_by(GmbAuditFixEvent.created_at))
            return [(e.to_status, e.code) for e in rows]
    return run(w["client"], _impl)


def _due(w, fix_id, **extra):
    set_fix(w["client"], fix_id, next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1), **extra)


# =========================================================================================== success path
def test_an_approved_proposal_is_scheduled_dry_run_written_once_and_verified(w):
    fix = _approved(w)
    assert fix_row(w["client"], fix["id"]).next_attempt_at is None  # approval alone schedules nothing
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPLIED" and row.applied_at is not None and row.google_request_started_at is not None
    dry, real = w["g"].writes_of("validate"), w["g"].writes_of("write")
    assert len(dry) == 1 and len(real) == 1 and dry[0] == real[0] == EXPECTED  # same, complete, merged list
    assert w["g"].service_items == EXPECTED
    assert w["g"].service_items[0] == ORIGINAL[0]  # price + unknown field preserved, first in place
    codes = [c for _, c in _events(w, fix["id"])]
    assert codes.index("services_scheduled") < codes.index("claimed") < codes.index("readback_matches")
    _pass(w)  # nothing more happens to an applied fix
    assert len(w["g"].writes_of("write")) == 1


def test_the_list_is_reread_and_fingerprint_checked_right_before_writing(w):
    fix = _approved(w)
    reads = w["g"].services_reads
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED"
    assert w["g"].services_reads - reads >= 2  # before the dry run, and the read-back after the write


# =========================================================================================== flags
@pytest.mark.parametrize("settings", [ONLY_P2, ONLY_P3, NEITHER], ids=["only_p2", "only_p3", "neither"])
def test_services_fixes_run_only_with_both_flags(w, settings):
    fix = _approved(w)
    _pass(w, settings=settings)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.next_attempt_at is None and row.attempt_count == 0
    assert w["g"].svc_calls == [] and "services_scheduled" not in [c for _, c in _events(w, fix["id"])]


@pytest.mark.parametrize("settings", [ONLY_P3, ONLY_P2], ids=["only_p3", "only_p2"])
def test_the_executor_itself_requires_both_flags_even_called_directly(w, settings):
    """Defence in depth: not relying on the worker's early return when GMB_FIX_ENABLED is off — the executor alone
    neither schedules, claims, reconciles nor runs a services fix unless both flags are on."""
    fix = _approved(w)

    async def everything():
        async with database.session_scope() as session:
            scheduled = await gmb_fix_worker.build_executor(session, settings, google=w["g"]).schedule_services()
        _due_inline = datetime.now(timezone.utc) - timedelta(seconds=1)
        async with database.session_scope() as session:
            from app.models.gmb_audit_fix import GmbAuditFix

            row = await session.get(GmbAuditFix, uuid.UUID(fix["id"]))
            row.next_attempt_at = _due_inline  # due anyway: still never claimed
        async with database.session_scope() as session:
            claimed = await gmb_fix_worker.build_executor(session, settings, google=w["g"]).claim_due()
        return scheduled, [c for c in claimed if str(c[0]) == fix["id"]]

    scheduled, claimed = run(w["client"], everything)
    assert scheduled == 0 and claimed == []
    assert fix_row(w["client"], fix["id"]).status == "APPROVED" and w["g"].svc_calls == []


def test_a_disabled_services_fix_never_takes_description_claim_capacity(w, monkeypatch):
    fix = _approved(w)
    _due(w, fix["id"])  # due, but services disabled: must not be claimed
    desc_action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    desc = create(w["client"], w["owner"], desc_action, source="OWNER",
                  text="Skyra Dental is a dentist in Badlapur offering check-ups and cleaning.").json()["data"]["fix"]
    assert approve(w["client"], w["owner"], desc).status_code == 200
    one_slot = ONLY_P2.model_copy(update={"gmb_fix_batch_size": 1})
    _pass(w, settings=one_slot)
    assert fix_row(w["client"], desc["id"]).status == "APPLIED"  # P2 ran, in the only slot
    assert fix_row(w["client"], fix["id"]).status == "APPROVED" and w["g"].svc_calls == []


def test_p2_description_fixes_run_with_only_gmb_fix_enabled(w):
    desc_action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    desc = create(w["client"], w["owner"], desc_action, source="OWNER",
                  text="Skyra Dental is a dentist in Badlapur offering check-ups and cleaning.").json()["data"]["fix"]
    approve(w["client"], w["owner"], desc)
    _pass(w, settings=ONLY_P2)
    assert fix_row(w["client"], desc["id"]).status == "APPLIED" and w["g"].svc_calls == []


# =========================================================================================== scheduler
def _schedule(w, settings=BOTH) -> int:
    async def _impl():
        async with database.session_scope() as session:
            return await gmb_fix_worker.build_executor(session, settings, google=w["g"]).schedule_services()
    return run(w["client"], _impl)


def test_the_scheduler_is_idempotent_and_never_calls_google(w):
    fix = _approved(w)
    reads = w["g"].services_reads
    assert _schedule(w) == 1 and _schedule(w) == 0
    assert [c for _, c in _events(w, fix["id"])].count("services_scheduled") == 1
    assert w["g"].services_reads == reads and w["g"].svc_calls == []
    assert fix_row(w["client"], fix["id"]).status == "APPROVED"  # scheduled, not executed


def test_concurrent_schedulers_schedule_once(w):
    fix = _approved(w)

    async def both():
        async def one():
            async with database.session_scope() as session:
                return await gmb_fix_worker.build_executor(session, BOTH, google=w["g"]).schedule_services()
        return await asyncio.gather(one(), one(), one())

    assert sum(run(w["client"], both)) == 1
    assert [c for _, c in _events(w, fix["id"])].count("services_scheduled") == 1


@pytest.mark.parametrize("tamper", [
    {"consent_text_version": "fix-consent-1"},  # a P2 description consent
    {"approved_by": uuid.uuid4()},
    {"google_request_started_at": datetime.now(timezone.utc)},
    {"content_expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)},
    {"status": "PROPOSED"},
    {"approved_value_hash": None},
])
def test_the_scheduler_only_schedules_valid_approved_services_fixes(w, tamper):
    fix = _approved(w)
    set_fix(w["client"], fix["id"], **tamper)
    assert _schedule(w) == 0
    assert fix_row(w["client"], fix["id"]).next_attempt_at is None


# =========================================================================================== refusals before writing
def test_a_list_changed_on_google_after_approval_makes_the_fix_stale(w):
    fix = _approved(w)
    w["g"].service_items[0]["price"]["units"] = "900"
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "STALE" and row.failure_code == "google_value_changed" and w["g"].svc_calls == []


def test_a_non_editable_list_fails_without_writing(w):
    fix = _approved(w)
    w["g"].services_metadata = {"canModifyServiceList": False}
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "service_list_not_editable" and w["g"].svc_calls == []


def test_unknown_editability_retries_without_consuming_an_attempt(w):
    fix = _approved(w)
    w["g"].services_metadata = {}
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0 and w["g"].svc_calls == []


def test_an_unreadable_list_retries_without_writing(w):
    fix = _approved(w)
    w["g"].service_items = "not a list"
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and w["g"].svc_calls == []


def test_a_confirmed_inactive_plan_fails_without_writing(w):
    fix = _approved(w)
    drop_plan(w["client"], w["redis"], w["owner"])
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "plan_required" and w["g"].svc_calls == []


def test_an_unreadable_entitlement_retries_without_consuming_an_attempt(w, monkeypatch):
    from app.services.fix import service_kind
    from app.services.fix.entitlement import EntitlementUnavailableException

    async def unavailable(redis, user_id):
        raise EntitlementUnavailableException()

    monkeypatch.setattr(service_kind, "require_paid_plan", unavailable)
    fix = _approved(w)
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.attempt_count == 0 and w["g"].svc_calls == []


def test_a_restricted_owner_is_never_written_for(w):
    from sendlo_shared.account_restrictions import RestrictionState

    fix = _approved(w)
    _pass(w, gate=FakeGate(RestrictionState.RESTRICTED))
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "account_restricted" and w["g"].svc_calls == []


def test_a_p2_consent_never_authorises_a_services_write(w):
    fix = _approved(w)
    _due(w, fix["id"], consent_text_version="fix-consent-1")
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "consent_invalid" and w["g"].svc_calls == []


def test_a_tampered_approved_value_never_executes(w):
    fix = _approved(w)
    payload = json.loads(fix_row(w["client"], fix["id"]).approved_value)
    payload["additions"].append({"type": "catalogue", "service_type_id": "job_type_id:extra", "description": None,
                                 "description_source": "none"})
    _due(w, fix["id"], approved_value=json.dumps(payload))  # hash no longer matches
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "consent_invalid" and w["g"].svc_calls == []


def test_the_approved_change_is_revalidated_against_fresh_facts_before_writing(w):
    fix = _approved(w)
    w["g"].categories_by_name[DENTIST]["serviceTypes"] = [  # Google no longer lists the approved catalogue service
        t for t in w["g"].categories_by_name[DENTIST]["serviceTypes"] if t["serviceTypeId"] != IMPLANTS]
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "validation_failed" and w["g"].svc_calls == []


def test_more_than_ten_additions_never_reach_google_even_if_the_approval_says_so(w):
    from app.services.fix.service_proposals import _canonical, proposal_hash

    fix = _approved(w)
    payload = json.loads(fix_row(w["client"], fix["id"]).approved_value)
    payload["additions"] = [{"type": "catalogue", "service_type_id": f"job_type_id:s{i}", "description": None,
                             "description_source": "none"} for i in range(11)]
    value = _canonical(payload)
    _due(w, fix["id"], approved_value=value, approved_value_hash=proposal_hash(value))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "services_merge_rejected" and w["g"].svc_calls == []


# =========================================================================================== Google errors
def test_a_rejected_dry_run_fails_and_nothing_is_written(w):
    fix = _approved(w)
    w["g"].svc_errors["validate"].append(GoogleInvalidRequestError("bad", status_code=400, google_status="INVALID_ARGUMENT"))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "google_rejected"
    assert w["g"].writes_of("write") == [] and row.google_request_started_at is None


def test_a_definitively_rejected_write_fails_without_a_resend(w):
    fix = _approved(w)
    w["g"].svc_errors["write"].append(GoogleInvalidRequestError("bad", status_code=400, google_status="INVALID_ARGUMENT"))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "google_rejected" and len(w["g"].writes_of("write")) == 1
    _pass(w)
    assert len(w["g"].writes_of("write")) == 1


def test_a_rate_limited_write_changed_nothing_and_may_be_retried(w):
    fix = _approved(w)
    w["g"].svc_errors["write"].append(GoogleRateLimitedError("slow down", retry_after_seconds=1))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "APPROVED" and row.google_request_started_at is None  # nothing applied: not a write
    _due(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 2


# =========================================================================================== ambiguous outcomes
def test_an_ambiguous_write_is_reconciled_by_reading_and_applied_without_a_resend(w):
    fix = _approved(w)
    w["g"].on_write = "apply_then_fail"
    w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "UNKNOWN" and row.google_request_started_at is not None
    _due(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 1


def test_an_ambiguous_write_google_never_applied_stays_unknown_then_fails_never_resent(w):
    fix = _approved(w)
    w["g"].svc_errors["write"].append(ExternalServiceException("timeout"))  # rejected before applying
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "UNKNOWN"
    for _ in range(3):  # reconciliation inside the window: reads only, still UNKNOWN
        _due(w, fix["id"])
        _pass(w)
        assert fix_row(w["client"], fix["id"]).status == "UNKNOWN"
    started = datetime.now(timezone.utc) - timedelta(hours=25)
    _due(w, fix["id"], google_request_started_at=started)
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "write_not_applied"
    assert len(w["g"].writes_of("write")) == 1  # never resent


def test_an_unchanged_readback_after_a_successful_write_is_never_resent(w):
    fix = _approved(w)
    w["g"].on_write = "noop"
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "UNKNOWN" and ("UNKNOWN", "readback_unchanged") in _events(w, fix["id"])
    _due(w, fix["id"])
    _pass(w)
    assert len(w["g"].writes_of("write")) == 1 and fix_row(w["client"], fix["id"]).status == "UNKNOWN"
    _due(w, fix["id"], google_request_started_at=datetime.now(timezone.utc) - timedelta(hours=25))
    _pass(w)
    assert fix_row(w["client"], fix["id"]).failure_code == "write_not_applied"


def test_a_readback_mismatch_fails_and_is_never_reported_as_success(w):
    fix = _approved(w)
    w["g"].on_write = "dedupe"  # Google dropped an approved service
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status == "FAILED" and row.failure_code == "readback_mismatch" and row.applied_at is None
    assert len(w["g"].writes_of("write")) == 1
    _pass(w)
    assert len(w["g"].writes_of("write")) == 1


def test_a_failed_readback_is_unknown_then_reconciled(w):
    fix = _approved(w)
    original = w["g"].get_location_services
    calls = {"n": 0}

    async def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 2:  # the read-back right after the write
            raise ExternalServiceException("read failed")
        return await original(**kw)

    w["g"].get_location_services = flaky
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "UNKNOWN"
    _due(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 1


def test_a_write_under_google_review_is_pending_then_applied(w):
    fix = _approved(w)
    w["g"].on_write = "pending"
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "ACCEPTED_PENDING_GOOGLE"
    w["g"].services_metadata = {**w["g"].services_metadata, "hasPendingEdits": False}
    _due(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 1


def test_a_lease_that_died_after_the_write_started_is_only_ever_read(w):
    fix = _approved(w)
    _due(w, fix["id"], status="EXECUTING", claim_token=uuid.uuid4(),
         claimed_at=datetime.now(timezone.utc) - timedelta(hours=2),
         google_request_started_at=datetime.now(timezone.utc) - timedelta(hours=2))
    w["g"].service_items = copy.deepcopy(EXPECTED)  # Google did apply it before the worker died
    _pass(w)  # sweep -> UNKNOWN; reconcile -> read
    _due(w, fix["id"])
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and w["g"].writes_of("write") == []


def test_an_approved_fix_whose_write_already_started_is_never_written_again(w):
    fix = _approved(w)
    _due(w, fix["id"], google_request_started_at=datetime.now(timezone.utc))
    _pass(w)
    row = fix_row(w["client"], fix["id"])
    assert row.status in ("UNKNOWN", "FAILED") and w["g"].svc_calls == []
    assert ("UNKNOWN", "write_already_started") in _events(w, fix["id"])


# =========================================================================================== concurrency
def test_duplicate_claims_execute_once(w):
    fix = _approved(w)
    assert _schedule(w) == 1

    async def claim_twice():
        async def one():
            async with database.session_scope() as session:
                return await gmb_fix_worker.build_executor(session, BOTH, google=w["g"]).claim_due()
        return await asyncio.gather(one(), one())

    claims = [c for batch in run(w["client"], claim_twice) for c in batch if str(c[0]) == fix["id"]]
    assert len(claims) == 1  # skip-locked claiming: one worker gets it
    (fix_id, token), = claims

    async def execute():
        async with database.session_scope() as session:
            return await gmb_fix_worker.build_executor(session, BOTH, google=w["g"]).execute(fix_id, token)

    assert run(w["client"], execute) == "APPLIED"

    async def stale_token():  # a token that isn't the fix's current claim does nothing at all
        async with database.session_scope() as session:
            return await gmb_fix_worker.build_executor(session, BOTH, google=w["g"]).execute(fix_id, uuid.uuid4())

    assert run(w["client"], stale_token) == "lost_claim" and len(w["g"].writes_of("write")) == 1


def test_two_worker_passes_at_once_write_once(w):
    fix = _approved(w)

    async def two_passes():
        from app.core.config import get_settings
        from sendlo_shared.redis import RedisClient

        async def one():
            return await gmb_fix_worker.run_once(settings=BOTH, google=w["g"], redis=RedisClient(get_settings().redis_url),
                                                 gate=FakeGate())
        return await asyncio.gather(one(), one())

    run(w["client"], two_passes)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED"
    assert len(w["g"].writes_of("write")) == 1 and len(w["g"].writes_of("validate")) == 1


def test_one_executing_fix_per_location_is_shared_with_description_fixes(w):
    fix = _approved(w)
    desc_action = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    desc = create(w["client"], w["owner"], desc_action, source="OWNER",
                  text="Skyra Dental is a dentist in Badlapur offering check-ups and cleaning.").json()["data"]["fix"]
    approve(w["client"], w["owner"], desc)
    set_fix(w["client"], desc["id"], status="EXECUTING", claim_token=uuid.uuid4(),
            claimed_at=datetime.now(timezone.utc))  # a description write in progress for this location
    assert _schedule(w) == 1

    async def claim():
        async with database.session_scope() as session:
            return await gmb_fix_worker.build_executor(session, BOTH, google=w["g"]).claim_due()

    assert [c for c in run(w["client"], claim) if str(c[0]) == fix["id"]] == []
    assert fix_row(w["client"], fix["id"]).status == "APPROVED" and w["g"].svc_calls == []


def test_an_approval_replay_cannot_cause_a_second_execution(w):
    fix = _approved(w)
    _pass(w)
    replay = w["client"].post(f"{API}/fixes/{fix['id']}/approve-services", headers=_auth_header(w["owner"]), json={
        "expected_version": fix["version"], "approved_fingerprint": fix["services"]["base_fingerprint"],
        "proposal_hash": fix["services"]["proposal_hash"], "consent": True})
    assert replay.status_code == 409
    _pass(w)
    assert fix_row(w["client"], fix["id"]).status == "APPLIED" and len(w["g"].writes_of("write")) == 1
