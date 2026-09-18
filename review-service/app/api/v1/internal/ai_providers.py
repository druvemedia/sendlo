"""`/api/v1/internal/review/ai/providers` — admin-service-proxied
management of the GLOBAL AI provider fallback chain (AI-1).

Gated by `ADMIN_SERVICE_CREDENTIAL` (`get_admin_service_caller`), no public
Nginx location — same posture as every other `/internal/*` route. Ordinary
creator-JWT / business users have no route to this configuration.

`PUT` replaces the entire ordered chain atomically (one transaction), so
`ProviderRouter` never observes a half-updated chain. API keys are
environment secrets and are never accepted here.
"""

from fastapi import APIRouter, Depends

from app.api.deps import get_admin_service_caller, get_ai_provider_config_service, get_service_caller
from app.schemas.ai_provider import (
    AIProviderConfigListResponse,
    AIProviderConfigReplaceRequest,
    EffectiveAIProviderChainResponse,
)
from app.services.ai_provider_config_service import AIProviderConfigService
from sendlo_shared.responses import success_response
from sendlo_shared.security import AdminServiceCaller

router = APIRouter(prefix="/internal")

_BASE = "/review/ai/providers"


def _serialize(rows) -> dict:
    return AIProviderConfigListResponse(
        providers=[
            {
                "id": str(r.id),
                "provider": r.provider,
                "model": r.model,
                "enabled": r.enabled,
                "priority": r.priority,
            }
            for r in rows
        ]
    ).model_dump(mode="json")


@router.get(_BASE)
async def list_ai_providers(
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AIProviderConfigService = Depends(get_ai_provider_config_service),
) -> dict:
    rows = await service.list()
    return success_response(data=_serialize(rows))


@router.put(_BASE)
async def replace_ai_providers(
    payload: AIProviderConfigReplaceRequest,
    caller: AdminServiceCaller = Depends(get_admin_service_caller),
    service: AIProviderConfigService = Depends(get_ai_provider_config_service),
) -> dict:
    rows = await service.replace([e.model_dump() for e in payload.providers])
    return success_response(
        data=_serialize(rows), message="AI provider configuration updated"
    )


def _serialize_effective(rows) -> dict:
    return EffectiveAIProviderChainResponse(
        providers=[
            {"provider": r.provider, "model": r.model, "enabled": r.enabled, "priority": r.priority}
            for r in rows
        ]
    ).model_dump(mode="json")


@router.get(f"{_BASE}/effective")
async def get_effective_ai_providers(
    _caller: None = Depends(get_service_caller),
    service: AIProviderConfigService = Depends(get_ai_provider_config_service),
) -> dict:
    """AI-COMMON-5: the read-only peer-service contract — GMB (and any
    future consumer) resolves its `sendlo_ai.ProviderConfigEntry` chain
    from this. Enabled rows only, priority-ascending (the EFFECTIVE
    chain, not the raw table — see `AIProviderConfigService.list_effective`).
    Gated by `get_service_caller` (plain internal-credential check, no
    acting-admin concept — this isn't an admin action), NOT
    `get_admin_service_caller` used by the two routes above. Never
    returns an id, an API key, or any admin-only metadata."""
    rows = await service.list_effective()
    return success_response(data=_serialize_effective(rows))
