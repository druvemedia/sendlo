"""GMB-9D: explicit, per-location consent for future automatic Google
review replies.

Consent scope is a locked product decision: PER LOCATION, never global,
never user-wide (see `GmbReplyAutomationConsent`'s own docstring). Every
method here re-verifies the caller owns the location, same convention as
every other GMB service — no new authorization model is introduced.

This is consent infrastructure ONLY. Nothing in this file (or anywhere
else touched by GMB-9D) generates a reply, approves one, publishes one, or
runs on any schedule — there is no automation worker, scanner, or
automatic-attempt creation anywhere in this codebase yet. `grant`/`revoke`
below only ever create/update rows in `gmb_reply_automation_consents` and
flip `GmbAutomationSettings.reply_mode` between `APPROVAL_REQUIRED` and
`AUTO_4_5` — see `GmbReplyMode`'s own docstring for what that value will
mean once a later phase actually reads it.

--- grant ---
Requires the caller to explicitly acknowledge the CURRENT consent text by
submitting `consent_text_version` matching `CONSENT_TEXT_VERSION` exactly
(see `app/schemas/automation_consent.py`) — a mismatch (stale client,
tampered request, or simply omitted) is rejected, never silently accepted
or silently upgraded to the current version. Rejects a duplicate grant
while an unrevoked consent already exists for the location (checked here,
AND backstopped by `uq_gmb_reply_automation_consents_active_per_location`
against a genuine race between two concurrent grant requests) — "at most
one active consent per location," never silently creating a second live
row. A location may grant again after an earlier consent was revoked;
that creates a brand-new row, the old one untouched (see the model's own
docstring for why rows are never deleted or reused).

--- revoke ---
Finds the location's current (unrevoked) consent, sets `revoked_at`/
`revoked_by_user_id`, and returns `reply_mode` to `APPROVAL_REQUIRED`.
Never deletes the row. Raises `NotFoundException` if there is nothing to
revoke (mirrors GMB-4's "no reply draft exists" convention for the same
shape of "there's nothing here to act on" case) — matches this codebase's
existing style of using 404 for "no such actionable resource," not 409.
"""

import uuid
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from app.models.enums import GmbReplyMode
from app.models.reply_automation_consent import GmbReplyAutomationConsent
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.schemas.automation_consent import CONSENT_TEXT_VERSION
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.utils import utcnow

# GMB-9D: this phase's only consent mode — see `GmbReplyMode.AUTO_4_5`'s
# own docstring for why the range's ceiling (5) is implied by the mode
# name itself rather than a separately stored `max_rating`.
_CONSENT_MIN_RATING = 4


class GmbReplyConsentService:
    def __init__(
        self,
        *,
        location_repo: GmbLocationRepository,
        settings_repo: AutomationSettingsRepository,
        consent_repo: GmbReplyAutomationConsentRepository,
    ) -> None:
        self._locations = location_repo
        self._settings = settings_repo
        self._consents = consent_repo

    async def _owned_location_id(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> uuid.UUID:
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id)
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        return location.id

    async def get_current(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID
    ) -> GmbReplyAutomationConsent | None:
        """The location's current (unrevoked) consent, or `None` — "no
        consent" is a normal state, not an error, so this never raises for
        that case (only for a location the caller doesn't own). A previous
        owner's consent isn't the caller's: also `None` (audit XS-01)."""
        owned_id = await self._owned_location_id(user_id=user_id, location_id=location_id)
        consent = await self._consents.get_current(owned_id)
        return consent if consent is not None and consent.granted_by_user_id == user_id else None

    async def grant(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, consent_text_version: str
    ) -> GmbReplyAutomationConsent:
        owned_id = await self._owned_location_id(user_id=user_id, location_id=location_id)

        if consent_text_version != CONSENT_TEXT_VERSION:
            raise ValidationException(
                "The consent text you acknowledged is out of date. Reload and try again."
            )

        existing = await self._consents.get_current(owned_id)
        now = utcnow()
        if existing is not None:
            if existing.granted_by_user_id == user_id:
                raise ConflictException(
                    "Automation consent has already been granted for this location. "
                    "Revoke it before granting again."
                )
            # Left by a previous owner before audit XS-01 was fixed: it authorises nothing, so retire it.
            existing.revoked_at = now
            existing.revoked_by_user_id = user_id
            await self._consents.save(existing)

        try:
            consent = await self._consents.create(
                gmb_location_id=owned_id,
                granted_by_user_id=user_id,
                mode=GmbReplyMode.AUTO_4_5.value,
                min_rating=_CONSENT_MIN_RATING,
                consent_text_version=consent_text_version,
                effective_from=now,
                granted_at=now,
            )
        except IntegrityError as exc:
            # The partial-unique index's own backstop against a race with a
            # concurrent grant request that slipped past the pre-check
            # above — remapped to the SAME 409, never a raw 500.
            raise ConflictException(
                "Automation consent has already been granted for this location. "
                "Revoke it before granting again."
            ) from exc

        await self._settings.set_reply_mode(owned_id, GmbReplyMode.AUTO_4_5.value)
        return consent

    async def revoke(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> GmbReplyAutomationConsent:
        owned_id = await self._owned_location_id(user_id=user_id, location_id=location_id)

        consent = await self._consents.get_current(owned_id)
        if consent is None:
            raise NotFoundException("No active automation consent exists for this location")

        now = utcnow()
        consent.revoked_at = now
        consent.revoked_by_user_id = user_id
        await self._consents.save(consent)

        await self._settings.set_reply_mode(owned_id, GmbReplyMode.APPROVAL_REQUIRED.value)
        return consent
