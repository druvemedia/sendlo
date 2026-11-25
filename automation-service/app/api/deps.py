"""FastAPI dependency wiring for automation-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.automation_repository import AutomationRepository
from app.repositories.message_template_repository import MessageTemplateRepository
from app.repositories.workflow_repository import WorkflowRepository
from app.services.action_executor import ActionExecutor
from app.services.admin_purge_service import AdminPurgeService
from app.services.automation_service import AutomationService
from app.services.cooldown_manager import CooldownManager
from app.services.matcher import AutomationMatcher
from app.services.message_template_service import MessageTemplateService
from app.services.trigger_counter import TriggerCounter
from app.services.workflow_service import WorkflowService
from app.services.workflow_test_service import WorkflowTestService
from sendlo_shared.capabilities import build_capability_dependency
import app.core.account_restriction as account_restriction
from sendlo_shared.account_restrictions import require_unrestricted
from sendlo_shared.security import build_admin_service_auth_dependency, build_current_user_id_dependency
from sendlo_shared.templates import TemplateRenderer

settings = get_settings()


def get_automation_service(db: AsyncSession = Depends(get_db)) -> AutomationService:
    repo = AutomationRepository(db)
    return AutomationService(
        automation_repo=repo,
        matcher=AutomationMatcher(repo),
        template_renderer=TemplateRenderer(),
        cooldown_manager=CooldownManager(redis_client),
        trigger_counter=TriggerCounter(redis_client),
        action_executor=ActionExecutor(event_publisher),
        redis_client=redis_client,
    )


def get_message_template_service(db: AsyncSession = Depends(get_db)) -> MessageTemplateService:
    return MessageTemplateService(template_repo=MessageTemplateRepository(db), redis_client=redis_client)


def get_workflow_service(db: AsyncSession = Depends(get_db)) -> WorkflowService:
    return WorkflowService(
        workflow_repo=WorkflowRepository(db),
        automation_repo=AutomationRepository(db),
        template_service=MessageTemplateService(template_repo=MessageTemplateRepository(db), redis_client=redis_client),
        event_publisher=event_publisher,
        redis_client=redis_client,
    )


def get_admin_purge_service(db: AsyncSession = Depends(get_db)) -> AdminPurgeService:
    return AdminPurgeService(
        automation_repo=AutomationRepository(db),
        workflow_repo=WorkflowRepository(db),
        message_template_repo=MessageTemplateRepository(db),
    )


def get_workflow_test_service(db: AsyncSession = Depends(get_db)) -> WorkflowTestService:
    repo = AutomationRepository(db)
    return WorkflowTestService(
        matcher=AutomationMatcher(repo),
        workflow_repo=WorkflowRepository(db),
        renderer=TemplateRenderer(),
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


async def get_unrestricted_user_id(user_id: uuid.UUID = Depends(get_current_user_id)) -> uuid.UUID:
    """H1 / M-A (2026-11-24): `get_current_user_id` for routes that create or change user-owned records or trigger an
    external action. A restricted account (open deletion request, locked by a manual hard delete, or deleted within
    auth-service's tombstone window) -> 403 `ACCOUNT_RESTRICTED`; unknown restriction state -> 503 (fail closed).
    Read-only routes and cleanup routes keep `get_current_user_id`."""
    await require_unrestricted(account_restriction.restriction_gate, user_id)
    return user_id


require_capability = build_capability_dependency(
    get_current_user_id=get_current_user_id,
    redis_client=redis_client,
    require_instagram=settings.require_instagram_connection,
)


# Gates `app/api/v1/internal_automation.py` — the admin-scoped routes
# consumed only by admin-service (Super Admin Control Plane project).
# Same shared-secret `ADMIN_SERVICE_CREDENTIAL` pattern already used by
# payment-service/usage-service's `/internal/*` routers; automation-service
# had zero admin-service integration before this project.
get_admin_service_caller = build_admin_service_auth_dependency(
    expected_credential=settings.admin_service_credential
)
