"""Request/response schemas for `GET/PUT /gmb/locations/{id}/context`.

Every field is optional on the request — an admin fills this in
incrementally, and a PUT with a partial body should not wipe out fields
that already have a value (see `BusinessContextUpsertRequest`'s `exclude_unset`
handling in `app/api/v1/business_context.py`).

Length limits are enforced HERE, at request validation, so an oversized value is an ordinary 422 before
anything reaches the repository: the table's `String(N)` columns would otherwise raise a database error
(HTTP 500). The limits are the column widths (`app/models/business_context.py`), never truncating or
normalising input. `description` and `brand_instructions` are `Text` columns and have no limit.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, computed_field, field_validator

from app.models.business_context import LANGUAGE_MAX_LENGTH, SHORT_TEXT_MAX_LENGTH
from app.services.schedule_time import validate_time_zone
from sendlo_shared.exceptions import ValidationException

# `max_length` counts characters (code points), which is what PostgreSQL `varchar(n)` counts too.
ShortText = Annotated[str, StringConstraints(max_length=SHORT_TEXT_MAX_LENGTH)]
LanguageCode = Annotated[str, StringConstraints(max_length=LANGUAGE_MAX_LENGTH)]


class BusinessContextUpsertRequest(BaseModel):
    model_config = {"extra": "forbid"}

    business_name: ShortText | None = None
    category: ShortText | None = None
    description: str | None = None
    brand_tone: ShortText | None = None
    # `null` is accepted and means "reset to the persisted default" — the column is NOT NULL and the
    # response always carries a non-null language (see `BusinessContextRepository.upsert`).
    language: LanguageCode | None = None
    brand_instructions: str | None = None
    forbidden_topics: list[ShortText] | None = None
    preferred_phrases: list[ShortText] | None = None
    sign_off: ShortText | None = None
    escalation_contact: ShortText | None = None
    # GMB-10F: the owner's default IANA timezone for this location (e.g.
    # "Asia/Kolkata"); `null` clears it. Only a real tz-database name is
    # accepted — never an offset, an abbreviation, or a value guessed from the
    # address. It is the default for new schedules; existing schedules keep the
    # zone they were created under.
    time_zone: str | None = Field(default=None, max_length=64)

    @field_validator("time_zone")
    @classmethod
    def _valid_iana_zone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            validate_time_zone(value)
        except ValidationException as exc:
            raise ValueError(str(exc.message)) from None
        return value


class BusinessContextResponse(BaseModel):
    gmb_location_id: UUID
    business_name: str | None
    category: str | None
    description: str | None
    brand_tone: str | None
    language: str
    brand_instructions: str | None
    forbidden_topics: list[str] | None
    preferred_phrases: list[str] | None
    sign_off: str | None
    escalation_contact: str | None
    # GMB-10F (additive): the owner's default IANA timezone, or null if never set.
    time_zone: str | None = None
    created_by_admin_id: UUID | None
    updated_at: datetime

    # GMB-10D.2 (additive, read-only): whether this location has an owner logo.
    # The storage key is an INTERNAL field: it is loaded to derive `has_logo`
    # but excluded from every serialisation, and no logo URL exists (the raw
    # logo sits in a private bucket and is never served).
    logo_object_key: str | None = Field(default=None, exclude=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def has_logo(self) -> bool:
        return bool(self.logo_object_key)

    # GMB-12G-4 (additive, read-only): the semantic result of the logo's local
    # processing (GMB-12G-2) — TRANSPARENT_ORIGINAL | BACKGROUND_REMOVED |
    # BACKGROUND_KEPT | FAILED — or null (no logo, or a logo uploaded before 12G-2
    # that is processed on its first post image). Nothing else about processing
    # (keys, luminance, content box) is ever serialised.
    logo_processing_status_raw: str | None = Field(
        default=None, exclude=True, validation_alias="logo_processing_status"
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def logo_processing_status(self) -> str | None:
        return self.logo_processing_status_raw if self.logo_object_key else None

    model_config = {"from_attributes": True}
