"""AI-1: `provider_factory` (chain assembly / key gating) and
`AIProviderConfigService._validate` — pure, no DB, no network.
"""

import pytest

from app.core.config import get_settings
from app.models.ai_provider_config import AIProviderConfig
from app.services.ai.errors import AIErrorKind, ProviderError
from app.services.ai.provider_factory import (
    api_key_for,
    build_router,
    has_usable_provider,
)
from app.services.ai_provider_config_service import AIProviderConfigService
from sendlo_shared.exceptions import ValidationException


def _cfg(provider, priority, *, enabled=True, model="m-1") -> AIProviderConfig:
    return AIProviderConfig(provider=provider, model=model, enabled=enabled, priority=priority)


def _settings(**keys):
    return get_settings().model_copy(
        update={
            "review_openai_api_key": keys.get("openai", ""),
            "review_gemini_api_key": keys.get("gemini", ""),
            "review_xai_api_key": keys.get("xai", ""),
        }
    )


# ----------------------------------------------------------------------
# has_usable_provider — zero network calls
# ----------------------------------------------------------------------
def test_has_usable_provider_needs_an_enabled_config_and_a_key():
    assert has_usable_provider(_settings(), []) is False
    assert has_usable_provider(_settings(), [_cfg("OPENAI", 0)]) is False
    assert has_usable_provider(_settings(openai="k"), [_cfg("OPENAI", 0)]) is True
    assert has_usable_provider(_settings(openai="k"), [_cfg("GEMINI", 0)]) is False


def test_api_key_for_maps_each_provider():
    s = _settings(openai="o", gemini="g", xai="x")
    assert api_key_for(s, "OPENAI") == "o"
    assert api_key_for(s, "GEMINI") == "g"
    assert api_key_for(s, "XAI") == "x"
    assert api_key_for(s, "MISTRAL") == ""


# ----------------------------------------------------------------------
# build_router — keyless providers skipped, ordering preserved
# ----------------------------------------------------------------------
def test_build_router_skips_keyless_providers_and_keeps_order():
    router = build_router(
        settings=_settings(gemini="g"),
        enabled_configs=[_cfg("OPENAI", 0), _cfg("GEMINI", 1), _cfg("XAI", 2)],
        per_provider_seconds=15.0,
        chain_seconds=45.0,
    )
    assert [p.provider for p in router._plans] == ["GEMINI"]


@pytest.mark.asyncio
async def test_build_router_with_no_keys_yields_no_provider_on_use():
    router = build_router(
        settings=_settings(),
        enabled_configs=[_cfg("OPENAI", 0)],
        per_provider_seconds=15.0,
        chain_seconds=45.0,
    )
    with pytest.raises(ProviderError) as exc:
        await router.run(system="s", user="u", max_output_tokens=10)
    assert exc.value.kind is AIErrorKind.NO_PROVIDER


# ----------------------------------------------------------------------
# Service validation
# ----------------------------------------------------------------------
def _v(entries):
    return AIProviderConfigService._validate(entries)


def test_validate_normalises_and_orders():
    out = _v(
        [
            {"provider": "gemini", "model": "gm", "priority": 1},
            {"provider": "OPENAI", "model": "gpt", "priority": 0, "enabled": False},
        ]
    )
    assert out == [
        {"provider": "GEMINI", "model": "gm", "enabled": True, "priority": 1},
        {"provider": "OPENAI", "model": "gpt", "enabled": False, "priority": 0},
    ]


@pytest.mark.parametrize(
    "entries",
    [
        [{"provider": "OPENAI", "model": "m", "priority": 0}, {"provider": "GEMINI", "model": "m", "priority": 0}],
        [{"provider": "OPENAI", "model": "m", "priority": 0}, {"provider": "OPENAI", "model": "m", "priority": 1}],
        [{"provider": "NOPE", "model": "m", "priority": 0}],
        [{"provider": "OPENAI", "model": "", "priority": 0}],
        [{"provider": "OPENAI", "model": "x" * 129, "priority": 0}],
        [{"provider": "OPENAI", "model": "m", "priority": -1}],
        [{"provider": "OPENAI", "model": "m", "priority": True}],       # bool is not a valid int here
        [{"provider": "OPENAI", "model": "m", "priority": 0, "enabled": "yes"}],
        [{"provider": "OPENAI", "model": "m", "priority": 0, "api_key": "sk-x"}],
        [{"provider": "OPENAI", "model": "m", "priority": 0, "secret": "x"}],
    ],
)
def test_validate_rejects_bad_input(entries):
    with pytest.raises(ValidationException):
        _v(entries)
