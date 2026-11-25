"""Admin-facing payloads for the cross-service hard-delete saga (Super
Admin Control Plane project, Part C1/H5)."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class HardDeleteUserRequest(BaseModel):
    model_config = {"extra": "forbid"}

    reason: str = Field(min_length=1)


class RetryStepRequest(BaseModel):
    model_config = {"extra": "forbid"}

    service: str


class DeletionOperationStepResponse(BaseModel):
    service: str
    status: str
    attempted_at: datetime | None
    completed_at: datetime | None
    error: str | None
    result: dict | None
    # Sendlo V1.1.2 (additive): worker retry state. Since H1 (2026-11-24) manual
    # USER_HARD_DELETE steps count `attempts` too; `next_attempt_at` stays null
    # for them (they are retried only explicitly).
    attempts: int = 0
    next_attempt_at: datetime | None = None
    error_code: str | None = None

    model_config = {"from_attributes": True}


class DeletionOperationResponse(BaseModel):
    id: UUID
    type: str
    target_id: str
    status: str
    reason: str
    started_at: datetime
    completed_at: datetime | None
    steps: list[DeletionOperationStepResponse]
    # Sendlo V1.1.2 (additive): set only on ACCOUNT_DELETION_REQUEST operations.
    deletion_request_id: str | None = None
    request_completed_at: datetime | None = None
