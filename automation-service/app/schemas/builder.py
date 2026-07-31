"""Request schemas for the frontend-support endpoints:
`GET /automation/builder/options`, `POST /automation/workflow/analyze`,
`POST /automation/test`. Kept separate from `schemas/workflow.py` — these
back non-persisting, "help the frontend build/preview" endpoints, not the
publish/CRUD surface.
"""

from pydantic import BaseModel, Field

from app.schemas.workflow import WorkflowStepInput


class WorkflowAnalyzeRequest(BaseModel):
    steps: list[WorkflowStepInput] = Field(default_factory=list)


class AutomationTestRequest(BaseModel):
    instagram_account_id: str
    comment_text: str
    commenter_username: str | None = None
    media_id: str = ""
