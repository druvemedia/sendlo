"""Request/response schemas for GMB-10F one-time post scheduling.

The response deliberately carries NO claim token, worker identity, attempt
counters, lock state, image object key, Google resource id or storage detail —
only what an owner-facing client needs. Requests use `extra="forbid"`, so a
`location_id` (or anything else) in the body is a 422: the location is always
derived from the post.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, computed_field

from app.services.schedule_time import LOCAL_TIME_PATTERN, utc_offset_at


class GmbPostScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Owner's LOCAL wall time, exactly `YYYY-MM-DDTHH:MM` — no offset, no `Z`.
    scheduled_for_local: str = Field(pattern=LOCAL_TIME_PATTERN)
    # IANA name. Optional only as a convenience: when omitted, the location's
    # own `time_zone` (business context) is used; if it has none the request is
    # rejected. Never inferred from the address, an offset or the browser.
    time_zone: str | None = Field(default=None, max_length=64)


class GmbPostRescheduleRequest(GmbPostScheduleRequest):
    # Optimistic-concurrency token from the schedule the client last saw.
    version: StrictInt = Field(ge=1)


class GmbPostScheduleResponse(BaseModel):
    id: UUID
    post_id: UUID
    # SCHEDULED | PUBLISHING | PUBLISHED | FAILED | UNKNOWN | CANCELLED | MISSED
    status: str
    # The authoritative execution instant (UTC).
    scheduled_for: datetime
    time_zone: str
    # Snapshot of the owner's local wall time when scheduled (display only).
    scheduled_for_local: str
    version: int
    created_at: datetime
    cancelled_at: datetime | None
    published_at: datetime | None
    # Short machine code + sanitized sentence for any non-success terminal state.
    failure_reason: str | None
    failure_message: str | None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def utc_offset(self) -> str:
        """The UTC offset that applied at `scheduled_for` in `time_zone` (e.g.
        `-04:00`) — for an ambiguous fall-back time this is the resolved
        (first-occurrence) offset."""
        return utc_offset_at(self.scheduled_for, self.time_zone)

    model_config = ConfigDict(from_attributes=True)
