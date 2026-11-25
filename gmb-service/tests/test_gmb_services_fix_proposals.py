"""GMB-AUTOFIX P3.4: services proposals (`app.services.fix.service_proposals`).

Two layers:
- the description generator, pure (fake AI router; no database, no network);
- the proposal service against real Postgres / Redis through the P2 fix harness (`tests.fix_test_utils`, committed
  rows cleaned up per test) with a fake Google client whose services reads are served from memory and whose write
  methods only record — and must stay unused. Never real Google, never a Google write, never the worker executing.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.api import deps
from app.db.session import database
from app.main import app
from app.models.gmb_audit_fix import FIX_KIND_SERVICE_ITEMS, GmbAuditFix
from app.services.fix.description import DescriptionFacts
from app.services.fix.service import ProposalLimitReachedException
from app.services.fix.service_merge import (
    DescriptionFill,
    NewCatalogueService,
    NewCustomService,
    ServicesChange,
    services_fingerprint,
)
from app.services.fix.service_proposals import (
    MAX_AI_ATTEMPTS,
    SERVICES_CHECKS,
    CatalogueChoice,
    CustomChoice,
    Describe,
    DescriptionRequest,
    FillChoice,
    GmbServicesFixService,
    ServiceDescriptionGenerator,
    ServicesChangeInvalidException,
    ServicesSelection,
    build_messages,
    payload_to_change,
    template_service_description,
)
from app.services.fix.service_validation import FREE_FORM, STRUCTURED, ExistingService, ServicesFacts
from sendlo_shared.exceptions import AppException, ExternalServiceException
from tests.fix_test_utils import (
    ENABLED,
    FixFakeGoogle,
    _cleanup,
    _seed,
    drop_plan,
    grant_plan,
    install,
    run,
    seed_action,
    uninstall,
    worker_pass,
)

DENTIST = "categories/gcid:dentist"
CLEANING, IMPLANTS, WHITENING = "job_type_id:teeth_cleaning", "job_type_id:dental_implants", "job_type_id:whitening"


# =========================================================================================== fake AI router
class _Res:
    def __init__(self, parsed, finish="stop"):
        self.parsed, self.finish_reason, self.model = parsed, finish, "m-1"
        self.prompt_tokens, self.completion_tokens = 100, 30


class _RR:
    def __init__(self, res):
        self.result, self.provider, self.model = res, "OPENAI", "m-1"


class _Router:
    """Each `run` takes the next scripted output (one per run); records what it was asked."""

    def __init__(self, outputs):
        self.outputs, self.calls, self.users = list(outputs), 0, []

    async def run(self, *, system, user, max_output_tokens, json_schema, validate, log_context):
        from sendlo_ai import AIErrorKind, AIOutputRejected, ProviderError

        self.calls += 1
        self.users.append(json.loads(user))
        if not self.outputs:
            raise ProviderError(AIErrorKind.SERVER_ERROR, detail="no more scripted outputs")
        out = self.outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        res = _Res(out)
        try:
            validate(res)
        except AIOutputRejected:
            raise ProviderError(AIErrorKind.SERVER_ERROR, detail="rejected") from None
        return _RR(res)


def _remote(router, **update):
    s = ENABLED.model_copy(update={"gmb_fix_ai_provider": "remote", **update})

    async def factory():
        return router

    return ServiceDescriptionGenerator(settings=s, router_factory=factory)


# =========================================================================================== pure: facts + requests
PURE_FACTS = ServicesFacts(
    location_categories=(DENTIST,),
    eligible_service_types={DENTIST: frozenset({CLEANING, IMPLANTS})},
    service_type_names={CLEANING: "Teeth cleaning", IMPLANTS: "Dental implants"},
    owner_entered_names=("Night guards",),
    existing=(ExistingService(STRUCTURED, "Teeth cleaning"),),
    known_places=("Badlapur",),
    grounding=DescriptionFacts(business_name="Skyra Dental", categories=("Dentist",), locality="Badlapur",
                               language="en"),
)


def _req(key, *, kind=STRUCTURED, name="Dental implants", tid=IMPLANTS):
    if kind == STRUCTURED:
        return DescriptionRequest(key, kind, name, 300,
                                  lambda text: ServicesChange(additions=(NewCatalogueService(tid, text),)))
    return DescriptionRequest(key, kind, name, 250,
                              lambda text: ServicesChange(additions=(NewCustomService(DENTIST, name, text),)))


GOOD_A = "Replaces missing teeth with dental implants."
GOOD_B = "Custom night guards that protect teeth during sleep."


@pytest.mark.asyncio
async def test_ai_descriptions_are_validated_and_kept_per_key():
    router = _Router([{"descriptions": [{"key": "a0", "description": GOOD_A}, {"key": "a1", "description": GOOD_B}]}])
    out = await _remote(router).generate([_req("a0"), _req("a1", kind=FREE_FORM, name="Night guards")], PURE_FACTS)
    assert out.descriptions == {"a0": GOOD_A, "a1": GOOD_B} and out.sources == {"a0": "ai", "a1": "ai"}
    assert out.unresolved == [] and out.ai_attempts == 1 and router.calls == 1
    assert (out.provider, out.prompt_tokens, out.completion_tokens) == ("OPENAI", 100, 30)


@pytest.mark.asyncio
async def test_only_invalid_items_are_retried_within_the_bound_then_templated():
    router = _Router([
        {"descriptions": [{"key": "a0", "description": GOOD_A},
                          {"key": "a1", "description": "The best night guards in town!!"}]},
        {"descriptions": [{"key": "a1", "description": "Call 98765 43210 for night guards."}]},
    ])
    out = await _remote(router).generate([_req("a0"), _req("a1", kind=FREE_FORM, name="Night guards")], PURE_FACTS)
    assert router.calls == MAX_AI_ATTEMPTS == 2
    assert [s["key"] for s in router.users[1]["services"]] == ["a1"]  # the retry asks only for what failed
    assert out.sources == {"a0": "ai", "a1": "template"}
    assert out.descriptions["a1"] == "Night guards from Skyra Dental in Badlapur."
    assert {"promotional_language", "contains_phone"} <= set(out.validation_codes)


@pytest.mark.asyncio
async def test_retries_are_bounded_even_when_ai_keeps_failing():
    bad = {"descriptions": [{"key": "a0", "description": "Guaranteed results!"}]}
    router = _Router([bad, bad, bad, bad])
    out = await _remote(router).generate([_req("a0")], PURE_FACTS)
    assert router.calls == MAX_AI_ATTEMPTS and out.ai_attempts == MAX_AI_ATTEMPTS
    assert out.sources == {"a0": "template"}  # the validated fallback


@pytest.mark.asyncio
async def test_ai_never_supplies_a_name_and_unrequested_keys_are_ignored():
    router = _Router([{"descriptions": [{"key": "a0", "description": GOOD_A},
                                        {"key": "zz", "description": "Root canal treatment."}]}])
    out = await _remote(router).generate([_req("a0")], PURE_FACTS)
    assert set(out.descriptions) == {"a0"}  # only the key we asked about is read; there is no name field to read
    sent = router.users[0]["services"]
    assert sent == [{"key": "a0", "service": "Dental implants", "max_characters": 300}]


@pytest.mark.parametrize("output", [{"descriptions": "x"}, {"other": []}, {"descriptions": [{"key": "a0"}]},
                                    {"descriptions": [{"key": "a0", "description": 5}]}, "not json"])
@pytest.mark.asyncio
async def test_malformed_ai_output_falls_back_to_the_template(output):
    out = await _remote(_Router([output])).generate([_req("a0")], PURE_FACTS)
    assert out.sources == {"a0": "template"}


@pytest.mark.asyncio
async def test_provider_problems_fall_back_to_the_template():
    from sendlo_ai import AIErrorKind, ProviderError

    out = await _remote(_Router([ProviderError(AIErrorKind.SERVER_ERROR, detail="down")])).generate([_req("a0")],
                                                                                                  PURE_FACTS)
    assert out.sources == {"a0": "template"}
    s = ENABLED.model_copy(update={"gmb_fix_ai_provider": "remote"})

    async def broken():
        raise RuntimeError("no provider config")

    out = await ServiceDescriptionGenerator(settings=s, router_factory=broken).generate([_req("a0")], PURE_FACTS)
    assert out.sources == {"a0": "template"} and out.ai_attempts == 0


@pytest.mark.asyncio
async def test_the_template_is_validated_too_and_never_bypasses_the_rules():
    promo = ServicesFacts(**{**PURE_FACTS.__dict__,
                             "grounding": DescriptionFacts(business_name="Best Dental", locality="Badlapur")})
    out = await ServiceDescriptionGenerator(settings=ENABLED).generate([_req("a0")], promo)  # template mode
    assert out.descriptions == {} and out.unresolved == ["a0"]
    assert "promotional_language" in out.validation_codes


def test_the_template_uses_only_approved_facts():
    assert template_service_description("Teeth cleaning", PURE_FACTS) == "Teeth cleaning from Skyra Dental in Badlapur."
    bare = ServicesFacts(**{**PURE_FACTS.__dict__, "grounding": DescriptionFacts()})
    assert template_service_description("Teeth cleaning", bare) == "Teeth cleaning."
    assert template_service_description(None, PURE_FACTS) is None


def test_the_prompt_carries_only_facts_and_the_owners_items():
    system, user = build_messages([_req("a0")], PURE_FACTS)
    payload = json.loads(user)
    assert set(payload) == {"business_name", "categories", "places", "language", "owner_context", "owner_services",
                            "forbidden_topics", "services"}
    assert payload["places"] == ["Badlapur"] and payload["services"][0]["key"] == "a0"
    assert "Never rename a service" in system and "never suggest or add another service" in system
    assert "Never invent" in system


def test_services_checks_come_from_the_catalogue_marker():
    assert SERVICES_CHECKS == {"REL_006", "SVC_001", "SVC_002", "SVC_003", "SVC_004", "SVC_008", "SVC_009"}
    assert "SVC_006" not in SERVICES_CHECKS and "SVC_007" not in SERVICES_CHECKS  # manual guidance (decision 1)


def test_the_stored_payload_round_trips_to_the_change():
    from app.services.fix.service_proposals import _payload

    change = ServicesChange(additions=(NewCatalogueService(CLEANING, GOOD_A),
                                       NewCustomService(DENTIST, "Night guards", None, "en")),
                            fills=(DescriptionFill(0, GOOD_B),))
    payload = json.loads(json.dumps(_payload(base_fingerprint="f" * 64, change=change, sources={"a0": "ai"},
                                             unfilled=[], undescribed=[1])))
    assert payload_to_change(payload) == change
    assert payload["base_fingerprint"] == "f" * 64 and payload["undescribed"] == [1]


# =========================================================================================== DB: fake Google
EXISTING_ITEMS = [
    {"structuredServiceItem": {"serviceTypeId": CLEANING, "description": "Scale and polish."},
     "price": {"currencyCode": "INR", "units": "800"}},
    {"freeFormServiceItem": {"category": DENTIST, "label": {"displayName": "Night guards", "languageCode": "en"}}},
]


class ServicesFakeGoogle(FixFakeGoogle):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.service_items = copy.deepcopy(EXISTING_ITEMS)
        self.services_metadata = {"canModifyServiceList": True, "hasPendingEdits": False}
        self.categories_by_name = {DENTIST: {"name": DENTIST, "serviceTypes": [
            {"serviceTypeId": CLEANING, "displayName": "Teeth cleaning"},
            {"serviceTypeId": IMPLANTS, "displayName": "Dental implants"}]}}
        self.services_reads = 0
        self.services_writes: list = []

    async def get_location_services(self, *, access_token, location_resource):
        self.services_reads += 1
        return {"name": location_resource, "languageCode": "en", "categories": self.fix_profile["categories"],
                "serviceItems": copy.deepcopy(self.service_items), "metadata": dict(self.services_metadata)}

    async def patch_location_service_items(self, **kw):  # must never be called in P3.4
        self.services_writes.append(kw)
        return {}


SERVICES_ON = ENABLED.model_copy(update={"gmb_services_fix_enabled": True})
FINGERPRINT = services_fingerprint(EXISTING_ITEMS)


@pytest.fixture()
def w(monkeypatch):
    owner, g = uuid.uuid4(), ServicesFakeGoogle()
    loc = _seed(owner, g)
    redis = install(monkeypatch, g, settings=SERVICES_ON)
    try:
        with TestClient(app) as client:
            actions = [seed_action(client, owner, loc, check_id=c) for c in ("SVC_003", "SVC_004", "SVC_001")]
            grant_plan(client, redis, owner)
            yield {"client": client, "owner": owner, "loc": loc, "actions": actions, "g": g, "redis": redis}
    finally:
        uninstall()
        _cleanup(loc)


def _service(session, generator=None):
    return GmbServicesFixService(p2_service=deps.get_fix_service(db=session), generator=generator)


def _propose(w, selection, *, action=0, generator=None, **kw):
    async def _impl():
        async with database.session_scope() as session:
            fix = await _service(session, generator).propose(user_id=w["owner"], action_id=uuid.UUID(w["actions"][action]),
                                                             selection=selection, **kw)
            return fix.id

    return run(w["client"], _impl)


def _error(w, selection, *, action=0, generator=None) -> AppException:
    with pytest.raises(AppException) as raised:
        _propose(w, selection, action=action, generator=generator)
    return raised.value


def _rows(w) -> list[GmbAuditFix]:
    async def _impl():
        async with database.session_scope() as session:
            return list(await session.scalars(select(GmbAuditFix).where(
                GmbAuditFix.gmb_location_id == uuid.UUID(w["loc"])).order_by(GmbAuditFix.created_at)))

    return run(w["client"], _impl)


def _ai_units(w) -> int:
    async def _impl():
        async with database.session_scope() as session:
            return await session.scalar(select(func.count()).select_from(GmbAuditFix).where(
                GmbAuditFix.gmb_location_id == uuid.UUID(w["loc"]), GmbAuditFix.proposal_source == "AI",
                GmbAuditFix.ai_requested_at.is_not(None)))

    return run(w["client"], _impl)


def _no_side_effects(w):
    assert w["g"].services_writes == [] and w["g"].writes() == []  # no services write, no description write


OWNER_ONLY = ServicesSelection(
    base_fingerprint=FINGERPRINT,
    catalogue=(CatalogueChoice(IMPLANTS, "Replaces missing teeth with dental implants."),),
    custom=(CustomChoice("Sports mouthguards", DENTIST, True, "Mouthguards fitted for contact sports."),),
    fills=(FillChoice(1, "Custom night guards that protect teeth during sleep."),),
)
WITH_AI = ServicesSelection(
    base_fingerprint=FINGERPRINT,
    catalogue=(CatalogueChoice(IMPLANTS, Describe.AI),),
    custom=(CustomChoice("Sports mouthguards", DENTIST, True, Describe.AI),),
    fills=(FillChoice(1, Describe.AI),),
)


# =========================================================================================== DB: proposals
def test_an_owner_written_proposal_is_stored_unapproved_and_takes_no_quota(w):
    fix_id = _propose(w, OWNER_ONLY)
    (row,) = _rows(w)
    assert row.id == fix_id and row.status == "PROPOSED" and row.fix_kind == FIX_KIND_SERVICE_ITEMS
    assert row.update_mask == "serviceItems" and row.proposal_source == "OWNER" and row.ai_requested_at is None
    assert row.before_hash == FINGERPRINT and json.loads(row.before_value) == EXISTING_ITEMS  # the list it's pinned to
    payload = json.loads(row.proposed_value)
    assert payload["base_fingerprint"] == FINGERPRINT
    assert payload_to_change(payload) == ServicesChange(
        additions=(NewCatalogueService(IMPLANTS, "Replaces missing teeth with dental implants."),
                   NewCustomService(DENTIST, "Sports mouthguards", "Mouthguards fitted for contact sports.", "en")),
        fills=(DescriptionFill(1, "Custom night guards that protect teeth during sleep."),))
    # Approval stays mandatory: nothing is approved, consented or scheduled.
    assert row.approved_at is None and row.approved_value is None and row.consent_text_version is None
    assert row.next_attempt_at is None and _ai_units(w) == 0
    _no_side_effects(w)


def test_an_ai_proposal_takes_exactly_one_unit_for_several_descriptions(w):
    _propose(w, WITH_AI)
    (row,) = _rows(w)
    assert row.status == "PROPOSED" and row.proposal_source == "AI" and row.prompt_version == "fix-services-1"
    assert _ai_units(w) == 1
    payload = json.loads(row.proposed_value)
    assert [a["description_source"] for a in payload["additions"]] == ["template", "template"]
    assert payload["fills"][0]["description_source"] == "template"
    assert payload["additions"][0]["description"] == "Dental implants from Skyra Dental in Badlapur."
    assert payload["additions"][1]["display_name"] == "Sports mouthguards"  # the owner's name, untouched
    assert row.approved_at is None
    _no_side_effects(w)


def test_remote_ai_descriptions_are_used_when_valid(w):
    router = _Router([{"descriptions": [
        {"key": "a0", "description": "Replaces missing teeth with dental implants."},
        {"key": "a1", "description": "Mouthguards fitted for contact sports."},
        {"key": "f0", "description": "Custom night guards that protect teeth during sleep."}]}])
    _propose(w, WITH_AI, generator=_remote(router))
    payload = json.loads(_rows(w)[0].proposed_value)
    assert [a["description_source"] for a in payload["additions"]] == ["ai", "ai"]
    assert payload["fills"][0]["description_source"] == "ai" and _ai_units(w) == 1


def test_an_ai_failure_still_counts_once_and_falls_back_safely(w):
    from sendlo_ai import AIErrorKind, ProviderError

    router = _Router([ProviderError(AIErrorKind.SERVER_ERROR, detail="down")])
    _propose(w, WITH_AI, generator=_remote(router))
    (row,) = _rows(w)
    assert row.status == "PROPOSED" and _ai_units(w) == 1  # the P2 policy: the provider was called, the unit is spent
    assert {a["description_source"] for a in json.loads(row.proposed_value)["additions"]} == {"template"}


def test_a_proposal_with_nothing_valid_left_fails_and_the_unit_stays_spent(w, monkeypatch):
    only_fill = ServicesSelection(base_fingerprint=FINGERPRINT, fills=(FillChoice(1, Describe.AI),))
    import app.services.fix.service_proposals as P

    monkeypatch.setattr(P, "template_service_description", lambda name, facts: "The best night guards!")
    _propose(w, only_fill)
    (row,) = _rows(w)
    assert row.status == "FAILED" and row.failure_code == "nothing_to_propose" and _ai_units(w) == 1
    assert row.proposed_value is None and "promotional_language" in row.validation_codes
    _no_side_effects(w)


def test_the_final_change_is_validated_whole_even_if_a_generator_misbehaves(w):
    """Defence in depth: a generator that hands back invalid text (bypassing its own checks) is still stopped by
    the validation of the complete change before anything is proposed."""
    from app.services.fix.service_proposals import DescriptionsOutcome

    class Rogue:
        async def generate(self, requests, facts):
            return DescriptionsOutcome(descriptions={r.key: "The best service! Call 98765 43210" for r in requests},
                                       sources={r.key: "ai" for r in requests}, provider="rogue")

    _propose(w, WITH_AI, generator=Rogue())
    (row,) = _rows(w)
    assert row.status == "FAILED" and row.failure_code == "validation_failed" and row.proposed_value is None
    assert {"promotional_language", "contains_phone"} <= set(row.validation_codes)
    _no_side_effects(w)


def test_an_unresolved_ai_fill_is_reported_not_silently_dropped(w, monkeypatch):
    import app.services.fix.service_proposals as P

    monkeypatch.setattr(P, "template_service_description",
                        lambda name, facts: None if name == "Night guards" else f"{name} from Skyra Dental in Badlapur.")
    _propose(w, WITH_AI)
    payload = json.loads(_rows(w)[0].proposed_value)
    assert payload["fills"] == [] and payload["unfilled"] == [{"index": 1, "reason": "description_unavailable"}]


# =========================================================================================== DB: refusals (no row, no unit)
def _refused(w, selection, code, *, action=0, generator=None):
    err = _error(w, selection, action=action, generator=generator)
    codes = [e.get("code") for e in (err.errors or [])] + [getattr(err, "error_code", None)]
    assert code in codes, (code, codes)
    assert _rows(w) == [] and _ai_units(w) == 0
    _no_side_effects(w)
    return err


@pytest.mark.parametrize("settings_update", [{"gmb_services_fix_enabled": False},
                                             {"gmb_services_fix_enabled": False, "gmb_fix_enabled": True}])
def test_the_services_flag_alone_gates_proposals(w, monkeypatch, settings_update):
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update=settings_update))
    _refused(w, WITH_AI, "SERVICES_FIX_DISABLED")
    assert w["g"].services_reads == 0  # refused before any Google call


def test_a_changed_google_list_is_never_silently_rebased(w):
    w["g"].service_items[0]["structuredServiceItem"]["description"] = "Edited on Google."
    _refused(w, WITH_AI, "SERVICES_CHANGED")


@pytest.mark.parametrize("metadata, code", [({"canModifyServiceList": False}, "SERVICES_NOT_EDITABLE"),
                                            ({}, "SERVICES_EDITABILITY_UNKNOWN")])
def test_no_proposal_when_services_are_not_editable(w, metadata, code):
    w["g"].services_metadata = metadata
    _refused(w, WITH_AI, code)


def test_catalogue_selection_must_be_eligible_for_the_locations_categories(w):
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT, catalogue=(CatalogueChoice(WHITENING, Describe.AI),)),
             "service_type_not_eligible")


def test_unknown_eligibility_rejects_catalogue_selection(w):
    w["g"].get_categories_should_raise = ExternalServiceException("catalogue down")
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT, catalogue=(CatalogueChoice(IMPLANTS),)),
             "category_eligibility_unknown")


def test_a_custom_category_must_be_confirmed_by_the_owner(w):
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT,
                                  custom=(CustomChoice("Sports mouthguards", DENTIST, False, Describe.AI),)),
             "category_not_confirmed")


def test_a_custom_category_must_be_one_of_the_locations(w):
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT,
                                  custom=(CustomChoice("Sports mouthguards", "categories/gcid:bakery", True),)),
             "category_not_on_location")


def test_more_than_ten_additions_are_refused_before_anything_else(w):
    eleven = tuple(CatalogueChoice(IMPLANTS) for _ in range(11))
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT, catalogue=eleven), "too_many_additions")
    assert w["g"].services_reads == 0


def test_invalid_owner_text_is_refused_without_taking_a_unit(w):
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT,
                                  catalogue=(CatalogueChoice(IMPLANTS, "The best implants in town!"),),
                                  custom=(CustomChoice("Sports mouthguards", DENTIST, True, Describe.AI),)),
             "promotional_language")


def test_an_owner_name_breaking_the_rules_is_refused(w):
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT,
                                  custom=(CustomChoice("Implants Badlapur", DENTIST, True),)), "contains_place")


def test_a_fill_on_an_already_described_service_is_refused(w):
    _refused(w, ServicesSelection(base_fingerprint=FINGERPRINT, fills=(FillChoice(0, Describe.AI),)),
             "fill_target_already_described")


def test_ai_needs_a_paid_plan_but_owner_text_does_not(w):
    drop_plan(w["client"], w["redis"], w["owner"])
    _refused(w, WITH_AI, "PLAN_REQUIRED")
    _propose(w, OWNER_ONLY)
    assert _rows(w)[0].status == "PROPOSED" and _ai_units(w) == 0


def test_ai_unavailable_is_refused_without_a_unit(w, monkeypatch):
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update={"gmb_fix_ai_provider": "none"}))
    _refused(w, WITH_AI, "AI_UNAVAILABLE")


def test_only_services_checks_can_get_a_services_proposal(w):
    other = seed_action(w["client"], w["owner"], w["loc"], check_id="PRF_002")
    w["actions"].append(other)
    _refused(w, WITH_AI, "FIX_NOT_AVAILABLE", action=len(w["actions"]) - 1)


# =========================================================================================== DB: quota
def test_a_full_quota_refuses_ai_and_takes_nothing(w, monkeypatch):
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update={"gmb_fix_proposals_per_location_per_month": 0}))
    with pytest.raises(ProposalLimitReachedException):
        _propose(w, WITH_AI)
    assert _rows(w) == [] and _ai_units(w) == 0
    _propose(w, OWNER_ONLY)  # owner-written proposals never need a unit
    assert _rows(w)[0].proposal_source == "OWNER"


def test_concurrent_requests_cannot_both_take_the_last_unit(w, monkeypatch):
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update={"gmb_fix_proposals_per_location_per_month": 1}))

    async def one(action_index):
        try:
            async with database.session_scope() as session:
                await _service(session).propose(user_id=w["owner"], action_id=uuid.UUID(w["actions"][action_index]),
                                                selection=WITH_AI)
            return "created"
        except ProposalLimitReachedException:
            return "limit"

    async def both():
        return await asyncio.gather(one(0), one(1), one(2))

    outcomes = run(w["client"], both)
    assert sorted(outcomes) == ["created", "limit", "limit"]
    assert _ai_units(w) == 1 and len(_rows(w)) == 1


def test_one_quota_is_shared_with_description_fixes(w, monkeypatch):
    """No separate P3 quota: services proposals count in the same per-location monthly total as P2."""
    monkeypatch.setattr(deps, "settings", SERVICES_ON.model_copy(update={"gmb_fix_proposals_per_location_per_month": 2}))
    _propose(w, WITH_AI, action=0)

    async def quota():
        async with database.session_scope() as session:
            return (await deps.get_fix_service(db=session).quota(uuid.UUID(w["loc"]))).used

    assert run(w["client"], quota) == 1  # P2's own quota view counts the services proposal


# =========================================================================================== DB: no write, no execution
def test_a_proposal_is_never_executed_by_the_worker(w):
    _propose(w, OWNER_ONLY)
    worker_pass(w["client"], w["g"])  # P2 worker with GMB_FIX_ENABLED on: it claims only APPROVED fixes
    (row,) = _rows(w)
    assert row.status == "PROPOSED" and row.attempt_count == 0 and row.claimed_at is None
    _no_side_effects(w)


def test_an_idempotent_replay_returns_the_same_proposal(w):
    first = _propose(w, WITH_AI, idempotency_key="k-1")
    second = _propose(w, WITH_AI, idempotency_key="k-1")
    assert first == second and len(_rows(w)) == 1 and _ai_units(w) == 1


def test_a_second_proposal_for_the_same_item_is_refused_while_one_is_active(w):
    _propose(w, OWNER_ONLY)
    err = _error(w, OWNER_ONLY)
    assert "FIX_ALREADY_ACTIVE" in [e.get("code") for e in err.errors]
    assert len(_rows(w)) == 1
