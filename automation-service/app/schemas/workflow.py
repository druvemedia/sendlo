"""Request/response schemas for `/automation/{automation_id}/workflow`.

Pure shape validation lives here; cross-field business validation (non-empty
steps, unique step_order) lives in `WorkflowService` — same split as
`app/schemas/automation.py`.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from sendlo_shared.enums import StepType


class WorkflowStepInput(BaseModel):
    step_order: int = Field(ge=0)
    step_type: StepType
    is_active: bool = True
    config: dict = Field(default_factory=dict)
    condition: dict | None = None


class WorkflowPublishRequest(BaseModel):
    steps: list[WorkflowStepInput] = Field(min_length=1)


class WorkflowStepResponse(BaseModel):
    id: UUID
    step_order: int
    step_type: str
    is_active: bool
    config: dict
    condition: dict | None

    model_config = {"from_attributes": True}


class WorkflowResponse(BaseModel):
    id: UUID
    automation_id: UUID
    version: int
    status: str
    created_at: datetime
    steps: list[WorkflowStepResponse]

    model_config = {"from_attributes": True}
