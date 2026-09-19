"""Business logic for discovering and enabling Google Business Profile
locations under a connected `GmbAccount`.
"""

import uuid
from datetime import datetime, timedelta, timezone

from app.core.config import Settings
from app.models.enums import GmbProfileSyncStatus
from app.models.gmb_account import GmbAccount
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.google_client import (
    GoogleAuthExpiredError,
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleResourceNotFoundError,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.location_service")


def _bare_location_resource(qualified_resource: str) -> str:
    """GMB-2: the inverse of `_qualified_location_resource` — Google's
    `locations.get` (Business Information API v1) needs the resource
    `name` in the BARE `locations/{locationId}` form (verified against
    Google's current reference docs: `GET {base}/{name=locations/*}`),
    while `GmbLocation.google_location_resource` is deliberately always
    stored fully-qualified (`accounts/{a}/locations/{l}`) for the legacy
    v4 Reviews API's benefit (see `_qualified_location_resource`'s own
    docstring). This does NOT change what's stored — it only derives the
    URL shape `locations.get` needs, at the point of calling it.
    """
    marker = "locations/"
    idx = qualified_resource.rfind(marker)
    if idx == -1:
        # Already bare, or some unexpected shape — pass through as-is
        # rather than guessing; `get_location` will surface whatever
        # Google says about it (typically a 404).
        return qualified_resource
    return qualified_resource[idx:]


def _qualified_location_resource(*, account_resource: str, raw_name: str) -> str:
    """GMB-1: Google's Business Information API v1 documents a Location's
    own `name` field as the BARE `locations/{locationId}` (no account
    prefix) — confirmed against Google's current reference docs, not the
    legacy My Business API v4's combined `accounts/{a}/locations/{l}`
    naming this project's `GmbLocation.google_location_resource` docstring
    and test fixtures assume. That prefixed form is NOT cosmetic: Phase
    2's `review_sync_service.py` passes `google_location_resource`
    directly into `list_reviews_page`, which needs the full
    `accounts/{a}/locations/{l}` path because it calls the legacy v4 API.
    Storing the bare form here would silently break that later, unrelated
    code path. Defensive either way: if Google ever already returns the
    fully-qualified form (e.g. a future API revision), this does not
    double-prefix it.
    """
    if raw_name.startswith("accounts/"):
        return raw_name
    return f"{account_resource}/{raw_name}"


def _format_address(storefront_address: dict | None) -> str | None:
    """Best-effort single-line rendering of Google's structured
    `PostalAddress` shape — good enough for display; not used for anything
    address-parsing-sensitive.
    """
    if not storefront_address:
        return None
    lines = storefront_address.get("addressLines") or []
    parts = [
        *lines,
        storefront_address.get("locality"),
        storefront_address.get("administrativeArea"),
        storefront_address.get("postalCode"),
        storefront_address.get("regionCode"),
    ]
    return ", ".join(p for p in parts if p) or None


def _primary_phone(phone_numbers: dict | None) -> str | None:
    """GMB-2: `phoneNumbers.primaryPhone` (Google's `PhoneNumbers` object,
    verified against Google's current reference docs) — preserved exactly
    as Google returns it, never reformatted/invented.
    `additionalPhones` is deliberately not persisted (smallest correct
    design — see `GmbLocation.phone_number`'s own comment)."""
    if not phone_numbers:
        return None
    return phone_numbers.get("primaryPhone")


def _primary_category_name(categories: dict | None) -> str | None:
    """GMB-2: `categories.primaryCategory.displayName` — the human-
    readable name, not Google's internal stable `name` id (Sendlo has no
    current need for the id; see the model comment)."""
    if not categories:
        return None
    primary = categories.get("primaryCategory")
    if not isinstance(primary, dict):
        return None
    return primary.get("displayName")


def _business_status(open_info: dict | None) -> str | None:
    """GMB-2: `openInfo.status` verbatim (e.g. "OPEN", "CLOSED_PERMANENTLY",
    "CLOSED_TEMPORARILY", "OPEN_FOR_BUSINESS_UNSPECIFIED") — never
    reinterpreted, never defaulted to a "closed" value when Google simply
    didn't report one (a missing status is UNKNOWN, not CLOSED)."""
    if not open_info:
        return None
    return open_info.get("status")


def _place_id(metadata: dict | None) -> str | None:
    """GMB-2: `metadata.placeId` — only when Google actually returns one."""
    if not metadata:
        return None
    return metadata.get("placeId")


class LocationService:
    def __init__(
        self,
        *,
        settings: Settings,
        gmb_account_repo: GmbAccountRepository,
        gmb_location_repo: GmbLocationRepository,
        google_client: GoogleBusinessProfileClient,
        oauth_service: GmbOAuthService,
    ) -> None:
        self._settings = settings
        self._accounts = gmb_account_repo
        self._locations = gmb_location_repo
        self._google = google_client
        self._oauth = oauth_service

    def _new_content_expiry(self, from_time: datetime) -> datetime:
        """GMB-2 compliance fix: every successful fetch of Business
        Profile API Content gets a brand-new expiry
        `from_time + gmb_profile_content_retention_days` (default/max 30,
        per the locked policy decision — see `GmbLocation`'s module
        docstring). Centralized here so discovery and profile-sync always
        compute it identically."""
        return from_time + timedelta(days=self._settings.gmb_profile_content_retention_days)

    async def discover_locations(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> list[GmbLocation]:
        """Calls Google live, upserts every discovered location as
        `enabled=false`, and returns the full current set for this account
        (previously-discovered locations included) — safe to call
        repeatedly, e.g. to refresh `display_name`/`address` for locations
        already connected. Also applies read-time Content-expiry to every
        returned row (see `GmbLocationRepository._apply_content_expiry`) —
        a caller must never see expired Google data presented as current.
        """
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Google account not found")

        access_token = await self._oauth.get_valid_access_token(account)
        business_accounts = await self._google.list_business_accounts(access_token=access_token)

        synced_at = datetime.now(timezone.utc)
        content_expires_at = self._new_content_expiry(synced_at)
        for business_account in business_accounts:
            account_resource = business_account.get("name")
            if not account_resource:
                continue
            # GMB-1: one specific Business Profile account being
            # inaccessible/gone must not abort discovery of the user's
            # OTHER accessible accounts — isolated per-account, logged,
            # and skipped. Deliberately NOT caught here:
            # GoogleAuthExpiredError (the access token itself is bad —
            # every remaining account would fail identically, so raising
            # immediately is correct) and GoogleRateLimitedError (a
            # project/quota-level condition, not specific to this one
            # account) — both propagate to the caller as before.
            try:
                raw_locations = await self._google.list_locations(
                    access_token=access_token, account_resource=account_resource
                )
            except GooglePermissionDeniedError:
                logger.warning(
                    "location_service.account_inaccessible",
                    extra={"gmb_account_id": str(account.id)},
                )
                continue
            except GoogleResourceNotFoundError:
                logger.warning(
                    "location_service.account_not_found",
                    extra={"gmb_account_id": str(account.id)},
                )
                continue
            for raw_location in raw_locations:
                raw_name = raw_location.get("name")
                if not raw_name:
                    continue
                location_resource = _qualified_location_resource(
                    account_resource=account_resource, raw_name=raw_name
                )
                metadata = raw_location.get("metadata") or {}
                await self._locations.upsert(
                    gmb_account_id=account.id,
                    google_account_resource=account_resource,
                    google_location_resource=location_resource,
                    display_name=raw_location.get("title"),
                    address=_format_address(raw_location.get("storefrontAddress")),
                    # Best-effort only — `metadata.hasVoiceOfMerchant`, when
                    # present, is Google's closest documented signal that a
                    # location is fully verified/eligible to act on. Absent
                    # -> leave verification state as previously stored
                    # (None on first discovery), never asserted True/False
                    # from a missing field.
                    is_verified=metadata.get("hasVoiceOfMerchant"),
                    synced_at=synced_at,
                    content_expires_at=content_expires_at,
                )

        return await self._locations.list_for_account(account.id, now=datetime.now(timezone.utc))

    async def enable_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        """GMB-2: enabling a location is also its initial-profile-sync
        trigger — "location selected/connected -> initial profile sync ->
        location becomes fully usable". The enable itself always succeeds
        once ownership is confirmed; a profile-sync failure is recorded on
        the row (`profile_sync_status`/`profile_sync_error`) but never
        raised from here and never prevents the location from becoming
        enabled — a transient Google failure must not block the business
        owner's selection action (see `_sync_profile`'s own docstring).
        """
        location = await self._locations.get_owned_by_user(
            location_id=location_id, user_id=user_id, now=datetime.now(timezone.utc)
        )
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        await self._locations.set_enabled(location, enabled=True)
        await self._sync_profile(location)
        return location

    async def disable_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        location = await self._locations.get_owned_by_user(
            location_id=location_id, user_id=user_id, now=datetime.now(timezone.utc)
        )
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        await self._locations.set_enabled(location, enabled=False)
        return location

    async def _sync_profile(self, location: GmbLocation) -> None:
        """GMB-2: one `locations.get` call to refresh `location`'s Google
        profile fields. Idempotent (safe to call repeatedly — each call
        simply re-fetches and overwrites with the latest Google state, no
        duplicate rows of any kind) and non-raising (every failure path
        is recorded on the row and swallowed here, never propagated to
        `enable_location`'s caller) — see `GmbLocationRepository
        .save_profile_sync_success`/`save_profile_sync_failure` for the
        anti-regression guard against a slow/racing request overwriting a
        newer result.

        401 (`GoogleAuthExpiredError`): one forced-refresh-and-retry,
        mirroring `review_sync_service.py`'s exact established pattern
        (reuses `GmbOAuthService.force_refresh_access_token` — no second
        token-refresh implementation). A second 401 (or the refresh
        itself failing) is recorded as a failure like any other.

        403/404/429/5xx/malformed: recorded as a failure with a sanitized
        message (the classified exceptions' own `str()`, which already
        never contains a token, an Authorization header, or a raw Google
        response body — see `google_client._raise_classified`/
        `_safe_google_error_detail`). A 404 here means this ONE location
        is currently inaccessible — it does NOT disconnect the account or
        disable the location; the business owner can see the failure and
        decide to reconnect/disconnect intentionally.
        """
        attempted_at = datetime.now(timezone.utc)

        # GMB-2 compliance fix: a location whose Business Profile API
        # Content has already expired has no `google_location_resource`
        # to call `locations.get` with (see `GmbLocation`'s module
        # docstring — the identifiers are Content too, cleared at expiry
        # alongside the profile fields). There is nothing safe to fetch
        # until the business owner re-runs discovery — do not guess, do
        # not raise; just leave the row's already-accurate `EXPIRED`
        # status alone.
        if location.google_location_resource is None:
            logger.info(
                "location_service.profile_sync_skipped_expired_identifier",
                extra={"gmb_location_id": str(location.id)},
            )
            return

        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None:
            # Should not happen (the FK guarantees a row), but a sync
            # helper must never raise into `enable_location` regardless.
            await self._locations.save_profile_sync_failure(
                location, error="Connected Google account not found", attempted_at=attempted_at
            )
            return

        try:
            access_token = await self._oauth.get_valid_access_token(account)
            raw = await self._fetch_profile_with_retry(account, access_token, location)
        except ExternalServiceException as exc:
            logger.warning(
                "location_service.profile_sync_failed",
                extra={"gmb_location_id": str(location.id), "error_type": type(exc).__name__},
            )
            await self._locations.save_profile_sync_failure(location, error=str(exc), attempted_at=attempted_at)
            return

        await self._locations.save_profile_sync_success(
            location,
            display_name=raw.get("title") or location.display_name,
            address=_format_address(raw.get("storefrontAddress")) or location.address,
            phone_number=_primary_phone(raw.get("phoneNumbers")),
            website_uri=raw.get("websiteUri"),
            primary_category_name=_primary_category_name(raw.get("categories")),
            regular_hours=raw.get("regularHours"),
            business_status=_business_status(raw.get("openInfo")),
            place_id=_place_id(raw.get("metadata")),
            synced_at=attempted_at,
            content_expires_at=self._new_content_expiry(attempted_at),
        )
        logger.info("location_service.profile_synced", extra={"gmb_location_id": str(location.id)})

    async def _fetch_profile_with_retry(
        self, account: GmbAccount, access_token: str, location: GmbLocation
    ) -> dict:
        """One 401-triggered forced-refresh-and-retry, exactly mirroring
        `review_sync_service.py`'s `_fetch_page`. No other retries — a
        403/404/429/5xx is classified and raised straight to the caller,
        which records it as a sync failure (never a second network
        attempt here; that class of error will not resolve by retrying
        immediately)."""
        bare_resource = _bare_location_resource(location.google_location_resource)
        try:
            return await self._google.get_location(access_token=access_token, location_resource=bare_resource)
        except GoogleAuthExpiredError:
            fresh_token = await self._oauth.force_refresh_access_token(account)
            return await self._google.get_location(access_token=fresh_token, location_resource=bare_resource)
