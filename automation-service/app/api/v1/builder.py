"""Frontend-support endpoints — none of these persist anything. They exist
purely to save a frontend client from hardcoding backend enums/limits
(`/builder/options`), from re-implementing validation+lint logic to preview
a workflow before publishing (`/workflow/analyze`), or from guessing what a
real comment would trigger (`/test`). All three are pure reads/computations
over data this service already owns — no cross-service calls, no new
persisted state.
"""

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user_id, get_message_template_service, get_workflow_test_service
from app.core.redis import redis_client
from app.models.enums import MatchType
from app.schemas.builder import AutomationTestRequest, WorkflowAnalyzeRequest
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_linter import lint_steps
from app.services.workflow_template_resolver import resolve_step_templates
from app.services.workflow_test_service import WorkflowTestService
from app.services.workflow_validation import (
    ALLOWED_BUTTON_TYPES,
    MAX_BUTTON_TITLE_LENGTH,
    MAX_BUTTONS,
    MAX_PUBLIC_REPLY_LENGTH,
    validate_workflow,
)
from sendlo_shared.enums import InteractionType, StepType
from sendlo_shared.responses import success_response
from sendlo_shared.templates import WORKFLOW_SUPPORTED_VARIABLES

router = APIRouter()


@router.get("/builder/options")
async def get_builder_options(user_id: uuid.UUID = Depends(get_current_user_id)) -> dict:
    return success_response(
        data={
            "step_types": [step_type.value for step_type in StepType],
            "match_types": [match_type.value for match_type in MatchType],
            "button_types": sorted(ALLOWED_BUTTON_TYPES),
            "interaction_types": [interaction_type.value for interaction_type in InteractionType],
            "supported_variables": sorted(WORKFLOW_SUPPORTED_VARIABLES),
            "limits": {
                "max_buttons": MAX_BUTTONS,
                "max_button_title_length": MAX_BUTTON_TITLE_LENGTH,
                "max_public_reply_length": MAX_PUBLIC_REPLY_LENGTH,
            },
        }
    )


@router.post("/workflow/analyze")
async def analyze_workflow(
    payload: WorkflowAnalyzeRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    template_service: MessageTemplateService = Depends(get_message_template_service),
) -> dict:
    steps = [step.model_dump() for step in payload.steps]
    # Resolved first so a template-based step's `message_template` is
    # populated before shape/length validation runs — keeps preview
    # errors identical to what `POST /{automation_id}/workflow` would
    # raise for the same steps.
    template_errors = await resolve_step_templates(steps, user_id=user_id, template_service=template_service)
    errors = template_errors + await validate_workflow(steps, user_id=user_id, redis_client=redis_client)
    warnings = lint_steps(steps) if not errors else []  # linting a structurally-broken workflow isn't meaningful
    active_step_count = sum(1 for step in steps if step.get("is_active", True))

    return success_response(
        data={
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "estimated_execution": {
                "step_count": active_step_count,
                "contains_wait": any(
                    step["step_type"] == StepType.WAIT_FOR_MESSAGE.value
                    for step in steps
                    if step.get("is_active", True)
                ),
            },
        }
    )


@router.post("/test")
async def test_automation(
    payload: AutomationTestRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    service: WorkflowTestService = Depends(get_workflow_test_service),
) -> dict:
    result = await service.simulate(
        instagram_account_id=uuid.UUID(payload.instagram_account_id),
        comment_text=payload.comment_text,
        commenter_username=payload.commenter_username,
        media_id=payload.media_id,
    )
    return success_response(data=result)
