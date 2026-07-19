"""FastAPI dependency wiring for automation-service's routes."""

import uuid

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.rabbitmq import event_publisher
from app.core.redis import redis_client
from app.db.session import get_db
from app.repositories.automation_repository import AutomationRepository
from app.services.action_executor import ActionExecutor
from app.services.automation_service import AutomationService
from app.services.cooldown_manager import CooldownManager
from app.services.matcher import AutomationMatcher
from app.services.template_renderer import TemplateRenderer
from app.services.trigger_counter import TriggerCounter
from sendlo_shared.capabilities import build_capability_dependency
from sendlo_shared.security import build_current_user_id_dependency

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
    )


_get_current_user_id_str = build_current_user_id_dependency(
    secret_key=settings.jwt_secret_key,
    algorithm=settings.jwt_algorithm,
    issuer=settings.jwt_issuer,
    audience=settings.jwt_audience,
)


async def get_current_user_id(user_id: str = Depends(_get_current_user_id_str)) -> uuid.UUID:
    return uuid.UUID(user_id)


require_capability = build_capability_dependency(
    get_current_user_id=get_current_user_id,
    redis_client=redis_client,
    require_instagram=settings.require_instagram_connection,
)
