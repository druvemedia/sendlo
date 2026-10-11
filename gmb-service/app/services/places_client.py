"""GMB-AUDIT-6.1: an isolated async client for Google Places API (New) — foundation only (no routes, no storage).

Separate from `GoogleBusinessProfileClient` on purpose: that client acts for a business owner with an OAuth
token; this one uses Sendlo's own server API key, billed to Sendlo's Cloud project, for PUBLIC place data.

Endpoints (Places API (New), `https://places.googleapis.com/v1`):
  * `POST /places:searchText`    — `search_text`
  * `POST /places:searchNearby`  — `search_nearby`
  * `GET  /places/{place_id}`     — `get_place`
Authentication is ONLY the `X-Goog-Api-Key` header (never a `key=` query parameter); every request carries a
FIXED `X-Goog-FieldMask` defined below (callers can never choose fields — the mask also fixes the billing tier).

Safety, in order, before any network call: feature flag (`GMB_PLACES_ENABLED`, default off) -> key configured
-> input validation -> one unit of the daily budget (`PlacesRequestBudget`). Then a single attempt with explicit
timeouts, no redirects and a response-size cap. There are NO automatic retries: errors are typed
(`PlacesError.code`) and flagged `retryable` only where a later retry could help (rate limit, 5xx, timeout,
network) — never for credentials, permissions, billing or quota.

Privacy: log lines carry the operation, outcome code, HTTP status, duration and result count only — never the
query, coordinates, place ids, names, addresses, headers, the key or a response body. Errors carry a code only
(Google's own error text is never kept) and are raised without exception chaining.
"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from enum import Enum

import httpx

from app.services.places_budget import BudgetExhausted, BudgetUnavailable, PlacesRequestBudget
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.places")

#: Fixed field masks. Changing one changes the billing tier — review cost before editing.
SEARCH_FIELD_MASK = ",".join(
    f"places.{f}" for f in ("id", "displayName", "formattedAddress", "location", "primaryType", "types", "businessStatus")
)
DETAILS_FIELD_MASK = ",".join((
    "id", "displayName", "formattedAddress", "location", "primaryType", "types", "businessStatus",
    "rating", "userRatingCount", "websiteUri", "regularOpeningHours", "googleMapsUri",
))

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_QUERY_LENGTH = 200
MAX_RADIUS_METERS = 50_000.0  # Places API (New) circle radius limit
MAX_RESULTS = 20
MAX_INCLUDED_TYPES = 5
CONNECT_TIMEOUT_SECONDS = 3.0

_PLACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,512}$")
_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$")
_REGION_RE = re.compile(r"^[A-Za-z]{2}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class PlacesErrorCode(str, Enum):
    DISABLED = "PLACES_DISABLED"
    NOT_CONFIGURED = "PLACES_NOT_CONFIGURED"
    INVALID_INPUT = "PLACES_INVALID_INPUT"
    BUDGET_EXHAUSTED = "PLACES_BUDGET_EXHAUSTED"
    BUDGET_UNAVAILABLE = "PLACES_BUDGET_UNAVAILABLE"
    INVALID_CREDENTIALS = "PLACES_INVALID_CREDENTIALS"
    PERMISSION_DENIED = "PLACES_PERMISSION_DENIED"
    API_NOT_ENABLED = "PLACES_API_NOT_ENABLED"
    BILLING_DISABLED = "PLACES_BILLING_DISABLED"
    QUOTA_EXHAUSTED = "PLACES_QUOTA_EXHAUSTED"
    RATE_LIMITED = "PLACES_RATE_LIMITED"
    BAD_REQUEST = "PLACES_BAD_REQUEST"
    NOT_FOUND = "PLACES_NOT_FOUND"
    UNAVAILABLE = "PLACES_UNAVAILABLE"
    TIMEOUT = "PLACES_TIMEOUT"
    NETWORK_ERROR = "PLACES_NETWORK_ERROR"
    RESPONSE_TOO_LARGE = "PLACES_RESPONSE_TOO_LARGE"
    MALFORMED_RESPONSE = "PLACES_MALFORMED_RESPONSE"
    UNEXPECTED_RESPONSE = "PLACES_UNEXPECTED_RESPONSE"


_RETRYABLE = frozenset({PlacesErrorCode.RATE_LIMITED, PlacesErrorCode.UNAVAILABLE, PlacesErrorCode.TIMEOUT,
                        PlacesErrorCode.NETWORK_ERROR})


class PlacesError(Exception):
    """A typed, privacy-safe outcome: the message IS the code; nothing from Google or the request is kept."""

    def __init__(self, code: PlacesErrorCode, *, http_status: int | None = None) -> None:
        super().__init__(code.value)
        self.code = code
        self.http_status = http_status
        self.retryable = code in _RETRYABLE


@dataclass(frozen=True)
class LatLng:
    latitude: float
    longitude: float


@dataclass(frozen=True)
class PlaceSummary:
    """Public place data as returned (None = Google did not provide it — never a default or a guess).
    Name / address / id are excluded from repr so an accidental log of the object does not leak them."""

    place_id: str = field(repr=False)
    display_name: str | None = field(default=None, repr=False)
    formatted_address: str | None = field(default=None, repr=False)
    location: LatLng | None = field(default=None, repr=False)
    primary_type: str | None = None
    types: tuple[str, ...] = ()
    business_status: str | None = None


@dataclass(frozen=True)
class PlaceDetails(PlaceSummary):
    rating: float | None = None
    user_rating_count: int | None = None
    website_uri: str | None = field(default=None, repr=False)
    opening_hours: tuple[str, ...] | None = None  # Google's weekday descriptions, as given
    maps_uri: str | None = field(default=None, repr=False)


# ---------------------------------------------------------------------------------------------- parsing
def _str(value, limit: int = 1000) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _latlng(value) -> LatLng | None:
    if not isinstance(value, dict):
        return None
    lat, lng = value.get("latitude"), value.get("longitude")
    if (isinstance(lat, (int, float)) and isinstance(lng, (int, float)) and not isinstance(lat, bool)
            and not isinstance(lng, bool) and -90 <= lat <= 90 and -180 <= lng <= 180):
        return LatLng(float(lat), float(lng))
    return None


def _summary_fields(raw: dict) -> dict:
    place_id = raw.get("id")
    if not isinstance(place_id, str) or not _PLACE_ID_RE.fullmatch(place_id):
        raise PlacesError(PlacesErrorCode.MALFORMED_RESPONSE)
    name = raw.get("displayName")
    types = raw.get("types")
    return {
        "place_id": place_id,
        "display_name": _str(name.get("text"), 300) if isinstance(name, dict) else None,
        "formatted_address": _str(raw.get("formattedAddress")),
        "location": _latlng(raw.get("location")),
        "primary_type": _str(raw.get("primaryType"), 64),
        "types": tuple(t for t in types if isinstance(t, str) and _TYPE_RE.fullmatch(t))[:50] if isinstance(types, list) else (),
        "business_status": _str(raw.get("businessStatus"), 64),
    }


def parse_summary(raw) -> PlaceSummary:
    if not isinstance(raw, dict):
        raise PlacesError(PlacesErrorCode.MALFORMED_RESPONSE)
    return PlaceSummary(**_summary_fields(raw))


def parse_details(raw) -> PlaceDetails:
    if not isinstance(raw, dict):
        raise PlacesError(PlacesErrorCode.MALFORMED_RESPONSE)
    rating = raw.get("rating")
    count = raw.get("userRatingCount")
    hours = raw.get("regularOpeningHours")
    weekday = hours.get("weekdayDescriptions") if isinstance(hours, dict) else None
    website = _str(raw.get("websiteUri"), 2048)
    maps = _str(raw.get("googleMapsUri"), 2048)
    return PlaceDetails(
        **_summary_fields(raw),
        rating=float(rating) if isinstance(rating, (int, float)) and not isinstance(rating, bool) and 0 <= rating <= 5 else None,
        user_rating_count=count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None,
        website_uri=website if website and website.lower().startswith(("https://", "http://")) else None,
        opening_hours=tuple(d[:200] for d in weekday if isinstance(d, str))[:7] if isinstance(weekday, list) else None,
        maps_uri=maps if maps and maps.lower().startswith("https://") else None,
    )


def parse_place_list(body) -> list[PlaceSummary]:
    if not isinstance(body, dict):
        raise PlacesError(PlacesErrorCode.MALFORMED_RESPONSE)
    places = body.get("places", [])  # Google returns `{}` when nothing matched
    if not isinstance(places, list):
        raise PlacesError(PlacesErrorCode.MALFORMED_RESPONSE)
    return [parse_summary(p) for p in places[:MAX_RESULTS]]


# ----------------------------------------------------------------------------------------- error mapping
def classify_error(status: int, body) -> PlacesErrorCode:
    """Google's error envelope `{"error": {"code", "status", "details": [{"reason", "metadata"}]}}` -> a code."""
    err = body.get("error") if isinstance(body, dict) else None
    reasons: set[str] = set()
    quota_hint = ""
    if isinstance(err, dict):
        for d in err.get("details") or []:
            if isinstance(d, dict) and isinstance(d.get("reason"), str):
                reasons.add(d["reason"])
                meta = d.get("metadata")
                if isinstance(meta, dict):
                    quota_hint += " ".join(str(v) for v in meta.values() if isinstance(v, str)).lower()
    if "API_KEY_INVALID" in reasons or status == 401:
        return PlacesErrorCode.INVALID_CREDENTIALS
    if "SERVICE_DISABLED" in reasons or "API_DISABLED" in reasons:
        return PlacesErrorCode.API_NOT_ENABLED
    if "BILLING_DISABLED" in reasons:
        return PlacesErrorCode.BILLING_DISABLED
    if status == 429:
        return PlacesErrorCode.QUOTA_EXHAUSTED if ("perday" in quota_hint.replace(" ", "") or "per day" in quota_hint) \
            else PlacesErrorCode.RATE_LIMITED
    if status == 403:
        return PlacesErrorCode.PERMISSION_DENIED  # incl. API_KEY_*_BLOCKED key restrictions
    if status == 404:
        return PlacesErrorCode.NOT_FOUND
    if status == 400:
        return PlacesErrorCode.BAD_REQUEST
    if 500 <= status <= 599:
        return PlacesErrorCode.UNAVAILABLE
    return PlacesErrorCode.UNEXPECTED_RESPONSE


