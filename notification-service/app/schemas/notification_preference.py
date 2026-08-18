"""Request/response shapes for `/notifications/preferences` (plan §6b,
Gate 4). `optional_channels` keys are validated against the known
channel-key set in `NotificationPreferenceService`, not here — Pydantic
only checks shape (a `dict[str, bool]`), not which keys are legal."""

from pydantic import BaseModel


class NotificationPreferenceResponse(BaseModel):
    marketing_opt_in: bool
    optional_channels: dict[str, bool]

    model_config = {"from_attributes": True}


class NotificationPreferenceUpdateRequest(BaseModel):
    marketing_opt_in: bool | None = None
    optional_channels: dict[str, bool] | None = None
