"""AI-1: admin-facing schemas for the global provider fallback chain.

`extra="forbid"` on the request models means an `api_key` (or any other
unexpected field) is rejected with a 422 before the request ever reaches
the service — API keys are environment secrets and are never accepted,
stored, or returned here.
"""

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt


class AIProviderConfigEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=16)
    model: str = Field(min_length=1, max_length=128)
    enabled: bool = True
    priority: int = Field(ge=0)


class AIProviderConfigReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: list[AIProviderConfigEntry] = Field(default_factory=list, max_length=16)


class AIProviderConfigItem(BaseModel):
    id: str
    provider: str
    model: str
    enabled: bool
    priority: int


class AIProviderConfigListResponse(BaseModel):
    providers: list[AIProviderConfigItem]


class EffectiveAIProviderEntry(BaseModel):
    """AI-COMMON-5: the internal peer-service read contract. Deliberately
    narrower than `AIProviderConfigItem` — no `id` (GMB has no use for the
    row's internal primary key to construct a `ProviderConfigEntry`), and
    every entry here is already `enabled=True` (this endpoint returns the
    EFFECTIVE chain, not the raw table) — `enabled` is still included,
    always `true`, so the shape maps 1:1 onto `sendlo_ai.ProviderConfigEntry`
    without the caller having to assume it. Never an API key — see this
    module's own docstring."""

    provider: str
    model: str
    enabled: bool
    priority: int


class EffectiveAIProviderChainResponse(BaseModel):
    providers: list[EffectiveAIProviderEntry]


# ----------------------------------------------------------------------
# GMB-10D.3: IMAGE provider chain (separate from the text chain above).
# Same posture: `extra="forbid"` means an `api_key` is a 422 before it reaches
# the service; nothing here ever carries a credential or a row id.
# ----------------------------------------------------------------------
class AIImageProviderConfigEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=16)
    # Must be an id from the static image catalog (validated in the service).
    model: str = Field(min_length=1, max_length=100)
    # Strict types: no "yes"/1 -> True and no True -> priority 1 coercion.
    enabled: StrictBool = True
    priority: StrictInt = Field(ge=0)


class AIImageProviderConfigReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: list[AIImageProviderConfigEntry] = Field(default_factory=list, max_length=8)


class AIImageCatalogModel(BaseModel):
    model: str
    label: str


class AIImageCatalogProvider(BaseModel):
    provider: str
    models: list[AIImageCatalogModel]


class AIImageProviderConfigItem(BaseModel):
    provider: str
    model: str
    enabled: bool
    priority: int


class AIImageProviderConfigListResponse(BaseModel):
    """Admin view: every configured row (enabled or not) plus the supported
    catalog the UI renders its provider -> model dropdowns from."""

    providers: list[AIImageProviderConfigItem]
    catalog: list[AIImageCatalogProvider]


class EffectiveAIImageProviderChainResponse(BaseModel):
    """Peer read for GMB: enabled rows only, priority-ascending, four fields."""

    providers: list[AIImageProviderConfigItem]