# ---------------------------------------------------------------------------------------------- validation
def _invalid() -> PlacesError:
    return PlacesError(PlacesErrorCode.INVALID_INPUT)


def _check_center(center: LatLng, radius_m: float) -> dict:
    if not isinstance(center, LatLng) or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                                  and math.isfinite(v) for v in (center.latitude, center.longitude, radius_m)):
        raise _invalid()
    if not (-90 <= center.latitude <= 90 and -180 <= center.longitude <= 180 and 0 < radius_m <= MAX_RADIUS_METERS):
        raise _invalid()
    return {"circle": {"center": {"latitude": center.latitude, "longitude": center.longitude}, "radius": float(radius_m)}}


def _check_common(max_results: int, language_code: str | None, region_code: str | None) -> dict:
    if not isinstance(max_results, int) or isinstance(max_results, bool) or not 1 <= max_results <= MAX_RESULTS:
        raise _invalid()
    out: dict = {}
    if language_code is not None:
        if not isinstance(language_code, str) or not _LANGUAGE_RE.fullmatch(language_code):
            raise _invalid()
        out["languageCode"] = language_code
    if region_code is not None:
        if not isinstance(region_code, str) or not _REGION_RE.fullmatch(region_code):
            raise _invalid()
        out["regionCode"] = region_code.upper()
    return out


