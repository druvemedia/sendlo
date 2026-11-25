"""`/automation/{automation_id}/workflow` routes. Mounted at the same
`/automation` prefix (and behind the same capability gate) as
`app/api/v1/automation.py`, kept in its own file since workflow publishing
is a distinct concern from Automation CRUD.
"""

import uuid

from fastapi import APIRouter, Depends, status

from app.api.deps import get_current_user_id, get_unrestricted_user_id, get_workflow_service
from app.schemas.workflow import WorkflowPublishRequest, WorkflowResponse, WorkflowStepResponse
from app.services.workflow_service import WorkflowService
from sendlo_shared.responses import success_response

router = APIRouter()


@router.post("/{automation_id}/workflow", status_code=status.HTTP_201_CREATED)
async def publish_workflow(
    automation_id: uuid.UUID,
    payload: WorkflowPublishRequest,
    user_id: uuid.UUID = Depends(get_unrestricted_user_id),
    service: WorkflowService = Depends(get_workflow_service),
) -> dict:
    workflow, steps = await service.publish_workflow(
        user_id=user_id,
        automation_id=automation_id,
        steps=[step.model_dump() for step in payload.steps],
    )
    return success_response(
        message="Workflow published",
        data=WorkflowResponse(
            id=workflow.id,
            automation_id=workflow.automation_id,
            version=workflow.version,
            status=workflow.status.value,
            created_at=workflow.created_at,
            steps=[WorkflowStepResponse.model_validate(s) for s in steps],
        ).model_dump(mode="json"),
    )


@router.get("/{automation_id}/workflow")
async def get_active_workflow(
    automation_id: uuid.UUID,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: WorkflowService = Depends(get_workflow_service),
) -> dict:
    workflow, steps = await service.get_active_workflow(user_id=user_id, automation_id=automation_id)
    return success_response(
        data=WorkflowResponse(
            id=workflow.id,
            automation_id=workflow.automation_id,
            version=workflow.version,
            status=workflow.status.value,
            created_at=workflow.created_at,
            steps=[WorkflowStepResponse.model_validate(s) for s in steps],
        ).model_dump(mode="json"),
    )
