"""AI-1: admin-facing schemas for the global provider fallback chain.

`extra="forbid"` on the request models means an `api_key` (or any other
unexpected field) is rejected with a 422 before the request ever reaches
the service — API keys are environment secrets and are never accepted,
stored, or returned here.
"""

from pydantic import BaseModel, ConfigDict, Field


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