# ---------------------------------------------------------------------------------------------- client
class PlacesClient:
    def __init__(self, settings, *, budget: PlacesRequestBudget, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._budget = budget
        timeout = float(settings.gmb_places_timeout_seconds)
        self._http = httpx.AsyncClient(
            base_url=settings.gmb_places_base_url,
            timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT_SECONDS, timeout)),
            follow_redirects=False,
            transport=transport,
        )

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ public operations
    async def search_text(self, text_query: str, *, center: LatLng, radius_m: float, max_results: int = MAX_RESULTS,
                          language_code: str | None = None, region_code: str | None = None) -> list[PlaceSummary]:
        """Text Search with a location BIAS (one page; results outside the circle are possible). The order of the
        returned list is the API's relevance order for this request — not a Google Maps ranking."""
        self._preflight()
        if not isinstance(text_query, str):
            raise _invalid()
        query = " ".join(text_query.split())
        if not query or len(query) > MAX_QUERY_LENGTH or _CONTROL_RE.search(text_query):
            raise _invalid()
        body = {"textQuery": query, "locationBias": _check_center(center, radius_m), "pageSize": max_results,
                **_check_common(max_results, language_code, region_code)}
        return await self._run("search_text", "POST", "/places:searchText", SEARCH_FIELD_MASK, body, parse_place_list)

    async def search_nearby(self, *, center: LatLng, radius_m: float, included_types: tuple[str, ...] = (),
                            max_results: int = MAX_RESULTS, rank_by_distance: bool = False,
                            language_code: str | None = None, region_code: str | None = None) -> list[PlaceSummary]:
        """Nearby Search restricted to a circle (one request, at most 20 results — never an exhaustive list)."""
        self._preflight()
        types = tuple(included_types or ())
        if len(types) > MAX_INCLUDED_TYPES or any(not isinstance(t, str) or not _TYPE_RE.fullmatch(t) for t in types):
            raise _invalid()
        body = {"locationRestriction": _check_center(center, radius_m), "maxResultCount": max_results,
                "rankPreference": "DISTANCE" if rank_by_distance else "POPULARITY",
                **_check_common(max_results, language_code, region_code)}
        if types:
            body["includedTypes"] = list(types)
        return await self._run("search_nearby", "POST", "/places:searchNearby", SEARCH_FIELD_MASK, body, parse_place_list)

    async def get_place(self, place_id: str, *, language_code: str | None = None) -> PlaceDetails:
        self._preflight()
        if not isinstance(place_id, str) or not _PLACE_ID_RE.fullmatch(place_id):
            raise _invalid()
        params = _check_common(1, language_code, None)
        path = f"/places/{place_id}" + (f"?languageCode={params['languageCode']}" if params else "")
        return await self._run("get_place", "GET", path, DETAILS_FIELD_MASK, None, parse_details)

    # ------------------------------------------------------------------ internals
    def _preflight(self) -> None:
        if not self._settings.gmb_places_enabled:
            raise PlacesError(PlacesErrorCode.DISABLED)
        if not self._settings.google_places_api_key.get_secret_value().strip():
            raise PlacesError(PlacesErrorCode.NOT_CONFIGURED)

    def _log(self, operation: str, outcome: str, *, status: int | None = None, started: float | None = None,
             results: int | None = None) -> None:
        extra = {"operation": operation, "outcome": outcome, "http_status": status, "results": results}
        if started is not None:
            extra["duration_ms"] = int((time.monotonic() - started) * 1000)
        (logger.info if outcome == "ok" else logger.warning)("gmb_places.request", extra=extra)

    async def _run(self, operation: str, method: str, path: str, field_mask: str, body: dict | None, parse):
        """Budget -> one HTTP attempt -> status/JSON checks -> parse. All state is local (safe to share the client
        across concurrent requests)."""
        try:
            await self._budget.reserve()
        except BudgetExhausted:
            self._log(operation, PlacesErrorCode.BUDGET_EXHAUSTED.value)
            raise PlacesError(PlacesErrorCode.BUDGET_EXHAUSTED) from None
        except BudgetUnavailable:
            self._log(operation, PlacesErrorCode.BUDGET_UNAVAILABLE.value)
            raise PlacesError(PlacesErrorCode.BUDGET_UNAVAILABLE) from None

        headers = {
            "X-Goog-Api-Key": self._settings.google_places_api_key.get_secret_value().strip(),
            "X-Goog-FieldMask": field_mask,
            "Accept": "application/json",
        }
        started = time.monotonic()
        status: int | None = None

        def fail(code: PlacesErrorCode) -> PlacesError:
            self._log(operation, code.value, status=status, started=started)
            return PlacesError(code, http_status=status)

        try:
            async with self._http.stream(method, path, json=body, headers=headers) as response:
                status = response.status_code
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                    raise fail(PlacesErrorCode.RESPONSE_TOO_LARGE)
                chunks, total = [], 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise fail(PlacesErrorCode.RESPONSE_TOO_LARGE)
                    chunks.append(chunk)
        except PlacesError:
            raise
        except httpx.TimeoutException:
            raise fail(PlacesErrorCode.TIMEOUT) from None
        except httpx.HTTPError:
            raise fail(PlacesErrorCode.NETWORK_ERROR) from None

        raw = b"".join(chunks)
        try:
            data = json.loads(raw) if raw else None
        except (ValueError, UnicodeDecodeError):
            data = None
            if 200 <= status < 300:
                raise fail(PlacesErrorCode.MALFORMED_RESPONSE) from None
        if not 200 <= status < 300:
            raise fail(classify_error(status, data))  # incl. 3xx (redirects are never followed)
        if data is None:
            raise fail(PlacesErrorCode.UNEXPECTED_RESPONSE)
        try:
            result = parse(data)
        except PlacesError as exc:
            raise fail(exc.code) from None
        self._log(operation, "ok", status=status, started=started,
                  results=len(result) if isinstance(result, list) else 1)
        return result
