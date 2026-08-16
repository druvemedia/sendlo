"""Admin-facing feature-catalog payloads (Admin Control Plane project) —
mirrors payment-service's own `InternalFeatureCreateRequest`/
`InternalFeatureUpdateRequest`/`InternalFeatureStatusRequest` shapes.
`key`/`type`/`default_value`/`is_configurable` are opaque here — admin-service
does not re-validate them; payment-service is authoritative and rejects an
invalid `type`/duplicate `key` on its own."""

from pydantic import BaseModel, Field


class FeatureCreateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    key: str = Field(min_length=1, max_length=150)
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    type: str
    default_value: object = False
    is_configurable: bool = False


class FeatureUpdateRequest(BaseModel):
    # `key` deliberately excluded — creation-only, same reasoning as
    # `PlanUpdateRequest` excluding `slug`.
    model_config = {"extra": "forbid"}

    name: str | None = None
    description: str | None = None
    default_value: object | None = None
    is_configurable: bool | None = None

    def to_changes(self) -> dict:
        return self.model_dump(exclude_none=True)


class FeatureStatusRequest(BaseModel):
    model_config = {"extra": "forbid"}

    status: str
