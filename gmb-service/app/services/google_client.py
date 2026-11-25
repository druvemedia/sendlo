"""All Google Business Profile API knowledge lives in this one class.

If Google changes an endpoint, a field name, or an API version, this is the
only file that changes — nothing else in gmb-service (or, per the
architecture, any other Sendlo service) talks to Google directly.

Endpoint shapes follow Google's current, officially documented contracts
(verified against developers.google.com during the architecture discovery
phase — see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md, "Google API
Findings"), not older tutorials:
  - OAuth authorize/token/revoke: accounts.google.com / oauth2.googleapis.com
  - Identity resolution: the standard OpenID Connect userinfo endpoint
  - Account discovery: My Business Account Management API v1
    (`accounts.list`)
  - Location discovery: My Business Business Information API v1
    (`accounts.locations.list`)
  - Location profile retrieval (GMB-2): My Business Business Information
    API v1 (`locations.get`) — verified live against Google's current
    reference docs this phase: `GET {base}/{name=locations/*}`, `readMask`
    required, resource `name` is the BARE `locations/{locationId}` form
    (no `accounts/` prefix) — see `get_location`'s own docstring for why
    that differs from what `GmbLocation.google_location_resource` stores.
  - Review listing (Phase 2): the LEGACY My Business API v4
    (`accounts.locations.reviews.list`) — reviews never migrated to a
    dedicated API when the rest of the old My Business API was split into
    the newer per-purpose APIs above; this is current fact, not an
    oversight (see docs/GMB_REVIEW_AUTOMATION_ARCHITECTURE.md).
  - Review reply read + publish (GMB-5): same LEGACY My Business API v4
    (`accounts.locations.reviews.get` / `.updateReply`) — verified live
    against Google's current reference docs this phase: `GET
    {name=accounts/*/locations/*/reviews/*}` and `PUT .../reply` with body
    `{"comment": "..."}`; "a reply is created if one does not exist ...
    only valid if the specified location is verified" (i.e. Google itself
    performs a blind overwrite — see `update_review_reply`'s own docstring
    for why GMB-5 reconciles Google's current state before ever calling
    it). `update_review_reply` is this codebase's first and only Google
    WRITE call for review replies.
  - Local Posts create + get (GMB-6): same LEGACY My Business API v4
    (`accounts.locations.localPosts.create` / `.get`) — verified live
    against Google's current reference docs this phase:
    `POST {location_resource}/localPosts` and
    `GET {name=accounts/*/locations/*/localPosts/*}`. `topicType` is
    required; `EVENT` topic types additionally REQUIRE an `event` object
    (`LocalPostEvent.schedule` — start/end date AND time), `OFFER` topic
    types require an `offer` object (`couponCode`/`redeemOnlineUrl`/
    `termsConditions`), and any topic type's `callToAction` needs a
    structured `actionType` enum (GMB-6 FIX-A: corrected from an earlier,
    inaccurate claim that EVENT and OFFER shared the identical schedule
    requirement) — Sendlo's current architecture captures none of this as
    structured data, so GMB-6 only ever publishes `topicType: STANDARD`
    with no `callToAction` (see `GmbPostType`'s own docstring).
    `create_local_post` is this codebase's only Google CREATE call for
    Local Posts. GMB-12H-1 adds `patch_local_post`
    (`PATCH {name}?updateMask=...`, summary/callToAction only) and
    `delete_local_post` (`DELETE {name}`), both addressed solely by an
    existing resource id — neither ever creates or searches for a post.

Live status (observed read-only in production, 2026-11-22): a real Google
Cloud OAuth client and public HTTPS callback are in use, and account/location
discovery and review sync succeed against Google. The OAuth token endpoint is
the one place where failures are routine: refresh tokens were rejected with
`invalid_grant` ~7 days after each connect, the signature of an OAuth consent
screen in Testing status (see `docs/operations/configuration-reference.md`,
gmb-service section) — hence the `GoogleOAuthError` hierarchy below. Tests use
`tests/fake_google_client.py` and `respx`-mocked HTTP, never a live Google
server — see `tests/test_google_client_reviews.py` and
`tests/test_google_client_oauth_token.py`.
"""

import re
from urllib.parse import quote, urlencode

import httpx

from app.core.config import Settings
from app.core.log_privacy import redact_google
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.google_client")

# Redacts bearer tokens out of logged headers/URLs — every authenticated
# call carries one, and it must never land in logs verbatim.
_REDACTED = "<redacted>"


def _redact_headers(headers: dict | None) -> dict | None:
    if headers is None:
        return None
    return {k: (_REDACTED if k.lower() == "authorization" else v) for k, v in headers.items()}


_TOKEN_PARAM_RE = re.compile(r"((?:access_token|refresh_token|client_secret)=)[^&]+")


def _redact_url(url: str) -> str:
    """Tokens AND Google resource ids/page tokens (log-privacy): the account/location/review ids in a
    path identify a customer's business and never belong in a log line or an error message."""
    return redact_google(_TOKEN_PARAM_RE.sub(rf"\1{_REDACTED}", url))


_MAX_DIAGNOSTIC_LENGTH = 200

