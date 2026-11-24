"""GMB-AUTOFIX-P2 unit tests (no DB, no network): the description validator and hashing, grounded generation,
the paid-plan gate, quota month maths, configuration defaults, and the Google client's description PATCH/read
against a mocked HTTP transport (`respx`) — never real Google."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import respx

from app.core.config import Settings, get_settings
from app.services.fix import description as D
from app.services.fix.entitlement import (
    EntitlementUnavailableException,
    PlanRequiredException,
    require_paid_plan,
)
from app.services.fix.service import month_start, next_month_start
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitedError,
    GoogleResourceNotFoundError,
)
from sendlo_shared.cache import entitlement_cache_key
from sendlo_shared.exceptions import ExternalServiceException

FACTS = D.DescriptionFacts(business_name="Skyra Dental", categories=("Dentist",), locality="Badlapur",
                           current_description="Skyra Dental is a dentist in Badlapur.", language="en",
                           owner_services=("Root canal treatment", "Teeth cleaning"),
                           context_description="Family dental clinic since 2009.", forbidden_topics=("cosmetic surgery",))
GOOD = ("Skyra Dental is a family dental clinic in Badlapur. We offer root canal treatment and teeth cleaning "
        "for patients of all ages, and have cared for local families since 2009.")


# ------------------------------------------------------------------------------------------- config
def test_defaults_keep_the_feature_off_and_match_the_owner_decisions():
    s = Settings()
    assert s.gmb_fix_enabled is False
    assert s.gmb_fix_proposals_per_location_per_month == 20
    assert s.gmb_fix_content_retention_days == 30 and s.gmb_fix_proposal_max_age_days == 7
    assert s.gmb_fix_max_attempts == 3 and s.gmb_fix_ai_provider == "template"
    assert s.gmb_fix_edits_per_minute_per_location <= 6
    assert get_settings().gmb_fix_enabled is False  # the test environment too


@pytest.mark.parametrize("field,value", [
    ("GMB_FIX_CONTENT_RETENTION_DAYS", 31), ("GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH", -1),
    ("GMB_FIX_EDITS_PER_MINUTE_PER_LOCATION", 7), ("GMB_FIX_AI_PROVIDER", "openai"), ("GMB_FIX_MAX_ATTEMPTS", 0),
])
def test_unsafe_configuration_is_refused(field, value):
    with pytest.raises(ValueError):
        Settings(**{field: value})


def test_quota_zero_is_allowed():
    assert Settings(GMB_FIX_PROPOSALS_PER_LOCATION_PER_MONTH=0).gmb_fix_proposals_per_location_per_month == 0


# ------------------------------------------------------------------------------------------- validator
def test_a_grounded_description_passes():
    assert D.validate_description(GOOD, FACTS).ok


@pytest.mark.parametrize("text,code", [
    ("", "empty"),
    ("x" * 751, "too_long"),
    ("Visit https://skyra.example for details.", "contains_url"),
    ("See skyradental.com today.", "contains_url"),
    ("Mail hello@skyra.example to book.", "contains_email"),
    ("Call +91 98765 43210 to book.", "contains_phone"),
    ("We are a <b>dentist</b> in Badlapur.", "contains_html"),
    ("The best dentist in Badlapur.", "promotional_language"),
    ("Big sale on teeth cleaning this month.", "promotional_language"),
    ("We rank first on Google for dentists.", "ranking_claim"),
    ("A top-rated, award-winning dental clinic.", "unsupported_claim"),
    ("All customers love our dental care.", "unsupported_claim"),
    ("SKYRA DENTAL IS A DENTIST IN BADLAPUR.", "excessive_capitals"),
    ("Skyra Dental has served Badlapur for 25 years.", "unsupported_number"),
    ("Dentist Badlapur, dentist Badlapur, best dentist Badlapur, Badlapur dentist.", "keyword_stuffing"),
    ("Skyra Dental offers root canal treatment. Skyra Dental offers root canal treatment again.", "keyword_stuffing"),
    ("स्काईरा डेंटल बदलापुर में एक दंत चिकित्सालय है।", "language_mismatch"),
    ("Skyra Dental also offers cosmetic surgery in Badlapur.", "forbidden_topic"),
])
def test_each_rule_is_reported_with_a_structured_error(text, code):
    result = D.validate_description(text, FACTS)
    assert code in result.codes
    err = next(e for e in result.errors() if e["code"] == code)
    assert err["field"] == "description" and err["message"]


def test_the_validator_never_rewrites_text():
    bad = "Call +91 98765 43210 for the best care."
    D.validate_description(bad, FACTS)
    assert bad == "Call +91 98765 43210 for the best care."


def test_numbers_must_come_from_trusted_facts():
    assert D.validate_description("Family dental clinic since 2009 in Badlapur.", FACTS).ok
    assert "unsupported_number" in D.validate_description("Since 1999 in Badlapur.", FACTS).codes


def test_normalisation_and_hash_ignore_only_whitespace_form():
    assert D.content_hash("  A line \r\nnext  ") == D.content_hash("A line\nnext")
    assert D.content_hash("A") != D.content_hash("B")
    assert len(D.content_hash(None)) == 64 and D.content_hash(None) == D.content_hash("")


# ------------------------------------------------------------------------------------------- facts + generation
def test_facts_come_only_from_google_and_owner_data():
    google = {"title": "Skyra Dental", "languageCode": "en",
              "categories": {"primaryCategory": {"displayName": "Dentist"},
                             "additionalCategories": [{"displayName": "Dental clinic"}]},
              "storefrontAddress": {"locality": "Badlapur"},
              "serviceArea": {"places": {"placeInfos": [{"placeName": "Ambernath"}]}},
              "profile": {"description": "Old."}}

    class Ctx:
        language, category, description, brand_tone = "en", "Dental", "Family clinic", "Warm"
        brand_instructions, preferred_phrases, forbidden_topics = None, ["gentle care"], ["whitening"]

    class Svc:
        def __init__(self, name):
            self.name = name

    f = D.facts_from(google, context=Ctx(), owner_services=[Svc("Root canal")])
    assert f.categories == ("Dentist", "Dental clinic") and f.locality == "Badlapur" and f.service_area == ("Ambernath",)
    assert f.current_description == "Old." and f.owner_services == ("Root canal",) and f.forbidden_topics == ("whitening",)
    system, user = D.build_messages(f)
    payload = json.loads(user)
    assert "review" not in user.lower()  # customer review text is never an input
    assert payload["locality"] == "Badlapur" and "Never invent" in system


def test_the_template_draft_is_grounded_and_valid():
    text = D.template_description(FACTS)
    assert "Skyra Dental" in text and "badlapur" in text.lower()
    assert D.validate_description(text, FACTS).ok


class _Res:
    def __init__(self, parsed, finish="stop"):
        self.parsed, self.finish_reason, self.model = parsed, finish, "m-1"
        self.prompt_tokens, self.completion_tokens = 120, 40


class _RR:
    def __init__(self, res):
        self.result, self.provider, self.model = res, "OPENAI", "m-1"


class _Router:
    def __init__(self, outputs):
        self.outputs, self.calls = list(outputs), 0

    async def run(self, *, system, user, max_output_tokens, json_schema, validate, log_context):
        from sendlo_ai import AIErrorKind, AIOutputRejected, ProviderError

        for out in self.outputs:
            self.calls += 1
            res = _Res(out)
            try:
                validate(res)
            except AIOutputRejected:
                continue
            return _RR(res)
        raise ProviderError(AIErrorKind.MALFORMED_OUTPUT if hasattr(AIErrorKind, "MALFORMED_OUTPUT")
                            else AIErrorKind.SERVER_ERROR, detail="all rejected")


def _remote(router):
    s = get_settings().model_copy(update={"gmb_fix_ai_provider": "remote"})

    async def factory():
        return router

    return D.DescriptionGenerator(settings=s, router_factory=factory)


@pytest.mark.asyncio
async def test_remote_generation_returns_validated_text_and_tokens():
    out = await _remote(_Router([{"description": GOOD}])).generate(FACTS)
    assert out.ok and out.text == D.normalize(GOOD) and out.provider == "OPENAI"
    assert out.prompt_tokens == 120 and out.completion_tokens == 40


@pytest.mark.asyncio
async def test_invalid_ai_output_is_discarded_never_shown():
    router = _Router([{"description": "The best dentist! Call +91 98765 43210"}, {"description": "Visit skyra.com"}])
    out = await _remote(router).generate(FACTS)
    assert not out.ok and out.text is None and out.failure_code == "validation_failed"
    assert "contains_url" in out.validation_codes and router.calls == 2


@pytest.mark.asyncio
async def test_provider_configuration_failure_is_a_failed_proposal():
    s = get_settings().model_copy(update={"gmb_fix_ai_provider": "remote"})

    async def broken():
        raise RuntimeError("no config")

    out = await D.DescriptionGenerator(settings=s, router_factory=broken).generate(FACTS)
    assert not out.ok and out.failure_code == "provider_config_unavailable"


@pytest.mark.asyncio
async def test_template_and_none_modes():
    t = await D.DescriptionGenerator(settings=get_settings()).generate(FACTS)
    assert t.ok and t.provider == "template"
    n = await D.DescriptionGenerator(settings=get_settings().model_copy(update={"gmb_fix_ai_provider": "none"})).generate(FACTS)
    assert not n.ok and n.failure_code == "ai_disabled"


# ------------------------------------------------------------------------------------------- entitlement
class _Redis:
    def __init__(self, value=None, *, raw=None, error=None):
        self.value, self.raw, self.error = value, raw, error

    async def get_json(self, key):
        if self.error:
            raise self.error
        if self.raw is not None:
            return json.loads(self.raw)
        return self.value


_USER = uuid.uuid4()
_ENTRY = {"subscription_active": True, "plan_id": "p", "limits": {}, "features": {}, "period_start": None,
          "period_end": None}


@pytest.mark.asyncio
async def test_active_entitlement_including_trial_is_allowed():
    await require_paid_plan(_Redis(_ENTRY), _USER)  # TRIAL is published as subscription_active=true


@pytest.mark.parametrize("redis", [_Redis(None), _Redis({**_ENTRY, "subscription_active": False})])
@pytest.mark.asyncio
async def test_missing_or_inactive_entitlement_is_plan_required(redis):
    with pytest.raises(PlanRequiredException) as exc:
        await require_paid_plan(redis, _USER)
    assert exc.value.status_code == 403 and exc.value.errors[0]["code"] == "PLAN_REQUIRED"


@pytest.mark.parametrize("redis", [
    _Redis(error=ConnectionError("down")),
    _Redis(raw="{not json"),
    _Redis({"plan_id": "p"}),  # missing subscription_active -> does not validate
    _Redis({**_ENTRY, "subscription_active": "maybe"}),
])
@pytest.mark.asyncio
async def test_unreadable_entitlement_fails_closed_with_503(redis):
    with pytest.raises(EntitlementUnavailableException) as exc:
        await require_paid_plan(redis, _USER)
    assert exc.value.status_code == 503 and exc.value.errors[0]["code"] == "ENTITLEMENT_UNAVAILABLE"


def test_the_gate_reads_the_shared_per_user_key_only():
    import inspect

    from app.services.fix import entitlement

    src = inspect.getsource(entitlement)
    assert "get_effective_limits(" not in src and "get_effective_features(" not in src
    assert entitlement_cache_key("u") == "entitlement:u"


# ------------------------------------------------------------------------------------------- quota maths
def test_utc_month_boundaries():
    assert month_start(datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc)) == datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert next_month_start(datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    # 00:30 on 1 December in India is still November in UTC.
    from zoneinfo import ZoneInfo
    ist = datetime(2026, 12, 1, 0, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    assert month_start(ist) == datetime(2026, 11, 1, tzinfo=timezone.utc)


# ------------------------------------------------------------------------------------------- Google client
_BASE = "https://mybusinessbusinessinformation.googleapis.com/v1"
_URL = f"{_BASE}/locations/67890"


def _client() -> GoogleBusinessProfileClient:
    return GoogleBusinessProfileClient(Settings(GMB_BUSINESS_INFORMATION_BASE_URL=_BASE))


@respx.mock
@pytest.mark.asyncio
async def test_patch_sends_only_the_description_mask_and_body():
    route = respx.patch(_URL).mock(return_value=httpx.Response(200, json={"profile": {"description": "New"}}))
    out = await _client().patch_location_description(access_token="tok", location_resource="locations/67890",
                                                     description="New", validate_only=False)
    req = route.calls.last.request
    assert req.url.params["updateMask"] == "profile.description" and "validateOnly" not in req.url.params
    assert json.loads(req.content) == {"profile": {"description": "New"}}
    assert req.headers["Authorization"] == "Bearer tok" and out["profile"]["description"] == "New"


@respx.mock
@pytest.mark.asyncio
async def test_validate_only_is_sent_as_a_query_flag():
    route = respx.patch(_URL).mock(return_value=httpx.Response(200, json={}))
    assert await _client().patch_location_description(access_token="t", location_resource="locations/67890",
                                                      description="New", validate_only=True) == {}
    assert route.calls.last.request.url.params["validateOnly"] == "true"


@pytest.mark.parametrize("resource", ["accounts/1/locations/2", "locations/", "locations/1/attributes", "", "locations/1?x=1"])
@pytest.mark.asyncio
async def test_only_a_bare_location_resource_is_accepted(resource):
    with pytest.raises(ValueError):
        await _client().patch_location_description(access_token="t", location_resource=resource, description="x",
                                                   validate_only=True)


def test_there_is_no_generic_field_patch():
    assert GoogleBusinessProfileClient.DESCRIPTION_UPDATE_MASK == "profile.description"
    import inspect
    sig = inspect.signature(GoogleBusinessProfileClient.patch_location_description)
    assert set(sig.parameters) == {"self", "access_token", "location_resource", "description", "validate_only"}


@respx.mock
@pytest.mark.parametrize("status,body,exc", [
    (400, {"error": {"status": "INVALID_ARGUMENT", "details": [{"fieldViolations": [{"field": "profile.description"}]}]}},
     GoogleInvalidRequestError),
    (401, {"error": {"status": "UNAUTHENTICATED"}}, GoogleAuthExpiredError),
    (403, {"error": {"status": "PERMISSION_DENIED"}}, GooglePermissionDeniedError),
    (404, {"error": {"status": "NOT_FOUND"}}, GoogleResourceNotFoundError),
    (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, GoogleRateLimitedError),
    (500, {"error": {"status": "INTERNAL"}}, ExternalServiceException),
    (503, {"error": {"status": "UNAVAILABLE"}}, ExternalServiceException),
])
@pytest.mark.asyncio
async def test_patch_errors_are_classified(status, body, exc):
    respx.patch(_URL).mock(return_value=httpx.Response(status, json=body, headers={"Retry-After": "30"}))
    with pytest.raises(exc) as raised:
        await _client().patch_location_description(access_token="t", location_resource="locations/67890",
                                                   description="x", validate_only=False)
    if exc is GoogleRateLimitedError:
        assert raised.value.retry_after_seconds == 30
    if exc is GoogleInvalidRequestError:
        assert raised.value.status_code == 400
    # A 5xx is a plain ExternalServiceException: the caller must treat it as AMBIGUOUS.
    if exc is ExternalServiceException:
        assert type(raised.value) is ExternalServiceException


@respx.mock
@pytest.mark.asyncio
async def test_timeout_is_a_plain_external_service_exception():
    respx.patch(_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ExternalServiceException) as raised:
        await _client().patch_location_description(access_token="t", location_resource="locations/67890",
                                                   description="x", validate_only=False)
    assert type(raised.value) is ExternalServiceException


@respx.mock
@pytest.mark.asyncio
async def test_profile_read_uses_the_fixed_read_mask():
    route = respx.get(_URL).mock(return_value=httpx.Response(200, json={"profile": {"description": "D"},
                                                                       "metadata": {"hasPendingEdits": True}}))
    out = await _client().get_location_profile(access_token="t", location_resource="locations/67890")
    mask = route.calls.last.request.url.params["readMask"]
    assert {"profile", "metadata", "title", "categories"} <= set(mask.split(","))
    assert out["metadata"]["hasPendingEdits"] is True


# ------------------------------------------------------------------------------------------- audit M3 / L2
def test_validation_facts_use_google_facts_and_the_recorded_before_value():
    google = {"name": "locations/1", "title": "Skyra Dental", "languageCode": "en",
              "categories": {"primaryCategory": {"displayName": "Dentist"}},
              "storefrontAddress": {"locality": "Badlapur"}, "profile": {"description": "Changed on Google"}}
    f = D.validation_facts(google, before_value="Recorded before-value")
    assert f.locality == "Badlapur" and f.categories == ("Dentist",) and f.language == "en"
    assert f.current_description == "Recorded before-value"
    assert google["profile"]["description"] == "Changed on Google"  # the input is not mutated


@pytest.mark.parametrize("raw", [None, {}, {"title": "no name"}, "not a dict"])
def test_validation_facts_refuse_a_missing_or_malformed_google_read(raw):
    with pytest.raises(D.FactsUnavailable):
        D.validation_facts(raw, before_value="x")


def test_without_googles_facts_locality_stuffing_and_language_would_slip_through():
    """Why approval must use the same facts as the worker: the old edit/approve facts (stored description only)
    let both rules pass; the shared facts catch them."""
    stuffed = "Skyra Dental is a dentist in Badlapur. Badlapur families trust our Badlapur clinic."
    full = D.validation_facts({"name": "locations/1", "languageCode": "en", "storefrontAddress": {"locality": "Badlapur"}},
                              before_value="")
    partial = D.facts_from({"profile": {"description": ""}})
    assert "keyword_stuffing" in D.validate_description(stuffed, full).codes
    assert "keyword_stuffing" not in D.validate_description(stuffed, partial).codes
    hindi = "\u0938\u094d\u0915\u093e\u0908\u0930\u093e \u0921\u0947\u0902\u091f\u0932 \u092c\u0926\u0932\u093e\u092a\u0941\u0930"
    assert "language_mismatch" in D.validate_description(hindi, full).codes
    assert "language_mismatch" not in D.validate_description(hindi, partial).codes


def test_retryable_failure_codes_are_consistent_between_worker_and_api():
    """Audit L2: every failure code the worker marks retryable is one the owner can retry, and an OAuth
    misconfiguration is a bounded automatic retry, never a failure code of its own."""
    import inspect
    import re

    from app.services.fix import executor
    from app.services.fix.service import RETRYABLE_FAILURES

    src = inspect.getsource(executor)
    marked = set(re.findall(r'failure_code, fix\.failure_retryable(?:, fix\.completed_at)? = "(\w+)", True', src))
    assert marked and marked <= RETRYABLE_FAILURES
    assert "retryable=True" not in src
    assert '_Fail("google_oauth_configuration"' not in src and '_Requeue("google_oauth_configuration"' in src
