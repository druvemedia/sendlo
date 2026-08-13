"""Publishes new workflow versions and reads back the currently ACTIVE one.

Milestone 3, Phase 3A: this is the *only* thing that changes here — creating
a version, archiving its predecessor, repointing `Automation.workflow_id`/
`workflow_version`, and publishing `WorkflowPublishedEvent`. No consumer
exists yet (that's instagram-service's `workflow_definition_consumer`,
Phase 3B) and no execution engine exists yet (Milestone 4+) — publishing a
workflow today has no visible effect beyond the event landing on the
exchange and the two new rows/columns this service already owns.
"""

import hashlib
import json
import uuid

from app.core.free_tier import FREE_TIER_LIMITS
from app.models.automation import Automation
from app.models.workflow import Workflow, WorkflowStep
from app.repositories.automation_repository import AutomationRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.exceptions import AutomationNotFound, WorkflowNotFound
from app.services.message_template_service import MessageTemplateService
from app.services.workflow_template_resolver import resolve_step_templates
from app.services.workflow_validation import validate_workflow
from sendlo_shared.entitlement import get_effective_limits
from sendlo_shared.enums import StepType
from sendlo_shared.event_bus import EventPublisher, WorkflowPublishedEvent, WorkflowStepSnapshot
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.redis import RedisClient
from sendlo_shared.usage import enforce_resource_limit


async def _validate_steps(steps: list[dict], *, user_id: uuid.UUID, redis_client: RedisClient) -> None:
    # Every problem found across every step, in one response — a creator
    # shouldn't have to publish repeatedly to discover each mistake one at
    # a time. Same `validate_workflow` the `/automation/workflow/analyze`
    # endpoint uses to preview errors without publishing.
    errors = await validate_workflow(steps, user_id=user_id, redis_client=redis_client)
    if errors:
        raise ValidationException("Workflow validation failed", errors=errors)


def _step_payload(step: WorkflowStep) -> dict:
    return {
        "step_order": step.step_order,
        "step_type": step.step_type.value,
        "is_active": step.is_active,
        "config": step.config,
        "condition": step.condition,
    }