# Defence in depth for Google-authored diagnostic text before it is logged:
# Google's OAuth `error_description` never carries credentials today, but a
# log line must stay safe even if that changes. Access tokens (`ya29.`),
# refresh tokens (`1//`), authorization codes (`4/`) and client secrets
# (`GOCSPX-`) are Google's documented/observed prefixes.
_CREDENTIAL_RE = re.compile(r"(ya29\.|1//|\b4/|GOCSPX-)[A-Za-z0-9._~+/=-]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_diagnostic(value: object) -> str | None:
    """Google-authored diagnostic text, safe to log: string only, control
    characters collapsed, credential-shaped substrings and Google resource ids
    redacted, truncated. `None` for anything that is not a non-empty string."""
    if not isinstance(value, str):
        return None
    text = _CONTROL_CHARS_RE.sub(" ", value).strip()
    if not text:
        return None
    text = _redact_url(_CREDENTIAL_RE.sub(_REDACTED, text))
    return text[:_MAX_DIAGNOSTIC_LENGTH]


def _parse_oauth_error(response: httpx.Response) -> tuple[str | None, str | None, str | None]:
    """`(error, error_description, error_subtype)` from Google's OAuth 2.0
    error envelope (RFC 6749 §5.2, used by the token and revoke endpoints):
    `{"error": "invalid_grant", "error_description": "..."}` — `error` is a
    STRING here, unlike the Business Profile APIs' `{"error": {...}}` object.
    Anything absent, malformed or not in that shape yields `None`s — never a
    guess."""
    try:
        body = response.json()
    except ValueError:
        return None, None, None
    if not isinstance(body, dict) or not isinstance(body.get("error"), str):
        return None, None, None
    error = body["error"].strip()[:64] or None
    if error is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+", error):
        # RFC 6749 restricts `error` to a token; anything else is not a code
        # this service can classify on, so it is kept only as "unknown".
        error = "unrecognized_error"
    return error, _sanitize_diagnostic(body.get("error_description")), _sanitize_diagnostic(body.get("error_subtype"))


def _safe_google_error_detail(response: httpx.Response) -> str:
    """Google's documented error shape is `{"error": {"code": ...,
    "message": ...}}` — extracting just those two fields (and truncating)
    keeps a raised exception's message diagnostic without embedding the
    full raw response body, which the shared exception handler would
    otherwise log verbatim via `AppException.message`. Same extraction
    `_log_error` already does for its own log line, reused here so a
    raised exception's message never carries more than that log line does.

    The OAuth envelope (`{"error": "<string>", ...}`, token/revoke endpoints)
    is recognised too and reduced to the bare error code — its
    `error_description` is logged by `_log_error`, never put in a message.
    """
    try:
        body = response.json()
    except ValueError:
        return "non-JSON response"
    google_error = body.get("error", {}) if isinstance(body, dict) else {}
    if isinstance(google_error, str):
        oauth_error, _, _ = _parse_oauth_error(response)
        return oauth_error or "unknown_error"
    if not isinstance(google_error, dict):
        return "unexpected response shape"
    code = google_error.get("code", "unknown_error")
    message = google_error.get("message", "")
    detail = f"{code}: {message}" if message else str(code)
    return detail[:_MAX_DIAGNOSTIC_LENGTH]


# --- Review-sync error classification (Phase 2) ---
# Distinct typed exceptions, not just `ExternalServiceException`, because
# `review_sync_service.py`'s retry policy genuinely differs per case (see
# each class) — same reasoning instagram-service's `graph_client.py` gives
# for `MetaConsentRequiredError`/`MetaGraphRateLimitedError` being their
# own types instead of one generic wrapper.
class GoogleAuthExpiredError(ExternalServiceException):
    """401 — the access token was rejected. `review_sync_service.py`
    forces one token refresh and retries the same page once; if the
    refresh itself fails, the account is marked disconnected."""


class GooglePermissionDeniedError(ExternalServiceException):
    """403 — insufficient permission, a missing/revoked scope, an
    unverified location, or (as of Phase 2, expected for every live call)
    this project's Business Profile API access not yet being approved.
    Google does not reliably distinguish these causes in the response
    body, so this is one exception type with the raw status/message
    preserved via `_log_error` for operator diagnosis. Never retried.
    """


class GoogleInvalidRequestError(ExternalServiceException):
    """400/422 — Google DEFINITIVELY rejected the request body. Nothing was
    created, so it is never "ambiguous". Only raised where a caller opts in
    (`create_local_post`), so no other endpoint's behaviour changes. Retrying
    the identical request would fail identically — callers must not loop on it.

    GMB-10E-FIX-1: carries just enough STRUCTURED detail for a caller to tell
    whether the rejection was caused by the `media` field, without keeping the
    raw provider payload: the HTTP status, Google's canonical status string
    (e.g. `INVALID_ARGUMENT`) and the bare field paths from the standard
    `google.rpc.BadRequest` detail (`error.details[].fieldViolations[].field`).
    Violation descriptions and the rest of the body are deliberately dropped.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        google_status: str | None = None,
        field_paths: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.google_status = google_status
        self.field_paths = field_paths

    @property
    def is_media_rejection(self) -> bool:
        """True ONLY with concrete structured evidence: Google named at least
        one offending field and EVERY named field is `media` (or beneath it).
        Never inferred from the status code, the message text, or the mere
        presence of media in the request. A rejection that also names another
        field (summary, callToAction, ...) is not media-caused — dropping the
        image would not make the post valid."""
        return bool(self.field_paths) and all(_is_media_field(path) for path in self.field_paths)


_FIELD_WRAPPERS = frozenset({"localpost", "local_post", "post", "request", "body"})
_MAX_FIELD_PATHS = 20
_MAX_FIELD_PATH_LENGTH = 200


def _is_media_field(path: str) -> bool:
    """`media`, `media[0]`, `media[0].source_url`, `localPost.media[0].sourceUrl`
    ... — the first real path segment must be exactly `media`. A field such as
    `summary` or `callToAction.url` never qualifies, whatever else it says."""
    segments = [seg for seg in re.split(r"[.\[\]]+", path.strip().lower()) if seg]
    while segments and segments[0] in _FIELD_WRAPPERS:
        segments = segments[1:]
    return bool(segments) and segments[0] == "media"


def _extract_invalid_request_detail(response: httpx.Response) -> tuple[str | None, tuple[str, ...]]:
    """`(google_status, field_paths)` from Google's standard error envelope
    (`{"error": {"status": ..., "details": [{"fieldViolations": [{"field":
    ...}]}]}}`, i.e. `google.rpc.BadRequest`). Anything absent or malformed
    yields `(None, ())` — never a guess."""
    try:
        body = response.json()
    except ValueError:
        return None, ()
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None, ()
    status = error.get("status")
    google_status = status[:64] if isinstance(status, str) else None
    paths: list[str] = []
    details = error.get("details")
    for detail in details if isinstance(details, list) else ():
        if not isinstance(detail, dict):
            continue
        violations = detail.get("fieldViolations", detail.get("field_violations"))
        for violation in violations if isinstance(violations, list) else ():
            field = violation.get("field") if isinstance(violation, dict) else None
            if isinstance(field, str) and field.strip() and len(paths) < _MAX_FIELD_PATHS:
                paths.append(field.strip()[:_MAX_FIELD_PATH_LENGTH])
    return google_status, tuple(paths)


class GoogleResourceNotFoundError(ExternalServiceException):
    """404 — the location or review resource no longer exists on Google's
    side. Never retried; the location's sync attempt is marked failed for
    this pass and picked up again next cycle in case it was transient."""


class GoogleReviewNotFoundError(GoogleResourceNotFoundError):
    """404 on a specific REVIEW resource (`reviews.get` / `reviews.updateReply`).
    A subclass, so every existing `except GoogleResourceNotFoundError` keeps
    matching; location/account/localPost 404s are NOT this type. Typed by the
    call site that made the request, never by message text. Google's 404 here
    is not proof the review was deleted (see `GmbReviewNotFoundHold`), so
    callers must not treat it as such. The message carries only the operation
    and Google's own sanitized error detail — never the request URL."""

    operation: str = "REVIEW"


class GoogleReviewReadNotFoundError(GoogleReviewNotFoundError):
    """404 from `reviews.get` (the read done before publishing)."""

    operation = "GET_REVIEW"


class GoogleReviewReplyNotFoundError(GoogleReviewNotFoundError):
    """404 from `reviews.updateReply` (the reply write)."""

    operation = "UPDATE_REPLY"


class GoogleRateLimitedError(ExternalServiceException):
    """429 — project-level or per-minute quota exceeded. Carries
    `retry_after_seconds` parsed from Google's `Retry-After` header when
    present, which `review_sync_service.py` prefers over its own computed
    backoff delay."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Google's `Retry-After` header on a 429, if present and numeric —
    shared by `_raise_classified` and `list_reviews_page`'s own inline
    429 handling, which do the identical parse."""
    header = response.headers.get("Retry-After")
    if header is None:
        return None
    try:
        return float(header)
    except ValueError:
        return None


# --- OAuth token endpoint errors (authorization_code + refresh_token grants) ---
# Google's token endpoint speaks RFC 6749 §5.2, not the Business Profile error
# envelope, and its failures mean different things that callers MUST NOT
# conflate:
#   - invalid_grant      -> the grant (refresh token / auth code) is dead; only
#                           the owner reconnecting can fix it. 409.
#   - invalid_client etc -> Sendlo's OAuth client configuration is wrong; the
#                           owner can do nothing about it. 502, never a reconnect
#                           prompt and never a reason to disconnect an account.
#   - 5xx / 429 / timeout / network -> transient. 502, retryable, never disconnects.
#   - unparsable / incomplete success body -> 502.
# Every message below is client-safe: no URL, credential, code or token. The
# OAuth error code, Google's `error_description` and the grant type travel as
# attributes for structured internal logging only.
_OAUTH_CONFIGURATION_ERRORS = frozenset(
    {
        "invalid_client",
        "unauthorized_client",
        "redirect_uri_mismatch",
        "invalid_request",
        "invalid_scope",
        "unsupported_grant_type",
        "unsupported_response_type",
    }
)

GOOGLE_AUTH_FAILED = "GOOGLE_AUTH_FAILED"

_REAUTH_MESSAGE = "Google rejected this account's authorization. Reconnect the Google account to continue."
_AUTH_CODE_REJECTED_MESSAGE = "Google rejected the sign-in attempt. Start connecting the Google account again."
_CONFIGURATION_MESSAGE = "Google sign-in is unavailable because of a server configuration problem. Please contact support."
_TRANSIENT_MESSAGE = "Google's sign-in service is temporarily unavailable. Please try again shortly."
_MALFORMED_MESSAGE = "Google's sign-in service returned an unexpected response. Please try again shortly."


class GoogleOAuthError(ExternalServiceException):
    """Any failure of a call to Google's OAuth token endpoint. Subclasses
    `ExternalServiceException`, so every existing `except
    ExternalServiceException` keeps matching; a subclass may change the HTTP
    mapping (see `GoogleOAuthGrantInvalidError`)."""

    category = "unknown"

    def __init__(
        self,
        message: str,
        *,
        grant_type: str,
        http_status: int | None = None,
        oauth_error: str | None = None,
        oauth_error_description: str | None = None,
        oauth_error_subtype: str | None = None,
        errors: list[dict] | None = None,
    ) -> None:
        super().__init__(message, errors=errors)
        self.grant_type = grant_type
        self.http_status = http_status
        self.oauth_error = oauth_error
        self.oauth_error_description = oauth_error_description
        self.oauth_error_subtype = oauth_error_subtype

    def log_fields(self) -> dict:
        """Structured, credential-free fields for internal logs."""
        return {
            "oauth_category": self.category,
            "grant_type": self.grant_type,
            "http_status": self.http_status,
            "oauth_error": self.oauth_error,
            "oauth_error_description": self.oauth_error_description,
            "oauth_error_subtype": self.oauth_error_subtype,
        }


class GoogleOAuthGrantInvalidError(GoogleOAuthError):
    """`invalid_grant`: Google will never accept this grant again (refresh
    token expired/revoked, or an authorization code that is expired/used).
    HTTP 409 + `GOOGLE_AUTH_FAILED` — never 401, which Sendlo's clients reserve
    for the user's own Sendlo session. For the refresh grant,
    `GmbOAuthService._refresh` also retires the account (`connected=False`)."""

    status_code = 409
    error_code = GOOGLE_AUTH_FAILED
    category = "grant_invalid"

    def __init__(self, message: str = _REAUTH_MESSAGE, **kwargs) -> None:
        kwargs.setdefault(
            "errors", [{"code": GOOGLE_AUTH_FAILED, "message": message, "reason": GOOGLE_AUTH_FAILED}]
        )
        super().__init__(message, **kwargs)


class GoogleRefreshTokenMissingError(GoogleOAuthGrantInvalidError):
    """No refresh token is stored, so the access token cannot be renewed —
    the same owner-facing condition as `invalid_grant` (reconnect required),
    detected locally without calling Google."""

    category = "refresh_token_missing"

    def __init__(self) -> None:
        super().__init__(grant_type="refresh_token", oauth_error="missing_refresh_token")


class GoogleOAuthConfigurationError(GoogleOAuthError):
    """`invalid_client`, `unauthorized_client`, `redirect_uri_mismatch`,
    `invalid_request`, ... or any other non-transient rejection that is not
    `invalid_grant`. A Sendlo-side problem: stays 502, never disconnects."""

    category = "configuration"


class GoogleOAuthTransientError(GoogleOAuthError):
    """5xx, 429, timeout or network failure. Stays 502; retryable; never
    disconnects an account."""

    category = "transient"


class GoogleOAuthMalformedResponseError(GoogleOAuthError):
    """A response that is not the documented token-endpoint shape (non-JSON,
    not an object, missing/invalid `access_token`, ...). Stays 502."""

    category = "malformed"


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


# Google's documented `starRating` enum (v4 Review resource) -> the 1-5
# integer this project stores. STAR_RATING_UNSPECIFIED and anything
# unrecognized map to None rather than guessing.
_STAR_RATING_VALUES = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5}


