"""`/api/v1/internal/review/ai/image-providers` — admin-service-proxied
management of the GLOBAL AI IMAGE provider chain (GMB-10D.3), plus the
read-only peer route GMB resolves its image configuration from.

Same posture as the text `ai_providers.py`: the two management routes are gated
by `ADMIN_SERVICE_CREDENTIAL` (`get_admin_service_caller`), the `/effective`
route by the plain internal-credential check (`get_service_caller`), and none
has a public Nginx location. `PUT` replaces the whole ordered chain atomically.
API keys are environment secrets and are never accepted or returned; no route
returns a row id.
"""

from fastapi import APIRouter, Depends

from app.api.deps import (
    get_admin_service_caller,
    get_ai_image_provider_config_service,
    get_service_caller,
)
from app.schemas.ai_provider import (
    AIImageProviderConfigListResponse,
    AIImageProviderConfigReplaceRequest,
    EffectiveAIImageProviderChainResponse,
)
from app.services.ai_image_provider_config_service import AIImageProviderConfigService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter(prefix="/internal")

_BASE = "/review/ai/image-providers"


def _row(r) -> dict:
    return {"provider": r.provider, "model": r.model, "enabled": r.enabled, "priority": r.priority}


def _serialize(rows, catalog) -> dict:
    return AIImageProviderConfigListResponse(
        providers=[_row(r) for r in rows], catalog=catalog
    ).model_dump(mode="json")


@router.get(_BASE)
async def list_ai_image_providers(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AIImageProviderConfigService = Depends(get_ai_image_provider_config_service),
) -> dict:
    return success_response(data=_serialize(await service.list(), service.catalog()))


@router.put(_BASE)
async def replace_ai_image_providers(
    payload: AIImageProviderConfigReplaceRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AIImageProviderConfigService = Depends(get_ai_image_provider_config_service),
) -> dict:
    rows = await service.replace([e.model_dump() for e in payload.providers])
    return success_response(
        data=_serialize(rows, service.catalog()), message="AI image provider configuration updated"
    )


@router.get(f"{_BASE}/effective")
async def get_effective_ai_image_providers(
    _caller: None = Depends(get_service_caller),
    service: AIImageProviderConfigService = Depends(get_ai_image_provider_config_service),
) -> dict:
    """The read-only peer contract — GMB resolves its image chain from this.
    Enabled rows only, priority-ascending. Never an id, key or admin metadata."""
    rows = await service.list_effective()
    return success_response(
        data=EffectiveAIImageProviderChainResponse(providers=[_row(r) for r in rows]).model_dump(mode="json")
    )