def compute_content_hash(*, automation_id: str, version: int, steps: list[dict]) -> str:
    """sha256 of the canonicalized (automation_id, version, steps) payload —
    `json.dumps(..., sort_keys=True)` recursively sorts keys at every
    nesting level, so two logically-identical payloads always hash
    identically regardless of dict/step ordering.
    """
    canonical = json.dumps(
        {"automation_id": automation_id, "version": version, "steps": steps},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class WorkflowService:
    def __init__(
        self,
        *,
        workflow_repo: WorkflowRepository,
        automation_repo: AutomationRepository,
        template_service: MessageTemplateService,
        event_publisher: EventPublisher,
        redis_client: RedisClient,
    ) -> None:
        self._workflows = workflow_repo
        self._automations = automation_repo
        self._templates = template_service
        self._events = event_publisher
        self._redis = redis_client

    async def publish_workflow(
        self,
        *,
        user_id: uuid.UUID,
        automation_id: uuid.UUID,
        steps: list[dict],
        activate: bool = True,
    ) -> tuple[Workflow, list[WorkflowStep]]:
        """`activate=False` creates the version (and still publishes
        `WorkflowPublishedEvent`, so instagram-service replicates it right
        away) without archiving any prior ACTIVE version or repointing
        `Automation.workflow_id`/`workflow_version` — this is Phase M1 of
        the legacy-automation migration: *populate*, don't *switch*. Every
        creator-facing call (the `POST /automation/{id}/workflow` route)
        uses the default `activate=True`; only the one-off migration script
        uses `activate=False`, and only for automations that have never had
        a workflow before (an automation with an existing ACTIVE version
        calling this with `activate=False` would leave two ACTIVE rows for
        the same automation, violating the DB's own partial unique index —
        not a case the migration script's selection criteria can produce).
        """
        automation = await self._automations.get_by_id(automation_id)
        if automation is None or automation.user_id != user_id:
            raise AutomationNotFound()

        # Materializes any `config["template_id"]` reference into a
        # `config["message_template"]` snapshot *before* validation/
        # persistence, so what gets hashed, published, and replicated to
        # instagram-service is always the resolved text — the published
        # version stays immutable even if the source template is later
        # edited or deleted.
        template_errors = await resolve_step_templates(steps, user_id=user_id, template_service=self._templates)
        if template_errors:
            raise ValidationException("Workflow validation failed", errors=template_errors)

        await _validate_steps(steps, user_id=user_id, redis_client=self._redis)

        # Usage & Limits Tracking, Phase 5: resource-count limits.
        limits = await get_effective_limits(self._redis, str(user_id), free_tier_default=FREE_TIER_LIMITS)
        # workflow_steps caps how big a SINGLE workflow can be (N steps
        # allowed, N+1 rejected), not a total across the account - checked
        # on every publish (draft or active). `enforce_resource_limit`'s
        # contract is "would the NEXT item past current_count exceed
        # limit" (one-at-a-time creation); here all N steps arrive as one
        # batch, so `current_count=len(steps) - 1` asks the same question
        # about the batch's own last step - raises exactly when
        # len(steps) > limit, never when len(steps) == limit.
        enforce_resource_limit(
            metric="workflow_steps", current_count=len(steps) - 1, limit=limits.get("workflow_steps", 0)
        )

        current_active = await self._workflows.get_active_for_automation(automation_id)
        next_version = (current_active.version + 1) if current_active is not None else 1

        # active_workflows only grows when this automation is getting its
        # FIRST active workflow - replacing an existing ACTIVE version with
        # a new one (archive old, activate new) leaves the count unchanged,
        # so no check is needed in that case.
        if activate and current_active is None:
            active_workflow_count = await self._workflows.count_active_for_user(user_id)
            enforce_resource_limit(
                metric="active_workflows", current_count=active_workflow_count, limit=limits.get("active_workflows", 0)
            )

        # Archived, never deleted or rewritten — an in-flight execution in
        # instagram-service may still need this version's steps. Only the
        # ACTIVE/ARCHIVED flag on the *workflow* row changes; nothing about
        # the archived version's own `workflow_steps` is touched.
        if activate and current_active is not None:
            await self._workflows.archive(current_active)

        workflow = await self._workflows.create(automation_id=automation_id, version=next_version)
        step_rows = await self._workflows.create_steps(workflow_id=workflow.id, steps=steps)

        if activate:
            automation.workflow_id = workflow.id
            automation.workflow_version = next_version
            # Follow to Get Link: derived from the step set actually being
            # activated, same guard (`activate=True` only) as
            # workflow_id/workflow_version's own repoint above — a draft
            # (`activate=False`) publish must not flip this on for a
            # workflow that isn't live yet.
            automation.follow_gate_enabled = any(
                step["step_type"] == StepType.FOLLOW_GATE and step.get("is_active", True) for step in steps
            )
            await self._automations.save(automation)

        step_payloads = [_step_payload(row) for row in step_rows]
        content_hash = compute_content_hash(
            automation_id=str(automation_id), version=next_version, steps=step_payloads
        )
        await self._events.publish(
            WorkflowPublishedEvent(
                automation_id=str(automation_id),
                workflow_id=str(workflow.id),
                version=next_version,
                steps=[WorkflowStepSnapshot(**payload) for payload in step_payloads],
                content_hash=content_hash,
            )
        )
        return workflow, step_rows

    async def get_active_workflow(
        self, *, user_id: uuid.UUID, automation_id: uuid.UUID
    ) -> tuple[Workflow, list[WorkflowStep]]:
        automation = await self._automations.get_by_id(automation_id)
        if automation is None or automation.user_id != user_id:
            raise AutomationNotFound()

        workflow = await self._workflows.get_active_for_automation(automation_id)
        if workflow is None:
            raise WorkflowNotFound()

        steps = await self._workflows.get_steps_for_workflow(workflow.id)
        return workflow, steps

    async def cutover_to_existing_workflow(self, *, automation_id: uuid.UUID) -> Automation:
        """Phase M2: repoints `Automation.workflow_id`/`workflow_version` at
        its already-migrated (Phase M1), already-ACTIVE `Workflow` version.
        Creates nothing new and publishes no event — the version was
        already replicated when Phase M1 published it; this is purely a
        local repoint. Not exposed via any API route — only
        `app/scripts/cutover_workflows.py` calls this, which already
        validates eligibility (an existing ACTIVE workflow) via its own
        query before calling in, so this raises `WorkflowNotFound` only in
        the case of a caller bug, not a real operational path.

        No ownership check (unlike `publish_workflow`/`get_active_workflow`):
        this is a system/script operation, not a creator-facing one.
        """
        automation = await self._automations.get_by_id(automation_id)
        if automation is None:
            raise AutomationNotFound()

        workflow = await self._workflows.get_active_for_automation(automation_id)
        if workflow is None:
            raise WorkflowNotFound()

        automation.workflow_id = workflow.id
        automation.workflow_version = workflow.version
        await self._automations.save(automation)
        return automation