def parse_star_rating(value: str | None) -> int | None:
    if not value:
        return None
    return _STAR_RATING_VALUES.get(value)


# --- GMB-9A: review media (v4 `reviewMediaItems[]`, added 2026-04-20) ---
# Google documents exactly three fields per item — `thumbnailUrl` ("FIFE url
# for the photo, or video thumbnail if `videoUrl` is present"),
# `thumbnailLabel` (author-provided) and `videoUrl` (playable) — and NO
# media id, format, attribution, or URL-lifetime guarantee, so none is
# invented here. A `videoUrl` means VIDEO, otherwise IMAGE.
#
# Defensive bounds (Google documents no limit for any of these):
#   - URLs: 2048 chars, the same bound this codebase already applies to
#     every other Google URL column (`GmbReview.reviewer_profile_photo_url`,
#     `google_review_reply_url`).
#   - Label: 255 chars, this codebase's convention for short display strings
#     (`reviewer_display_name`, `display_name`); it is cosmetic, so it is
#     truncated rather than dropped.
#   - Item count: 20 per review — a generous display bound; extra items are
#     dropped (never the whole list) so one pathological review cannot bloat
#     its row.
# A URL is never truncated (a cut-off URL is a broken or different URL): an
# item whose thumbnail or video URL is missing, non-http(s), or over-long is
# dropped entirely instead, so an unplayable video is never mislabelled as an
# IMAGE.
MAX_REVIEW_MEDIA_ITEMS = 20
MAX_REVIEW_MEDIA_URL_LENGTH = 2048
MAX_REVIEW_MEDIA_LABEL_LENGTH = 255

REVIEW_MEDIA_TYPE_IMAGE = "IMAGE"
REVIEW_MEDIA_TYPE_VIDEO = "VIDEO"


def sanitize_google_url(value: object) -> str | None:
    """A trimmed `http(s)` URL within `MAX_REVIEW_MEDIA_URL_LENGTH`, else
    `None`. Anything else — non-string, empty, another scheme (e.g.
    `javascript:`), or over-long — is rejected rather than repaired.
    """
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url or len(url) > MAX_REVIEW_MEDIA_URL_LENGTH:
        return None
    if not (url.startswith("https://") or url.startswith("http://")):
        return None
    return url


def _sanitize_media_label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    label = "".join(ch for ch in value if ch >= " " and ch != "\x7f").strip()
    if not label:
        return None
    return label[:MAX_REVIEW_MEDIA_LABEL_LENGTH]


def parse_review_media_items(raw_items: object) -> list[dict]:
    """Normalize Google's `reviewMediaItems[]` into the shape stored on
    `GmbReview.review_media_items` and served by the API:
    `{"type": "IMAGE"|"VIDEO", "thumbnail_url": str, "video_url": str|None,
    "label": str|None}`. Always returns a list — `[]` when the key is
    absent, `null`, not a list, or every item was unusable — so the caller
    can overwrite the stored value unconditionally on every sync.
    """
    if not isinstance(raw_items, list):
        return []
    items: list[dict] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        thumbnail_url = sanitize_google_url(raw.get("thumbnailUrl"))
        if thumbnail_url is None:
            continue
        raw_video_url = raw.get("videoUrl")
        video_url = sanitize_google_url(raw_video_url)
        has_video = isinstance(raw_video_url, str) and bool(raw_video_url.strip())
        if has_video and video_url is None:
            continue
        items.append(
            {
                "type": REVIEW_MEDIA_TYPE_VIDEO if video_url else REVIEW_MEDIA_TYPE_IMAGE,
                "thumbnail_url": thumbnail_url,
                "video_url": video_url,
                "label": _sanitize_media_label(raw.get("thumbnailLabel")),
            }
        )
        if len(items) >= MAX_REVIEW_MEDIA_ITEMS:
            break
    return items


