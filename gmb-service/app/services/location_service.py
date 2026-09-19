"""Business logic for discovering and enabling Google Business Profile
locations under a connected `GmbAccount`.
"""

import uuid
from datetime import datetime, timezone

from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.google_client import (
    GoogleBusinessProfileClient,
    GooglePermissionDeniedError,
    GoogleResourceNotFoundError,
)
from app.services.oauth_service import GmbOAuthService
from sendlo_shared.exceptions import NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.location_service")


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


class LocationService:
    def __init__(
        self,
        *,
        gmb_account_repo: GmbAccountRepository,
        gmb_location_repo: GmbLocationRepository,
        google_client: GoogleBusinessProfileClient,
        oauth_service: GmbOAuthService,
    ) -> None:
        self._accounts = gmb_account_repo
        self._locations = gmb_location_repo
        self._google = google_client
        self._oauth = oauth_service

    async def discover_locations(self, *, user_id: uuid.UUID, account_id: uuid.UUID) -> list[GmbLocation]:
        """Calls Google live, upserts every discovered location as
        `enabled=false`, and returns the full current set for this account
        (previously-discovered locations included) — safe to call
        repeatedly, e.g. to refresh `display_name`/`address` for locations
        already connected.
        """
        account = await self._accounts.get_by_id(account_id)
        if account is None or account.user_id != user_id:
            raise NotFoundException("Google account not found")

        access_token = await self._oauth.get_valid_access_token(account)
        business_accounts = await self._google.list_business_accounts(access_token=access_token)

        synced_at = datetime.now(timezone.utc)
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
                )

        return await self._locations.list_for_account(account.id)

    async def enable_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        await self._locations.set_enabled(location, enabled=True)
        return location

    async def disable_location(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocation:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        await self._locations.set_enabled(location, enabled=False)
        return location
