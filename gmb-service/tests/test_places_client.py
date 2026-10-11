"""GMB-AUDIT-6.1: Google Places API (New) client — mocked HTTP only (httpx.MockTransport); zero live Google calls.

Covers: flag off / key missing refuse before any network call; fixed field masks + header-only auth; request
shapes; parsing (missing optional fields stay None, never invented); input validation (no network, no budget);
error mapping (invalid key, API disabled, billing, key restrictions, quota vs rate limit, 404, 400, 5xx, 3xx,
timeout, network, malformed / empty / oversized bodies) with no retries; the daily budget (sequential,
concurrent, zero, Redis down -> fail closed, per-day keys); privacy (no key / query / coordinates / ids / names /
addresses in logs, exceptions or reprs); config defaults + SecretStr + base-URL validation; `.env.example`.
Uses the real test Redis (REDIS_URL) for budget accounting, each test under its own key prefix."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr, ValidationError
from redis.asyncio import Redis

from app.core.config import Settings, get_settings
from app.core.log_privacy import redact_google
from app.services.places_budget import PlacesRequestBudget
from app.services.places_client import (
    DETAILS_FIELD_MASK,
    MAX_RESPONSE_BYTES,
    SEARCH_FIELD_MASK,
    LatLng,
    PlaceSummary,
    PlacesClient,
    PlacesError,
    PlacesErrorCode as C,
)

pytestmark = pytest.mark.asyncio

KEY = "AIza" + "SyNTHETICkeySYNTHETICkey0123456789A"  # realistic shape: AIza + 35 chars
PLACE_ID = "ChIJSYNTHETICplace000001"
NAME, ADDRESS, QUERY = "Rival Salon Synthetic", "42 Synthetic Lane, Testville", "bridal makeup synthetic"
CENTER = LatLng(18.5204, 73.8567)
SECRETS = (KEY, PLACE_ID, NAME, ADDRESS, QUERY, "18.5204", "73.8567")


def _settings(**over) -> Settings:
    values = {"gmb_places_enabled": True, "google_places_api_key": KEY, "gmb_places_daily_request_budget": 100,
              "gmb_places_timeout_seconds": 5.0, **over}
    values["google_places_api_key"] = SecretStr(values["google_places_api_key"])
    return get_settings().model_copy(update=values)


class Recorder:
    """A MockTransport handler that records every request and replays a scripted response."""

    def __init__(self, respond):
        self.calls: list[httpx.Request] = []
        self._respond = respond

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return self._respond(request)


def _ok(body) -> callable:
    return lambda _r: httpx.Response(200, json=body)


async def _client(respond, *, redis: Redis, budget: int = 100, **over) -> tuple[PlacesClient, Recorder]:
    rec = Recorder(respond)
    settings = _settings(gmb_places_daily_request_budget=budget, **over)
    b = PlacesRequestBudget(redis, daily_budget=settings.gmb_places_daily_request_budget,
                            key_prefix=f"test:places:{uuid.uuid4().hex}:")
    return PlacesClient(settings, budget=b, transport=httpx.MockTransport(rec)), rec


@pytest_asyncio.fixture
async def redis():
    client = Redis.from_url(get_settings().redis_url, decode_responses=True)
    yield client
    await client.aclose()


def _place(**over) -> dict:
    p = {"id": PLACE_ID, "displayName": {"text": NAME, "languageCode": "en"}, "formattedAddress": ADDRESS,
         "location": {"latitude": 18.52, "longitude": 73.85}, "primaryType": "beauty_salon",
         "types": ["beauty_salon", "point_of_interest"], "businessStatus": "OPERATIONAL"}
    p.update(over)
    return p


def _google_error(status: int, reason: str | None = None, metadata: dict | None = None, message: str = "") -> callable:
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason, "domain": "googleapis.com",
                "metadata": metadata or {}}] if reason else []
    body = {"error": {"code": status, "message": message or f"echo {KEY} {NAME}", "status": "X", "details": details}}
    return lambda _r: httpx.Response(status, json=body)


# ================================================================ refusal before any network call
async def test_flag_off_refuses_before_network_even_with_a_key(redis):
    client, rec = await _client(_ok({}), redis=redis, gmb_places_enabled=False)
    for call in (lambda: client.search_text(QUERY, center=CENTER, radius_m=1000),
                 lambda: client.search_nearby(center=CENTER, radius_m=1000),
                 lambda: client.get_place(PLACE_ID)):
        with pytest.raises(PlacesError) as e:
            await call()
        assert e.value.code is C.DISABLED and not e.value.retryable
    assert rec.calls == []
    await client.close()


@pytest.mark.parametrize("key", ["", "   "])
async def test_missing_key_fails_safely(redis, key):
    client, rec = await _client(_ok({}), redis=redis, google_places_api_key=key)
    with pytest.raises(PlacesError) as e:
        await client.search_text(QUERY, center=CENTER, radius_m=1000)
    assert e.value.code is C.NOT_CONFIGURED and rec.calls == []
    await client.close()


def test_defaults_are_off_secret_and_https_only():
    s = Settings()
    assert s.gmb_places_enabled is False and s.gmb_places_daily_request_budget == 100
    assert s.gmb_places_base_url == "https://places.googleapis.com/v1" and s.gmb_places_timeout_seconds == 10.0
    with_key = Settings(GOOGLE_PLACES_API_KEY=KEY)
    assert with_key.gmb_places_enabled is False  # a key alone enables nothing
    assert KEY not in repr(with_key) and KEY not in str(with_key.model_dump())
    for bad in ("http://places.googleapis.com/v1", "https://places.googleapis.com/v1?key=x", "https://u:p@h/v1", "ftp://x"):
        with pytest.raises(ValidationError):
            Settings(GMB_PLACES_BASE_URL=bad)


def test_env_example_ships_blank_key_and_disabled():
    lines = (Path(__file__).resolve().parents[1] / ".env.example").read_text().splitlines()
    assert "GOOGLE_PLACES_API_KEY=" in lines and "GMB_PLACES_ENABLED=false" in lines
    assert not any(line.startswith("NEXT_PUBLIC_") and "PLACES" in line for line in lines)


# ======================================================================= requests + parsing
async def test_search_text_request_shape_fixed_mask_header_auth_and_parsing(redis):
    client, rec = await _client(_ok({"places": [_place(), {"id": "ChIJSYNTHETICplace000002"}]}), redis=redis)
    out = await client.search_text(f"  {QUERY}  ", center=CENTER, radius_m=2500, max_results=10, language_code="en",
                                   region_code="in")
    req = rec.calls[0]
    assert req.method == "POST" and req.url.path == "/v1/places:searchText" and req.url.scheme == "https"
    assert req.headers["X-Goog-Api-Key"] == KEY and req.headers["X-Goog-FieldMask"] == SEARCH_FIELD_MASK
    assert "key" not in req.url.params and KEY not in str(req.url)
    body = json.loads(req.content)
    assert body == {"textQuery": QUERY, "pageSize": 10, "languageCode": "en", "regionCode": "IN",
                    "locationBias": {"circle": {"center": {"latitude": 18.5204, "longitude": 73.8567}, "radius": 2500.0}}}
    assert out[0].display_name == NAME and out[0].formatted_address == ADDRESS and out[0].primary_type == "beauty_salon"
    assert out[0].location == LatLng(18.52, 73.85) and out[0].business_status == "OPERATIONAL"
    sparse = out[1]  # only an id: everything else is unavailable, never invented
    assert (sparse.display_name, sparse.formatted_address, sparse.location, sparse.primary_type, sparse.types,
            sparse.business_status) == (None, None, None, None, (), None)
    await client.close()


async def test_no_results_is_an_empty_list(redis):
    client, _ = await _client(_ok({}), redis=redis)
    assert await client.search_text(QUERY, center=CENTER, radius_m=500) == []
    await client.close()


async def test_search_nearby_request_shape(redis):
    client, rec = await _client(_ok({"places": [_place()]}), redis=redis)
    await client.search_nearby(center=CENTER, radius_m=1500, included_types=("beauty_salon", "hair_salon"),
                               max_results=20, rank_by_distance=True)
    req = rec.calls[0]
    assert req.url.path == "/v1/places:searchNearby" and req.headers["X-Goog-FieldMask"] == SEARCH_FIELD_MASK
    body = json.loads(req.content)
    assert body["locationRestriction"]["circle"]["radius"] == 1500.0 and body["maxResultCount"] == 20
    assert body["includedTypes"] == ["beauty_salon", "hair_salon"] and body["rankPreference"] == "DISTANCE"
    await client.close()


async def test_get_place_details_mask_and_defensive_parsing(redis):
    raw = _place(rating=4.6, userRatingCount=128, websiteUri="https://example.test/",
                 regularOpeningHours={"weekdayDescriptions": ["Monday: 9:00 AM – 7:00 PM"]},
                 googleMapsUri="https://maps.google.com/?cid=1")
    client, rec = await _client(_ok(raw), redis=redis)
    d = await client.get_place(PLACE_ID, language_code="en")
    req = rec.calls[0]
    assert req.method == "GET" and req.url.path == f"/v1/places/{PLACE_ID}" and req.url.params["languageCode"] == "en"
    assert req.headers["X-Goog-FieldMask"] == DETAILS_FIELD_MASK and "key" not in req.url.params
    assert (d.rating, d.user_rating_count, d.website_uri, d.opening_hours) == (4.6, 128, "https://example.test/",
                                                                              ("Monday: 9:00 AM – 7:00 PM",))
    await client.close()
    bad = _place(rating=7, userRatingCount=-3, websiteUri="javascript:alert(1)", googleMapsUri="http://x", types="x")
    client, _ = await _client(_ok(bad), redis=redis)
    d = await client.get_place(PLACE_ID)
    assert (d.rating, d.user_rating_count, d.website_uri, d.maps_uri, d.types, d.opening_hours) == (None, None, None, None, (), None)
    await client.close()


@pytest.mark.parametrize("call", [
    lambda c: c.search_text("", center=CENTER, radius_m=100),
    lambda c: c.search_text("x" * 201, center=CENTER, radius_m=100),
    lambda c: c.search_text("bad\x00query", center=CENTER, radius_m=100),
    lambda c: c.search_text(QUERY, center=LatLng(91, 0), radius_m=100),
    lambda c: c.search_text(QUERY, center=LatLng(0, float("nan")), radius_m=100),
    lambda c: c.search_text(QUERY, center=CENTER, radius_m=0),
    lambda c: c.search_text(QUERY, center=CENTER, radius_m=50_001),
    lambda c: c.search_text(QUERY, center=CENTER, radius_m=100, max_results=21),
    lambda c: c.search_text(QUERY, center=CENTER, radius_m=100, language_code="english"),
    lambda c: c.search_nearby(center=CENTER, radius_m=100, included_types=("Beauty Salon",)),
    lambda c: c.search_nearby(center=CENTER, radius_m=100, included_types=tuple(f"t{i}" for i in range(6))),
    lambda c: c.get_place("../../admin"),
    lambda c: c.get_place("places/ChIJabc1234567"),
    lambda c: c.get_place("short"),
])
async def test_invalid_input_is_refused_without_network_or_budget(redis, call):
    client, rec = await _client(_ok({}), redis=redis, budget=1)
    with pytest.raises(PlacesError) as e:
        await call(client)
    assert e.value.code is C.INVALID_INPUT and rec.calls == []
    assert await client.search_text(QUERY, center=CENTER, radius_m=100) == []  # the one budget unit is still there
    await client.close()


# ===================================================================================== errors
@pytest.mark.parametrize("respond, code, retryable", [
    (_google_error(400, "API_KEY_INVALID"), C.INVALID_CREDENTIALS, False),
    (_google_error(401), C.INVALID_CREDENTIALS, False),
    (_google_error(403, "SERVICE_DISABLED"), C.API_NOT_ENABLED, False),
    (_google_error(403, "BILLING_DISABLED"), C.BILLING_DISABLED, False),
    (_google_error(403, "API_KEY_SERVICE_BLOCKED"), C.PERMISSION_DENIED, False),
    (_google_error(403), C.PERMISSION_DENIED, False),
    (_google_error(429, "RATE_LIMIT_EXCEEDED", {"quota_limit": "SearchTextRequestsPerDayPerProject"}), C.QUOTA_EXHAUSTED, False),
    (_google_error(429, "RATE_LIMIT_EXCEEDED", {"quota_limit": "SearchTextRequestsPerMinutePerProject"}), C.RATE_LIMITED, True),
    (_google_error(429), C.RATE_LIMITED, True),
    (_google_error(404), C.NOT_FOUND, False),
    (_google_error(400, "INVALID_ARGUMENT"), C.BAD_REQUEST, False),
    (_google_error(500), C.UNAVAILABLE, True),
    (_google_error(503), C.UNAVAILABLE, True),
    (lambda _r: httpx.Response(302, headers={"location": "https://evil.test/"}), C.UNEXPECTED_RESPONSE, False),
    (lambda _r: httpx.Response(418, text="teapot"), C.UNEXPECTED_RESPONSE, False),
    (lambda _r: httpx.Response(200, text="<html>not json"), C.MALFORMED_RESPONSE, False),
    (lambda _r: httpx.Response(200, json=[1, 2]), C.MALFORMED_RESPONSE, False),
    (lambda _r: httpx.Response(200, json={"places": {"id": "x"}}), C.MALFORMED_RESPONSE, False),
    (lambda _r: httpx.Response(200, json={"places": [{"displayName": {"text": NAME}}]}), C.MALFORMED_RESPONSE, False),
    (lambda _r: httpx.Response(200, content=b""), C.UNEXPECTED_RESPONSE, False),
    (lambda _r: httpx.Response(200, content=b"{" + b" " * (MAX_RESPONSE_BYTES + 10) + b"}"), C.RESPONSE_TOO_LARGE, False),
    (lambda _r: httpx.Response(200, headers={"content-length": str(MAX_RESPONSE_BYTES + 1)}, content=b"{}"), C.RESPONSE_TOO_LARGE, False),
])
async def test_errors_are_typed_single_attempt_and_leak_nothing(redis, respond, code, retryable, caplog):
    client, rec = await _client(respond, redis=redis)
    with caplog.at_level(logging.INFO), pytest.raises(PlacesError) as e:
        await client.search_text(QUERY, center=CENTER, radius_m=1000)
    assert e.value.code is code and e.value.retryable is retryable
    assert len(rec.calls) == 1  # never retried automatically
    assert str(e.value) == code.value and e.value.__cause__ is None
    assert e.value.__context__ is None or e.value.__suppress_context__  # no chained httpx/JSON error with details
    text = str(e.value) + repr(e.value) + " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert not any(s in text for s in SECRETS)
    await client.close()


@pytest.mark.parametrize("exc, code", [(httpx.ReadTimeout("t"), C.TIMEOUT), (httpx.ConnectTimeout("t"), C.TIMEOUT),
                                       (httpx.ConnectError(f"dns fail {KEY}"), C.NETWORK_ERROR)])
async def test_timeouts_and_network_errors(redis, exc, code):
    def boom(_r):
        raise exc

    client, rec = await _client(boom, redis=redis)
    with pytest.raises(PlacesError) as e:
        await client.get_place(PLACE_ID)
    assert e.value.code is code and e.value.retryable and len(rec.calls) == 1
    assert e.value.__cause__ is None and KEY not in str(e.value)
    await client.close()


# ===================================================================================== budget
async def test_budget_refuses_when_exhausted_without_network(redis):
    client, rec = await _client(_ok({}), redis=redis, budget=3)
    for _ in range(3):
        await client.search_text(QUERY, center=CENTER, radius_m=100)
    with pytest.raises(PlacesError) as e:
        await client.search_text(QUERY, center=CENTER, radius_m=100)
    assert e.value.code is C.BUDGET_EXHAUSTED and not e.value.retryable and len(rec.calls) == 3
    await client.close()


async def test_concurrent_requests_never_exceed_the_budget(redis):
    client, rec = await _client(lambda r: httpx.Response(200, json={}), redis=redis, budget=5)
    results = await asyncio.gather(*(client.search_text(QUERY, center=CENTER, radius_m=100) for _ in range(25)),
                                   return_exceptions=True)
    refused = [r for r in results if isinstance(r, PlacesError)]
    assert len(rec.calls) == 5 and len(refused) == 20 and all(r.code is C.BUDGET_EXHAUSTED for r in refused)
    await client.close()


async def test_zero_budget_and_budget_counts_failed_attempts(redis):
    client, rec = await _client(_ok({}), redis=redis, budget=0)
    with pytest.raises(PlacesError) as e:
        await client.search_text(QUERY, center=CENTER, radius_m=100)
    assert e.value.code is C.BUDGET_EXHAUSTED and rec.calls == []
    await client.close()
    client, rec = await _client(_google_error(503), redis=redis, budget=2)
    for _ in range(2):
        with pytest.raises(PlacesError):
            await client.search_text(QUERY, center=CENTER, radius_m=100)
    with pytest.raises(PlacesError) as e:
        await client.search_text(QUERY, center=CENTER, radius_m=100)
    assert e.value.code is C.BUDGET_EXHAUSTED and len(rec.calls) == 2  # a billed-maybe attempt is never refunded
    await client.close()


async def test_redis_unavailable_fails_closed():
    dead = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True, socket_connect_timeout=0.2)
    client, rec = await _client(_ok({}), redis=dead)
    with pytest.raises(PlacesError) as e:
        await client.search_text(QUERY, center=CENTER, radius_m=100)
    assert e.value.code is C.BUDGET_UNAVAILABLE and rec.calls == []
    await client.close()
    await dead.aclose()


async def test_budget_is_per_utc_day(redis):
    b = PlacesRequestBudget(redis, daily_budget=1, key_prefix=f"test:places:{uuid.uuid4().hex}:")
    d1, d2 = datetime(2026, 10, 11, 23, 59, tzinfo=timezone.utc), datetime(2026, 10, 12, 0, 1, tzinfo=timezone.utc)
    assert await b.reserve(now=d1) == 1 and await b.reserve(now=d2) == 1
    assert b.key_for(d1).endswith("2026-10-11") and await redis.ttl(b.key_for(d1)) > 0


# ==================================================================================== privacy
async def test_success_logs_and_reprs_carry_no_query_ids_names_addresses_or_key(redis, caplog):
    client, _ = await _client(_ok({"places": [_place()]}), redis=redis)
    with caplog.at_level(logging.DEBUG):
        out = await client.search_text(QUERY, center=CENTER, radius_m=1000)
    records = [r for r in caplog.records if r.name.startswith("gmb-service")]
    assert records and records[-1].getMessage() == "gmb_places.request" and records[-1].outcome == "ok"
    text = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records) + repr(out) + repr(client)
    assert not any(s in text for s in SECRETS)
    assert isinstance(out[0], PlaceSummary) and NAME not in repr(out[0]) and PLACE_ID not in repr(out[0])
    await client.close()


def test_log_redaction_covers_places_ids_and_api_keys():
    lines = [
        f"GET https://places.googleapis.com/v1/places/{PLACE_ID}?languageCode=en",
        f"{{'X-Goog-Api-Key': '{KEY}', 'X-Goog-FieldMask': 'id'}}",
        f"x-goog-api-key: {KEY}",
        f"https://maps.googleapis.com/maps/api/place/details/json?key={KEY}",
        f"raw {KEY} in text",
    ]
    for line in lines:
        out = redact_google(line)
        assert KEY not in out and PLACE_ID not in out, out
    assert redact_google("POST https://places.googleapis.com/v1/places:searchText") .endswith("places:searchText")