class GoogleBusinessProfileClient:
    """Thin wrapper over Google's OAuth + Business Profile APIs for
    connecting a Google identity and discovering its locations.
    """

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(timeout=15.0)

    async def close(self) -> None:
        await self._http.aclose()

    def _log_error(self, *, url: str, response: httpx.Response) -> None:
        try:
            body = response.json()
        except ValueError:
            body = {"raw_text": response.text}
        google_error = body.get("error", {}) if isinstance(body, dict) else {}
        if isinstance(google_error, str):
            # OAuth envelope (revoke endpoint): the code plus Google's
            # sanitized description, which the Business Profile branch below
            # would otherwise drop.
            code, message, _ = _parse_oauth_error(response)
        elif isinstance(google_error, dict):
            code, message = google_error.get("code"), google_error.get("message")
        else:
            code, message = None, str(google_error)
        logger.error(
            "google_api.error",
            extra={
                "google_error": {
                    "status": response.status_code,
                    "code": code,
                    "message": message,
                    "url": _redact_url(url),
                }
            },
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        classify_errors: bool = False,
        classify_invalid_request: bool = False,
        not_found_error: type[GoogleResourceNotFoundError] = GoogleResourceNotFoundError,
        **kwargs,
    ) -> dict:
        """`classify_errors=True` raises the same typed exceptions
        `list_reviews_page` already uses (`GoogleAuthExpiredError` etc.)
        instead of a flat `ExternalServiceException` — opt-in, not the
        default, because a 401/403 means something different depending on
        the call: for account/location discovery (an access token already
        obtained) it genuinely means "expired token"/"permission denied"
        exactly as those classes describe. The OAuth token-endpoint calls
        (`exchange_code_for_tokens`/`refresh_access_token`) do NOT go through
        here at all — see `_token_request` and the `GoogleOAuthError`
        hierarchy for their own classification.
        """
        kwargs["headers"] = {**kwargs.get("headers", {})}
        try:
            response = await self._http.request(method, url, **kwargs)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # A review-resource 404 (typed by the calling operation) is logged
            # WITHOUT the request URL: it would carry the Google account,
            # location and review ids. The caller logs the internal review id.
            review_404 = exc.response.status_code == 404 and issubclass(not_found_error, GoogleReviewNotFoundError)
            self._log_error(url="<review-resource>" if review_404 else url, response=exc.response)
            if classify_errors:
                self._raise_classified(
                    url=url,
                    response=exc.response,
                    classify_invalid_request=classify_invalid_request,
                    not_found_error=not_found_error,
                )
            raise ExternalServiceException(
                f"Google API request to {_redact_url(url)} failed (status={exc.response.status_code}): "
                f"{_safe_google_error_detail(exc.response)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.error("google_api.transport_error", extra={"url": _redact_url(url), "error": _redact_url(str(exc))})
            raise ExternalServiceException(f"Google API request to {_redact_url(url)} failed: {_redact_url(str(exc))}") from exc
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            # GMB-2: a 200 with an unparsable body is a genuinely distinct
            # failure mode from an HTTP error status — httpx never raises
            # for it on its own, so without this it would propagate as a
            # raw, unclassified `json.JSONDecodeError` instead of the
            # controlled domain error every other failure path here
            # produces. Deliberately generic (not status-classified —
            # there is no status to classify), same as any other
            # transport-shape failure `_request` already maps.
            logger.error("google_api.malformed_response", extra={"url": _redact_url(url)})
            raise ExternalServiceException(f"Google API response from {_redact_url(url)} was not valid JSON") from exc

    def _raise_classified(
        self,
        *,
        url: str,
        response: httpx.Response,
        classify_invalid_request: bool = False,
        not_found_error: type[GoogleResourceNotFoundError] = GoogleResourceNotFoundError,
    ) -> None:
        """Shared status-code classification for discovery calls — mirrors
        `list_reviews_page`'s own classification exactly (same exception
        types, same 429 Retry-After parsing) so both code paths react the
        same way to the same Google error, without duplicating the
        try/except-per-status shape `list_reviews_page` uses (that method
        bypasses `_request` entirely for other reasons — see its
        docstring — but the classification logic itself is identical)."""
        detail = _safe_google_error_detail(response)
        if response.status_code == 401:
            raise GoogleAuthExpiredError(f"Google rejected the access token (401) for {_redact_url(url)}: {detail}")
        if response.status_code == 403:
            raise GooglePermissionDeniedError(f"Google denied access (403) for {_redact_url(url)}: {detail}")
        if response.status_code == 404:
            if issubclass(not_found_error, GoogleReviewNotFoundError):
                # Review-resource 404 (typed by the calling operation, see
                # `get_review`/`update_review_reply`): URL-free message.
                raise not_found_error(
                    f"Google review resource not found (404) during {not_found_error.operation}: {detail}"
                )
            raise not_found_error(f"Google resource not found (404) for {_redact_url(url)}: {detail}")
        if response.status_code == 429:
            raise GoogleRateLimitedError(
                f"Google rate limited (429) for {_redact_url(url)}: {detail}",
                retry_after_seconds=_parse_retry_after(response),
            )
        if classify_invalid_request and response.status_code in (400, 422):
            google_status, field_paths = _extract_invalid_request_detail(response)
            raise GoogleInvalidRequestError(
                f"Google rejected the request ({response.status_code}) for {_redact_url(url)}: {detail}",
                status_code=response.status_code,
                google_status=google_status,
                field_paths=field_paths,
            )

    def _auth_headers(self, access_token: str) -> dict:
        return {"Authorization": f"Bearer {access_token}"}

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------
    def build_authorization_url(self, *, state: str) -> str:
        """The URL the client redirects the user's browser to.

        `access_type=offline` + `prompt=consent` together guarantee Google
        returns a `refresh_token` on *every* completed consent, not just
        the very first one — without `prompt=consent`, a user who already
        granted this scope previously gets silently re-authorized with no
        refresh_token in the response, which would leave a stale/absent
        token unusable for any Phase 2+ background sync.
        """
        params = {
            "client_id": self._settings.gmb_client_id,
            "redirect_uri": self._settings.gmb_redirect_uri,
            "response_type": "code",
            "scope": self._settings.gmb_oauth_scopes,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        return f"{self._settings.gmb_oauth_authorize_base_url}?{urlencode(params)}"

    async def exchange_code_for_tokens(self, *, code: str) -> dict:
        """Authorization code -> access/refresh tokens.

        Returns Google's token response: `access_token`, `expires_in`,
        `scope`, `token_type`, `refresh_token` (present only if this consent
        required showing the consent screen — see `build_authorization_url`'s
        docstring) and, for time-limited grants, `refresh_token_expires_in`.
        Raises a `GoogleOAuthError` subclass on any failure (see
        `_token_request`).
        """
        return await self._token_request(
            grant_type="authorization_code",
            data={
                "code": code,
                "client_id": self._settings.gmb_client_id,
                "client_secret": self._settings.gmb_client_secret,
                "redirect_uri": self._settings.gmb_redirect_uri,
                "grant_type": "authorization_code",
            },
        )

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        """`refresh_token` -> a new `access_token` (+ `expires_in`, `scope`).
        Google normally returns no new `refresh_token` here, but OAuth 2.0
        allows rotation, so a returned one is passed through for the caller to
        persist. Raises a `GoogleOAuthError` subclass on any failure.
        """
        return await self._token_request(
            grant_type="refresh_token",
            data={
                "refresh_token": refresh_token,
                "client_id": self._settings.gmb_client_id,
                "client_secret": self._settings.gmb_client_secret,
                "grant_type": "refresh_token",
            },
        )

    async def _token_request(self, *, grant_type: str, data: dict) -> dict:
        """POST to Google's OAuth token endpoint (form-encoded, as RFC 6749
        requires) and classify the outcome. Deliberately bypasses `_request`:
        the token endpoint has its own error envelope and its own failure
        semantics (see the `GoogleOAuthError` hierarchy), and nothing about the
        request — form body (code / refresh token / client secret) — may reach
        a log line or a message. Only the grant type, HTTP status, OAuth error
        code, Google's sanitized `error_description` and non-secret response
        metadata are logged.
        """
        try:
            response = await self._http.post(
                self._settings.gmb_oauth_token_url,
                data=data,
                headers={"Accept": "application/json"},
            )
        except httpx.TimeoutException as exc:
            raise self._oauth_failure(
                GoogleOAuthTransientError(_TRANSIENT_MESSAGE, grant_type=grant_type, oauth_error="timeout")
            ) from exc
        except httpx.HTTPError as exc:
            raise self._oauth_failure(
                GoogleOAuthTransientError(
                    _TRANSIENT_MESSAGE, grant_type=grant_type, oauth_error=f"transport:{type(exc).__name__}"
                )
            ) from exc

        status = response.status_code
        if status >= 400:
            oauth_error, description, subtype = _parse_oauth_error(response)
            details = {
                "grant_type": grant_type,
                "http_status": status,
                "oauth_error": oauth_error,
                "oauth_error_description": description,
                "oauth_error_subtype": subtype,
            }
            if status >= 500 or status == 429:
                raise self._oauth_failure(GoogleOAuthTransientError(_TRANSIENT_MESSAGE, **details))
            if oauth_error == "invalid_grant":
                message = _REAUTH_MESSAGE if grant_type == "refresh_token" else _AUTH_CODE_REJECTED_MESSAGE
                raise self._oauth_failure(GoogleOAuthGrantInvalidError(message, **details))
            if oauth_error is None:
                # A 4xx that is not the OAuth envelope (e.g. an HTML error
                # page from a proxy): nothing to classify on.
                raise self._oauth_failure(GoogleOAuthMalformedResponseError(_MALFORMED_MESSAGE, **details))
            # Known configuration errors AND any unrecognised 4xx code: never
            # treated as a dead grant, never retried as transient.
            raise self._oauth_failure(GoogleOAuthConfigurationError(_CONFIGURATION_MESSAGE, **details))

        try:
            body = response.json()
        except ValueError:
            body = None
        access_token = body.get("access_token") if isinstance(body, dict) else None
        refresh_token = body.get("refresh_token") if isinstance(body, dict) else None
        expires_in = body.get("expires_in") if isinstance(body, dict) else None
        if (
            not isinstance(access_token, str)
            or not access_token
            or (refresh_token is not None and (not isinstance(refresh_token, str) or not refresh_token))
            or (expires_in is not None and _int_or_none(expires_in) is None)
        ):
            raise self._oauth_failure(
                GoogleOAuthMalformedResponseError(
                    _MALFORMED_MESSAGE, grant_type=grant_type, http_status=status, oauth_error="malformed_success_body"
                )
            )

        refresh_token_expires_in = _int_or_none(body.get("refresh_token_expires_in"))
        fields = {
            "grant_type": grant_type,
            "has_refresh_token": refresh_token is not None,
            "expires_in": _int_or_none(expires_in),
            "refresh_token_expires_in": refresh_token_expires_in,
        }
        if grant_type == "authorization_code" or refresh_token is not None or refresh_token_expires_in is not None:
            # A time-limited refresh token (`refresh_token_expires_in`, e.g. an
            # OAuth app in Testing status: 7 days) is the diagnostic this
            # service previously could not see.
            logger.info("google_oauth.token_issued", extra=fields)
        else:
            logger.debug("google_oauth.token_issued", extra=fields)
        return body

    def _oauth_failure(self, exc: GoogleOAuthError) -> GoogleOAuthError:
        """Structured internal log for a token-endpoint failure; returns `exc`
        for the caller to raise. Configuration problems are ERROR (Sendlo must
        act); dead grants and transient failures are WARNING."""
        level = logger.error if isinstance(exc, (GoogleOAuthConfigurationError, GoogleOAuthMalformedResponseError)) else logger.warning
        level(
            "google_oauth.token_error",
            extra={**exc.log_fields(), "url": _redact_url(self._settings.gmb_oauth_token_url)},
        )
        return exc

    async def revoke_token(self, *, token: str) -> None:
        """Best-effort revocation on disconnect — failures are logged by
        `_request`/caller but must never block the local disconnect from
        completing (mirrors instagram-service's `unsubscribe_account_webhooks`
        being best-effort on the disconnect path).
        """
        await self._request(
            "POST",
            self._settings.gmb_oauth_revoke_url,
            data={"token": token},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        """Sendlo V1.1.3 account deletion: revoke a Google OAuth grant and
        CLASSIFY the outcome (unlike best-effort `revoke_token` above):
          - "revoked": Google confirmed (HTTP 200);
          - "already_invalid": Google answered 400 `invalid_token` — the
            token is already revoked/expired and can never be used again,
            which is the end state deletion needs;
          - anything else RAISES ExternalServiceException (the saga step
            fails and is retried).
        Revoking a refresh token also revokes its access tokens (Google
        OAuth). The token travels only in the POST form body; neither it nor
        Google's response body is ever logged."""
        try:
            response = await self._http.post(
                self._settings.gmb_oauth_revoke_url,
                data={"token": token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as exc:
            raise ExternalServiceException("Google token revocation request failed (network error)") from exc
        if response.status_code == 200:
            return "revoked"
        if response.status_code == 400:
            try:
                error = (response.json() or {}).get("error")
            except ValueError:
                error = None
            if error == "invalid_token":
                return "already_invalid"
        raise ExternalServiceException(f"Google token revocation failed (status={response.status_code})")

    async def get_userinfo(self, *, access_token: str) -> dict:
        """The standard OpenID Connect userinfo response: `sub`, `email`,
        `email_verified`, `name`, `picture` (whichever the granted `openid
        email` scopes make available) — used once per connect to identify
        the Google account, the same way instagram-service calls `/me`
        right after its own token exchange.
        """
        return await self._request(
            "GET", self._settings.gmb_userinfo_url, headers=self._auth_headers(access_token)
        )

    # ------------------------------------------------------------------
    # Account / location discovery
    # ------------------------------------------------------------------
    async def list_business_accounts(self, *, access_token: str) -> list[dict]:
        """My Business Account Management API v1 `accounts.list`: every
        Business Profile "account" resource (e.g. "accounts/12345") this
        Google identity can access — distinct from, and a level above,
        individual locations.

        Paginated (verified against Google's current documented contract:
        `pageSize` default AND MAXIMUM is 20 for this specific endpoint,
        unlike `list_locations`'s 100) — a single unpaginated call would
        silently truncate any identity with access to more than 20
        Business Profile accounts (a real gap fixed here; the previous
        implementation ignored `nextPageToken` entirely).
        """
        accounts: list[dict] = []
        page_token: str | None = None
        url = f"{self._settings.gmb_account_management_base_url}/accounts"

        for _ in range(self._settings.account_discovery_max_pages):
            params: dict = {}
            if page_token:
                params["pageToken"] = page_token
            data = await self._request(
                "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
            )
            accounts.extend(data.get("accounts", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return accounts

    async def list_locations(self, *, access_token: str, account_resource: str) -> list[dict]:
        """My Business Business Information API v1: every location under
        `account_resource` (e.g. "accounts/12345"), paginated.

        `readMask` is required by this endpoint — requesting only the
        fields gmb-service actually persists (see `GmbLocation`). Full
        verification-state detection is out of scope for this call (Google
        exposes it more precisely via the Verifications API / the
        location's `metadata`); `location_service.py` treats
        `is_verified` as best-effort/unknown rather than asserting a value
        this client cannot confidently derive.
        """
        locations: list[dict] = []
        page_token: str | None = None
        base_url = f"{self._settings.gmb_business_information_base_url}/{account_resource}/locations"

        for _ in range(self._settings.location_discovery_max_pages):
            params = {"readMask": "name,title,storefrontAddress,metadata"}
            if page_token:
                params["pageToken"] = page_token
            data = await self._request(
                "GET", base_url, params=params, headers=self._auth_headers(access_token), classify_errors=True
            )
            locations.extend(data.get("locations", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return locations

    # ------------------------------------------------------------------
    # GMB-2: single-location profile retrieval (Business Information API v1
    # `locations.get`) — deliberately separate from `list_locations`
    # (`accounts.locations.list`): discovery sweeps every location under an
    # account with a minimal readMask, this fetches ONE already-selected
    # location's fuller profile on demand (at enable-time — see
    # `location_service.py`), so the two calls carry different, independently
    # justified readMasks rather than widening discovery's for every location
    # whether or not the business ever selects it.
    # ------------------------------------------------------------------
    # GMB-10B-1: `serviceItems` added to the SAME profile readMask — no
    # separate Google call for services (verified against Google's current
    # reference docs: `Location.serviceItems`, "Optional. List of services
    # supported by merchants... Duplicated service items will be removed
    # automatically."). Every other field here is unchanged.
    _PROFILE_READ_MASK = (
        "name,title,storefrontAddress,phoneNumbers,websiteUri,categories,regularHours,openInfo,metadata,"
        "serviceItems"
    )

    async def get_location(self, *, access_token: str, location_resource: str) -> dict:
        """`GET {business_information_base_url}/{location_resource}` —
        `location_resource` MUST be the BARE `locations/{locationId}` form
        `locations.get` documents (verified against Google's current
        reference docs — same bare naming `list_locations` already returns
        per-item, distinct from the fully-qualified `accounts/{a}/locations/{l}`
        form this project stores in `GmbLocation.google_location_resource`
        for the legacy v4 Reviews API's benefit). Callers convert; see
        `location_service._bare_location_resource`. This method does not
        know or care where the value came from — it just calls the URL it's
        given, mirroring how `list_locations` doesn't know where
        `account_resource` came from either.

        `readMask` is required by this endpoint (confirmed against Google's
        current docs, same requirement as `list_locations`) — deliberately
        NOT a wildcard: only the fields GMB-2 actually persists (see
        `GmbLocation`'s profile columns).
        """
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}"
        return await self._request(
            "GET",
            url,
            params={"readMask": self._PROFILE_READ_MASK},
            headers=self._auth_headers(access_token),
            classify_errors=True,
        )

    async def get_categories(
        self, *, access_token: str, category_names: list[str], language_code: str = "en"
    ) -> list[dict]:
        """`GET {business_information_base_url}/categories:batchGet` — resolves
        a bounded set of Google category stable ids (e.g.
        `categories/gcid:hair_salon`, taken from the location's OWN
        `categories.primaryCategory.name`/`additionalCategories[].name`,
        already present in the same `locations.get` response `get_location`
        fetches) to `Category` objects, each carrying `serviceTypes[]`
        (`{serviceTypeId, displayName}`). GMB-10B-1 uses this ONLY to
        resolve `structuredServiceItem.serviceTypeId` -> a human-readable
        name at profile-sync time (see `location_service._resolve_service_type_names`).

        `view=FULL` is REQUIRED (confirmed against Google's current
        reference docs) — `BASIC` (the default) omits `serviceTypes`
        entirely, which would defeat the purpose of this call.

        ONE call per location per sync, bounded by that location's own
        (typically 1-10) categories — NEVER one call per service item.
        `names` is a repeated query parameter, so it is passed as a list
        of tuples (a plain dict cannot represent a repeated key).

        Empty input short-circuits to an empty list with NO Google call,
        mirroring the established no-op-on-empty-input convention used
        elsewhere in this project (e.g. review lookups keyed by an empty
        id list).
        """
        if not category_names:
            return []
        params: list[tuple[str, str]] = [("names", name) for name in category_names]
        params.append(("languageCode", language_code))
        params.append(("view", "FULL"))
        url = f"{self._settings.gmb_business_information_base_url}/categories:batchGet"
        data = await self._request(
            "GET",
            url,
            params=params,
            headers=self._auth_headers(access_token),
            classify_errors=True,
        )
        return data.get("categories", [])

    # ------------------------------------------------------------------
    # Reviews (Phase 2, legacy My Business API v4)
    # ------------------------------------------------------------------
    async def list_reviews_page(
        self,
        *,
        access_token: str,
        location_resource: str,
        page_token: str | None = None,
        page_size: int = 50,
    ) -> dict:
        """`GET accounts.locations.reviews.list` — ONE page of reviews for
        `location_resource` (e.g. "accounts/12345/locations/67890").
        Full pagination is `review_sync_service.py`'s job, not this
        client's — it fetches exactly one page per call so the caller can
        apply its own bounded retry/backoff around each individual
        request rather than restarting a whole multi-page walk on a
        transient failure.

        Response shape (verified against Google's current REST reference,
        not an old tutorial): `{"reviews": [...], "averageRating": float,
        "totalReviewCount": int, "nextPageToken": str}` — `nextPageToken`
        is simply absent, not empty-string, when there is no next page.

        Deliberately bypasses the generic `_request` helper (which
        collapses every non-2xx status into one generic
        `ExternalServiceException`, losing the status code) — reviews
        sync needs to react differently to 401 vs. 403 vs. 404 vs. 429 vs.
        5xx, so this does its own status-aware classification, the same
        way instagram-service's `get_user_follow_status` bypasses its
        client's generic `_get` for the same reason.
        """
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/reviews"
        params: dict = {"pageSize": page_size, "orderBy": "updateTime desc"}
        if page_token:
            params["pageToken"] = page_token

        try:
            response = await self._http.get(url, params=params, headers=self._auth_headers(access_token))
        except httpx.HTTPError as exc:
            logger.error("google_api.transport_error", extra={"url": _redact_url(url), "error": _redact_url(str(exc))})
            raise ExternalServiceException(f"Google reviews.list request failed: {_redact_url(str(exc))}") from exc

        if response.status_code == 200:
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                # GMB-3: same malformed-JSON-on-200 protection `_request`
                # already has (see its own comment) — `list_reviews_page`
                # deliberately bypasses `_request` for its own status-aware
                # classification, but that bypass had reimplemented the
                # 200-branch without this guard, so an unparsable 200 body
                # would otherwise propagate as a raw, unclassified
                # `json.JSONDecodeError` instead of a controlled
                # `ExternalServiceException` the caller's retry/error
                # handling already knows how to treat as a transient
                # failure (see `ReviewSyncService._fetch_page_with_retry`).
                logger.error("google_api.malformed_response", extra={"url": _redact_url(url)})
                raise ExternalServiceException(
                    f"Google reviews.list response from {_redact_url(url)} was not valid JSON"
                ) from exc

        self._log_error(url=url, response=response)
        if response.status_code == 401:
            raise GoogleAuthExpiredError("Google rejected the access token for reviews.list (401)")
        if response.status_code == 403:
            raise GooglePermissionDeniedError(
                f"Google denied reviews.list for {location_resource} (403): "
                f"{_safe_google_error_detail(response)}"
            )
        if response.status_code == 404:
            raise GoogleResourceNotFoundError(
                f"Google reviews.list: resource not found (404): {location_resource}"
            )
        if response.status_code == 429:
            retry_after_header = response.headers.get("Retry-After")
            retry_after_seconds = None
            if retry_after_header is not None:
                try:
                    retry_after_seconds = float(retry_after_header)
                except ValueError:
                    retry_after_seconds = None
            raise GoogleRateLimitedError(
                "Google reviews.list rate limited (429)", retry_after_seconds=retry_after_seconds
            )
        raise ExternalServiceException(
            f"Google reviews.list failed ({response.status_code}) for {location_resource}: "
            f"{_safe_google_error_detail(response)}"
        )

    # ------------------------------------------------------------------
    # GMB-5: review reply read + publish (legacy My Business API v4).
    # `update_review_reply` is this codebase's ONLY Google WRITE call for
    # review replies — see `test_gmb_reply_publishing_boundary.py`.
    # ------------------------------------------------------------------
    async def get_review(self, *, access_token: str, review_resource: str) -> dict:
        """`GET {gmb_reviews_base_url}/{review_resource}`
        (`accounts.locations.reviews.get`, verified against Google's
        current reference docs) — the CURRENT state of exactly one review,
        `review_resource` in the SAME fully-qualified
        "accounts/{a}/locations/{l}/reviews/{r}" form already stored as
        `GmbReview.google_review_resource` (see `list_reviews_page`'s
        docstring for why this project stores it fully-qualified — the
        legacy v4 API's `name` path segment is exactly this string, no
        conversion needed, unlike `locations.get`'s bare-form requirement).

        GMB-5 calls this immediately before publishing a reply (to see
        whether Google already has one that must not be silently
        overwritten) and again after a network-level failure of unknown
        outcome (to determine what Google actually did) — see
        `GmbReplyGenerationService.publish`'s module docstring.

        Uses the generic `_request(..., classify_errors=True)` path (unlike
        `list_reviews_page`'s bespoke bypass) — there is no per-status
        behavior here beyond what `_raise_classified` already provides.
        """
        url = f"{self._settings.gmb_reviews_base_url}/{review_resource}"
        return await self._request(
            "GET",
            url,
            headers=self._auth_headers(access_token),
            classify_errors=True,
            not_found_error=GoogleReviewReadNotFoundError,
        )

    async def update_review_reply(self, *, access_token: str, review_resource: str, comment: str) -> dict:
        """`PUT {gmb_reviews_base_url}/{review_resource}/reply`
        (`accounts.locations.reviews.updateReply`, verified against
        Google's current reference docs: "A reply is created if one does
        not exist ... only valid if the specified location is verified" —
        i.e. Google itself performs a blind overwrite with no conflict
        detection of its own, which is exactly why
        `GmbReplyGenerationService.publish` reconciles Google's current
        reply state BEFORE ever calling this). Sends ONLY `comment` — never
        any other field, never anything beyond the owner's own
        `approved_text`. Returns whatever `ReviewReply` object Google
        responds with (comment/updateTime/reviewReplyState/policyViolation
        /reviewReplyUrl — the same shape already parsed out of
        `list_reviews_page`'s embedded `reviewReply`).
        """
        url = f"{self._settings.gmb_reviews_base_url}/{review_resource}/reply"
        return await self._request(
            "PUT",
            url,
            json={"comment": comment},
            headers=self._auth_headers(access_token),
            classify_errors=True,
            not_found_error=GoogleReviewReplyNotFoundError,
        )

    # ------------------------------------------------------------------
    # GMB-6: Local Posts create + get (legacy My Business API v4,
    # `accounts.locations.localPosts`). `create_local_post` is this
    # codebase's ONLY Google WRITE call for Local Posts — see
    # `test_gmb_post_publishing_boundary.py`. Publishing never matches a post
    # by content (explicitly forbidden — see `GmbPostPublishingService`'s own
    # module docstring): a persisted `google_post_resource_id` plus
    # `get_local_post` is its only reconciliation primitive. (GMB-12I-1's
    # read-only `list_local_posts`, below, is reachable only from the
    # owner-triggered PUBLISH_UNKNOWN verification — boundary-tested.)
    # ------------------------------------------------------------------
    async def create_local_post(self, *, access_token: str, location_resource: str, post: dict) -> dict:
        """`POST {gmb_reviews_base_url}/{location_resource}/localPosts`
        (`accounts.locations.localPosts.create`, verified against
        Google's current reference docs) — `location_resource` in the
        SAME fully-qualified "accounts/{a}/locations/{l}" form already
        stored as `GmbLocation.google_location_resource`. `post` is the
        exact, complete `LocalPost` request body the caller has already
        built from approved content — this method neither inspects nor
        modifies it. Returns the created `LocalPost` resource, including
        its Google-assigned `name` (the fully-qualified
        "accounts/{a}/locations/{l}/localPosts/{p}" resource id) and
        `state` (LIVE/REJECTED/PROCESSING/etc.) — see
        `GmbPostPublishingService.publish` for how those are interpreted.
        """
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/localPosts"
        return await self._request(
            "POST",
            url,
            json=post,
            headers=self._auth_headers(access_token),
            classify_errors=True,
            # GMB-10E: a 400/422 (e.g. rejected `media[].sourceUrl`) is a
            # DEFINITIVE rejection — typed so the publisher never treats it
            # as an ambiguous outcome.
            classify_invalid_request=True,
        )

    async def get_local_post(self, *, access_token: str, post_resource: str) -> dict:
        """`GET {gmb_reviews_base_url}/{post_resource}`
        (`accounts.locations.localPosts.get`) — `post_resource` is the
        fully-qualified "accounts/{a}/locations/{l}/localPosts/{p}" id a
        prior `create_local_post` call returned. GMB-6 uses this to
        reconcile a publish attempt whose outcome was left ambiguous by a
        network/timeout failure, and to verify a `PUBLISH_FAILED` retry's
        previously-persisted post resource still matches the approved
        content before deciding whether a fresh create is needed.
        """
        url = f"{self._settings.gmb_reviews_base_url}/{post_resource}"
        return await self._request(
            "GET", url, headers=self._auth_headers(access_token), classify_errors=True
        )

    # ------------------------------------------------------------------
    # GMB-12H-1: in-place update + delete of an ALREADY-CREATED Local Post,
    # addressed ONLY by the exact resource id a prior `create_local_post`
    # returned. Neither ever creates a resource or searches for one.
    # ------------------------------------------------------------------
    async def patch_local_post(
        self, *, access_token: str, post_resource: str, fields: dict, update_mask: list[str]
    ) -> dict:
        """`PATCH {gmb_reviews_base_url}/{post_resource}?updateMask=...`
        (`accounts.locations.localPosts.patch`). `update_mask` names exactly
        the top-level LocalPost fields being changed (here only `summary`
        and/or `callToAction`); a masked field absent from `fields` is
        cleared by Google (how a structured CTA is removed). `media` is never
        in the mask, so the post's existing photo is left untouched. Returns
        the updated `LocalPost`. Errors are classified exactly like
        `create_local_post` (a 400/422 is a definitive rejection)."""
        if not update_mask:
            raise ValueError("update_mask must name at least one field")
        url = f"{self._settings.gmb_reviews_base_url}/{post_resource}"
        return await self._request(
            "PATCH",
            url,
            params={"updateMask": ",".join(update_mask)},
            json=fields,
            headers=self._auth_headers(access_token),
            classify_errors=True,
            classify_invalid_request=True,
        )

    async def delete_local_post(self, *, access_token: str, post_resource: str) -> None:
        """`DELETE {gmb_reviews_base_url}/{post_resource}`
        (`accounts.locations.localPosts.delete`; an empty body on success).
        A 404 raises `GoogleResourceNotFoundError` like every other call —
        the publishing service, not this client, decides that "already
        gone" counts as a completed delete."""
        url = f"{self._settings.gmb_reviews_base_url}/{post_resource}"
        await self._request("DELETE", url, headers=self._auth_headers(access_token), classify_errors=True)

    # ------------------------------------------------------------------
    # GMB-12I-1: READ-ONLY listing of a location's Local Posts. The ONLY
    # caller is the explicit owner-triggered PUBLISH_UNKNOWN verification
    # (`gmb_post_publication_verification.py`) — never publish, never
    # reconciliation of a known id, never a create fallback (boundary-tested).
    # ------------------------------------------------------------------
    _LIST_FIELDS = ("name", "summary", "createTime", "state", "topicType", "callToAction", "media")

    async def list_local_posts(
        self, *, access_token: str, location_resource: str, page_size: int, page_token: str | None = None
    ) -> tuple[list[dict], str | None]:
        """`GET {gmb_reviews_base_url}/{location_resource}/localPosts`
        (`accounts.locations.localPosts.list`) — ONE page. Returns only the
        fields verification needs, plus the next page token (or `None`). An
        empty location returns `{}` (verified live: no `localPosts` key and no
        `nextPageToken`). Errors are classified like `get_local_post`."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/localPosts"
        params: dict[str, str | int] = {"pageSize": page_size}
        if page_token:
            params["pageToken"] = page_token
        body = await self._request(
            "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
        )
        if not isinstance(body, dict):
            return [], None
        posts = body.get("localPosts") or []
        trimmed = [{k: p.get(k) for k in self._LIST_FIELDS if k in p} for p in posts if isinstance(p, dict)]
        return trimmed, body.get("nextPageToken") or None

    # ------------------------------------------------------------------
    # GMB-AUDIT-1: READ-ONLY calls used only by the audit collector
    # (`app/services/audit/collector.py`, boundary-tested). None of them
    # writes, and none is used by sync, publishing or verification — those
    # keep their own narrower calls unchanged.
    # ------------------------------------------------------------------
    # The widest `Location` readMask the audit evaluates. Deliberately separate
    # from `_PROFILE_READ_MASK` so the enable-time/refresh profile sync (and the
    # Content it persists) does not change.
    _AUDIT_READ_MASK = (
        "name,languageCode,title,phoneNumbers,categories,storefrontAddress,websiteUri,regularHours,"
        "specialHours,serviceArea,labels,openInfo,metadata,profile,moreHours,serviceItems"
    )

    async def get_location_for_audit(self, *, access_token: str, location_resource: str) -> dict:
        """`locations.get` with `_AUDIT_READ_MASK`; `location_resource` is the
        BARE `locations/{id}` form (same rule as `get_location`)."""
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}"
        return await self._request(
            "GET",
            url,
            params={"readMask": self._AUDIT_READ_MASK},
            headers=self._auth_headers(access_token),
            classify_errors=True,
        )

    # ------------------------------------------------------------------
    # GMB-AUTOFIX-P2: the ONLY Google profile write — the business description.
    # Used solely by the fix worker (`app/services/fix/executor.py`, boundary-tested). There is deliberately no
    # generic "patch these fields" method: the update mask is a constant, so no caller can change the name,
    # categories, address, hours, open status or any other field through this client.
    # ------------------------------------------------------------------
    DESCRIPTION_UPDATE_MASK = "profile.description"
    # What fix proposals and the worker's precondition/read-back need: the description itself, plus the grounding
    # facts a proposal may mention (name, categories, locality, service area, language) and `metadata` for
    # `hasPendingEdits`. Read-only; separate from the sync/audit masks so neither changes.
    _FIX_READ_MASK = "name,title,languageCode,categories,storefrontAddress,serviceArea,profile,metadata"

    async def get_location_profile(self, *, access_token: str, location_resource: str) -> dict:
        """`locations.get` with `_FIX_READ_MASK`; `location_resource` is the BARE `locations/{id}` form."""
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}"
        return await self._request(
            "GET",
            url,
            params={"readMask": self._FIX_READ_MASK},
            headers=self._auth_headers(access_token),
            classify_errors=True,
        )

    async def patch_location_description(
        self, *, access_token: str, location_resource: str, description: str, validate_only: bool
    ) -> dict:
        """`PATCH {business_information_base_url}/{locations/id}?updateMask=profile.description[&validateOnly=true]`
        (`locations.patch`, scope `business.manage`) with body `{"profile": {"description": ...}}`.

        `location_resource` must be the BARE `locations/{id}` form (a fully-qualified `accounts/…/locations/…`
        value is refused, so a caller can't silently address the wrong API). `validate_only=True` asks Google to
        validate without updating (an empty response means no errors). A 400/422 is a DEFINITIVE rejection
        (`GoogleInvalidRequestError` with Google's field paths); 401/403/404/429 raise their classified types;
        a 5xx, timeout or transport error raises a plain `ExternalServiceException`, which the caller must treat
        as AMBIGUOUS for the real PATCH (Google may have applied it)."""
        if not re.fullmatch(r"locations/[^/?#\s]+", location_resource or ""):
            raise ValueError("location_resource must be the bare 'locations/{id}' form")
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}"
        params = {"updateMask": self.DESCRIPTION_UPDATE_MASK}
        if validate_only:
            params["validateOnly"] = "true"
        return await self._request(
            "PATCH",
            url,
            params=params,
            json={"profile": {"description": description}},
            headers=self._auth_headers(access_token),
            classify_errors=True,
            classify_invalid_request=True,
        )

    # ------------------------------------------------------------------
    # GMB-AUTOFIX-P3.1: services (`serviceItems`) — read and write, for the fix worker only.
    #
    # Google's reference (`locations.patch`) does not say how a repeated field is updated; Sendlo treats an
    # `updateMask=serviceItems` PATCH as REPLACING THE WHOLE LIST (the approved readiness assessment), so the only
    # safe body is the complete current list plus owner-approved additions, built by the fix layer from a fresh
    # read (P3.2). This client therefore:
    #   * writes only `serviceItems` (constant mask; no generic field patch);
    #   * refuses an EMPTY list outright — sending one would wipe every service on the profile;
    #   * sends the items exactly as given (no reordering, normalising or dropping of unknown fields).
    # ------------------------------------------------------------------
    SERVICE_ITEMS_UPDATE_MASK = "serviceItems"
    # The services list itself, `metadata` (`canModifyServiceList`, `hasPendingEdits`), the categories (a
    # structured item's serviceTypeId and a free-form item's category must match them) and the language.
    _SERVICES_FIX_READ_MASK = "name,languageCode,categories,serviceItems,metadata"

    async def get_location_services(self, *, access_token: str, location_resource: str) -> dict:
        """`locations.get` with `_SERVICES_FIX_READ_MASK`; `location_resource` must be the BARE `locations/{id}`
        form. Read-only. An absent `serviceItems` key means the profile lists no services."""
        if not re.fullmatch(r"locations/[^/?#\s]+", location_resource or ""):
            raise ValueError("location_resource must be the bare 'locations/{id}' form")
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}"
        return await self._request(
            "GET",
            url,
            params={"readMask": self._SERVICES_FIX_READ_MASK},
            headers=self._auth_headers(access_token),
            classify_errors=True,
        )

    async def patch_location_service_items(
        self, *, access_token: str, location_resource: str, service_items: list[dict], validate_only: bool
    ) -> dict:
        """`PATCH {business_information_base_url}/{locations/id}?updateMask=serviceItems[&validateOnly=true]`
        (`locations.patch`, scope `business.manage`) with body `{"serviceItems": [...]}` — the COMPLETE list.

        Same error contract as `patch_location_description`: a 400/422 is a DEFINITIVE rejection
        (`GoogleInvalidRequestError`); 401/403/404/429 raise their classified types; a 5xx, timeout or transport
        error raises a plain `ExternalServiceException`, which the caller must treat as AMBIGUOUS for the real
        PATCH (Google may have replaced the list). `validate_only=True` asks Google to validate without updating.

        Refuses (ValueError, nothing sent): a non-bare resource, a non-list, an EMPTY list, or any item that is not
        a JSON object."""
        if not re.fullmatch(r"locations/[^/?#\s]+", location_resource or ""):
            raise ValueError("location_resource must be the bare 'locations/{id}' form")
        if not isinstance(service_items, list) or not service_items:
            raise ValueError("service_items must be a non-empty list (an empty list would remove every service)")
        if not all(isinstance(item, dict) for item in service_items):
            raise ValueError("every service item must be an object")
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}"
        params = {"updateMask": self.SERVICE_ITEMS_UPDATE_MASK}
        if validate_only:
            params["validateOnly"] = "true"
        return await self._request(
            "PATCH",
            url,
            params=params,
            json={"serviceItems": service_items},
            headers=self._auth_headers(access_token),
            classify_errors=True,
            classify_invalid_request=True,
        )

    async def get_google_updated(self, *, access_token: str, location_resource: str) -> dict:
        """`GET {bare}:getGoogleUpdated` -> `{location, diffMask, pendingMask}`:
        `diffMask` names fields where what Google serves differs from the
        owner's values (needs the owner's review); `pendingMask` names owner
        edits still being processed."""
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}:getGoogleUpdated"
        return await self._request(
            "GET",
            url,
            params={"readMask": "name,title,phoneNumbers,categories,storefrontAddress,websiteUri,regularHours,profile"},
            headers=self._auth_headers(access_token),
            classify_errors=True,
        )

    async def get_location_attributes(self, *, access_token: str, location_resource: str) -> dict:
        """`GET {bare}/attributes` (`locations.getAttributes`) -> the attributes
        SET on this location: `{name, attributes: [{name, valueType, values,
        repeatedEnumValue, uriValues}]}`."""
        url = f"{self._settings.gmb_business_information_base_url}/{location_resource}/attributes"
        return await self._request("GET", url, headers=self._auth_headers(access_token), classify_errors=True)

    async def list_available_attributes(
        self, *, access_token: str, location_resource: str, max_pages: int = 5
    ) -> list[dict]:
        """`GET /attributes?parent={bare}` (`attributes.list`) -> metadata of
        every attribute AVAILABLE to this location's category/region. With
        `parent` set, `categoryName`/`regionCode`/`languageCode`/`showAll` must
        not be sent (Google's documented contract)."""
        url = f"{self._settings.gmb_business_information_base_url}/attributes"
        items: list[dict] = []
        page_token: str | None = None
        for _ in range(max_pages):
            params: dict = {"parent": location_resource, "pageSize": 200}
            if page_token:
                params["pageToken"] = page_token
            data = await self._request(
                "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
            )
            items.extend(data.get("attributeMetadata") or [])
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return items

    _AUDIT_POST_FIELDS = (
        "name", "summary", "createTime", "updateTime", "state", "topicType",
        "callToAction", "media", "event", "offer",
    )

    async def list_local_posts_for_audit(
        self, *, access_token: str, location_resource: str, page_size: int = 100, page_token: str | None = None
    ) -> tuple[list[dict], str | None]:
        """ONE page of `accounts.locations.localPosts.list` (fully-qualified
        location resource), every post on the profile — including posts not
        made through Sendlo. Separate from `list_local_posts` (which stays
        reachable only from PUBLISH_UNKNOWN verification) because the audit
        needs `updateTime`/`event`/`offer` too."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/localPosts"
        params: dict[str, str | int] = {"pageSize": page_size}
        if page_token:
            params["pageToken"] = page_token
        body = await self._request(
            "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
        )
        if not isinstance(body, dict):
            return [], None
        posts = body.get("localPosts") or []
        trimmed = [{k: p.get(k) for k in self._AUDIT_POST_FIELDS if k in p} for p in posts if isinstance(p, dict)]
        return trimmed, body.get("nextPageToken") or None

    async def list_media_page(
        self, *, access_token: str, location_resource: str, page_size: int = 100, page_token: str | None = None
    ) -> dict:
        """ONE page of `accounts.locations.media.list` (owner media):
        `{mediaItems: [...], totalMediaItemCount, nextPageToken}`."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/media"
        params: dict[str, str | int] = {"pageSize": page_size}
        if page_token:
            params["pageToken"] = page_token
        return await self._request(
            "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
        )

    async def get_customer_media_count(self, *, access_token: str, location_resource: str) -> int | None:
        """`accounts.locations.media.customers.list` with a 1-item page — only
        `totalMediaItemCount` is used (customer media is never stored)."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/media/customers"
        data = await self._request(
            "GET", url, params={"pageSize": 1}, headers=self._auth_headers(access_token), classify_errors=True
        )
        total = data.get("totalMediaItemCount") if isinstance(data, dict) else None
        return int(total) if isinstance(total, (int, str)) and str(total).isdigit() else None

    # ------------------------------------------------------------------
    # GMB-PHOTOS-1: owner business photos -> the location's Google media,
    # uploaded from BYTES (Google: "There's only support to upload media from
    # bytes for locations"), so no public URL is ever involved:
    #   1. `media:startUpload`            -> MediaItemDataRef {resourceName}
    #   2. POST {upload base}/{resourceName}?upload_type=media  (the bytes)
    #   3. `media.create` {mediaFormat: PHOTO, locationAssociation, dataRef}
    # Only `app/services/location_photo_service.py` calls these (boundary-tested).
    # Steps 1-2 create nothing visible; only step 3 creates a media item, and it
    # has no idempotency key — see `GmbLocationPhotoStatus.UNKNOWN`.
    # ------------------------------------------------------------------
    _PHOTO_MEDIA_FIELDS = ("name", "mediaFormat", "createTime", "locationAssociation")

    async def start_media_upload(self, *, access_token: str, location_resource: str) -> str:
        """`POST {gmb_reviews_base_url}/{accounts/a/locations/l}/media:startUpload`
        (empty body) -> the `MediaItemDataRef.resourceName` to upload bytes to."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/media:startUpload"
        body = await self._request("POST", url, headers=self._auth_headers(access_token), classify_errors=True)
        name = body.get("resourceName") if isinstance(body, dict) else None
        if not isinstance(name, str) or not name or len(name) > 1024 or any(c in name for c in "?#\\ \t\r\n"):
            raise ExternalServiceException("Google media:startUpload returned no usable resourceName")
        return name

    async def upload_media_bytes(
        self, *, access_token: str, upload_resource: str, data: bytes, content_type: str
    ) -> None:
        """`POST {gmb_media_upload_base_url}/{resourceName}?upload_type=media` with the
        raw bytes as the body (Google's documented byte-upload step)."""
        url = f"{self._settings.gmb_media_upload_base_url}/{quote(upload_resource, safe='/')}"
        await self._request(
            "POST",
            url,
            params={"upload_type": "media"},
            content=data,
            headers={**self._auth_headers(access_token), "Content-Type": content_type},
            timeout=self._settings.gmb_media_upload_timeout_seconds,
            classify_errors=True,
            classify_invalid_request=True,
        )

    async def create_location_media(
        self, *, access_token: str, location_resource: str, upload_resource: str, category: str
    ) -> dict:
        """`media.create` from the uploaded bytes. Returns the created `MediaItem`
        (its `name` is "accounts/{a}/locations/{l}/media/{m}"). A 400/422 is a
        DEFINITIVE rejection (`GoogleInvalidRequestError`): nothing was created."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/media"
        return await self._request(
            "POST",
            url,
            json={
                "mediaFormat": "PHOTO",
                "locationAssociation": {"category": category},
                "dataRef": {"resourceName": upload_resource},
            },
            headers=self._auth_headers(access_token),
            classify_errors=True,
            classify_invalid_request=True,
        )

    async def delete_location_media(self, *, access_token: str, media_name: str) -> None:
        """`DELETE {gmb_reviews_base_url}/{accounts/a/locations/l/media/m}`. A 404
        raises `GoogleResourceNotFoundError`; the caller decides that counts as gone."""
        url = f"{self._settings.gmb_reviews_base_url}/{media_name}"
        await self._request("DELETE", url, headers=self._auth_headers(access_token), classify_errors=True)

    async def get_location_media(self, *, access_token: str, media_name: str) -> dict:
        """`GET {gmb_reviews_base_url}/{accounts/a/locations/l/media/m}` (`media.get`) —
        the per-item confirmation photo sync needs before treating a photo as gone. A 404
        raises `GoogleResourceNotFoundError`; every other failure raises its classified
        type. Returns only the identifying fields (an unexpected body yields `{}`, which
        the caller treats as inconclusive)."""
        url = f"{self._settings.gmb_reviews_base_url}/{media_name}"
        body = await self._request("GET", url, headers=self._auth_headers(access_token), classify_errors=True)
        if not isinstance(body, dict):
            return {}
        return {k: body.get(k) for k in self._PHOTO_MEDIA_FIELDS if k in body}

    async def list_location_media_page(
        self, *, access_token: str, location_resource: str, page_size: int = 100, page_token: str | None = None
    ) -> tuple[list[dict], str | None]:
        """ONE page of `accounts.locations.media.list` for photo sync — only the
        identifying fields (never `googleUrl`/`thumbnailUrl`/insights). Separate from
        the audit-only `list_media_page` (boundary-tested to stay audit-only)."""
        url = f"{self._settings.gmb_reviews_base_url}/{location_resource}/media"
        params: dict[str, str | int] = {"pageSize": page_size}
        if page_token:
            params["pageToken"] = page_token
        body = await self._request(
            "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
        )
        if not isinstance(body, dict):
            return [], None
        items = body.get("mediaItems") or []
        trimmed = [
            {k: m.get(k) for k in self._PHOTO_MEDIA_FIELDS if k in m} for m in items if isinstance(m, dict)
        ]
        return trimmed, body.get("nextPageToken") or None

    async def fetch_daily_metrics(
        self, *, access_token: str, location_resource: str, metrics: list[str], start, end
    ) -> dict:
        """Performance API `locations.fetchMultiDailyMetricsTimeSeries` (bare
        `locations/{id}`), inclusive `start`/`end` dates. Requires the Business
        Profile Performance API to be ENABLED in the Cloud project."""
        url = f"{self._settings.gmb_performance_base_url}/{location_resource}:fetchMultiDailyMetricsTimeSeries"
        params: list[tuple[str, str | int]] = [("dailyMetrics", m) for m in metrics]
        params += [
            ("dailyRange.start_date.year", start.year),
            ("dailyRange.start_date.month", start.month),
            ("dailyRange.start_date.day", start.day),
            ("dailyRange.end_date.year", end.year),
            ("dailyRange.end_date.month", end.month),
            ("dailyRange.end_date.day", end.day),
        ]
        return await self._request(
            "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
        )

    async def list_search_keywords_monthly(
        self, *, access_token: str, location_resource: str, start, end, page_token: str | None = None
    ) -> dict:
        """Performance API `locations.searchkeywords.impressions.monthly.list`:
        `{searchKeywordsCounts: [{searchKeyword, insightsValue: {value|threshold}}],
        nextPageToken}` for the inclusive month range."""
        url = f"{self._settings.gmb_performance_base_url}/{location_resource}/searchkeywords/impressions/monthly"
        params: dict[str, str | int] = {
            "monthlyRange.start_month.year": start.year,
            "monthlyRange.start_month.month": start.month,
            "monthlyRange.end_month.year": end.year,
            "monthlyRange.end_month.month": end.month,
            "pageSize": 100,
        }
        if page_token:
            params["pageToken"] = page_token
        return await self._request(
            "GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True
        )

    # ---------------------------------------------------------- GMB-AUDIT-2
    # Read-only GETs only. The Verifications and Place Actions APIs also have
    # write methods (verify, complete, placeActionLinks create/patch/delete) —
    # deliberately not implemented here; the audit never changes Google state.

    async def get_voice_of_merchant_state(self, *, access_token: str, location_resource: str) -> dict:
        """Verifications API `locations.getVoiceOfMerchantState` (bare
        `locations/{id}`): `{hasVoiceOfMerchant, hasBusinessAuthority}` plus at
        most one of `waitForVoiceOfMerchant` / `verify{hasPendingVerification}` /
        `resolveOwnershipConflict` / `complyWithGuidelines{recommendationReason}`.
        Proto3 JSON omits false booleans."""
        url = f"{self._settings.gmb_verifications_base_url}/{location_resource}/VoiceOfMerchantState"
        return await self._request("GET", url, headers=self._auth_headers(access_token), classify_errors=True)

    async def list_verifications(self, *, access_token: str, location_resource: str, page_token: str | None = None) -> dict:
        """Verifications API `locations.verifications.list`: `{verifications:
        [{name, method, state, createTime, announcement?}], nextPageToken}`,
        ordered by create time. Page size max 100."""
        url = f"{self._settings.gmb_verifications_base_url}/{location_resource}/verifications"
        params: dict[str, str | int] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        return await self._request("GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True)

    async def list_place_action_links(self, *, access_token: str, location_resource: str, page_token: str | None = None) -> dict:
        """Place Actions API `locations.placeActionLinks.list`: `{placeActionLinks:
        [{name, providerType, isEditable, uri, placeActionType, isPreferred,
        createTime, updateTime}], nextPageToken}` (false booleans omitted)."""
        url = f"{self._settings.gmb_place_actions_base_url}/{location_resource}/placeActionLinks"
        params: dict[str, str | int] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        return await self._request("GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True)

    async def list_place_action_types_for_location(
        self, *, access_token: str, location_resource: str, page_token: str | None = None
    ) -> dict:
        """Place Actions API `placeActionTypeMetadata.list` filtered to ONE
        location: the action types Google supports for it (e.g. APPOINTMENT).
        `{placeActionTypeMetadata: [{placeActionType, displayName}], nextPageToken}`."""
        url = f"{self._settings.gmb_place_actions_base_url}/placeActionTypeMetadata"
        params: dict[str, str | int] = {"filter": f"location={location_resource}", "pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        return await self._request("GET", url, params=params, headers=self._auth_headers(access_token), classify_errors=True)
