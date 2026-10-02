"""GMB-10D: provider-neutral image generation — adapters (fake SDK
clients only, no network), the image router's fallback matrix, and the
capability-aware config builder."""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

pytest.importorskip("openai")
pytest.importorskip("google.genai")

from sendlo_ai import (
    AIErrorKind,
    AIOutputRejected,
    ImagePlan,
    ImageResult,
    ImageRouter,
    ProviderConfigEntry,
    ProviderError,
    build_image_router,
    has_usable_image_provider,
    provider_supports_images,
)
from sendlo_ai.errors import is_provider_skip
from sendlo_ai.providers.gemini_image_adapter import GeminiImageAdapter
from sendlo_ai.providers.image_base import ImageAdapter
from sendlo_ai.providers.openai_image_adapter import OpenAIImageAdapter

pytestmark = pytest.mark.asyncio

_PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


# ---------------------------------------------------------------- OpenAI
def _openai_adapter(*, resp=None, exc=None):
    a = OpenAIImageAdapter(api_key="sk-test")
    seen = {}

    async def _generate(**kwargs):
        seen.update(kwargs)
        if exc is not None:
            raise exc
        return resp

    a._client = SimpleNamespace(images=SimpleNamespace(generate=_generate))
    return a, seen


def _resp(b64=None, output_format=None):
    return SimpleNamespace(data=[SimpleNamespace(b64_json=b64)], output_format=output_format)


async def test_openai_gpt_image_request_shape_and_result():
    a, seen = _openai_adapter(resp=_resp(base64.b64encode(_PNG).decode(), "jpeg"))
    out = await a.generate(model="gpt-image-1", prompt="p", aspect="landscape", timeout_seconds=30)
    assert seen["size"] == "1536x1024" and seen["output_format"] == "jpeg"
    assert "response_format" not in seen  # unsupported for GPT image models
    assert seen["n"] == 1 and seen["prompt"] == "p"
    assert out.data == _PNG and out.mime_type == "image/jpeg"


async def test_openai_dalle_requests_b64_json_not_output_format():
    a, seen = _openai_adapter(resp=_resp(base64.b64encode(_PNG).decode()))
    await a.generate(model="dall-e-3", prompt="p", aspect="landscape", timeout_seconds=30)
    assert seen["response_format"] == "b64_json" and "output_format" not in seen
    assert seen["size"] == "1792x1024"


@pytest.mark.parametrize("resp", [SimpleNamespace(data=[]), _resp(None), _resp("!!not base64!!")])
async def test_openai_missing_or_bad_image_data_is_malformed_output(resp):
    a, _ = _openai_adapter(resp=resp)
    with pytest.raises(ProviderError) as e:
        await a.generate(model="gpt-image-1", prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.MALFORMED_OUTPUT


async def test_openai_moderation_block_is_terminal_safety_refusal_without_leak():
    import openai

    exc = openai.BadRequestError.__new__(openai.BadRequestError)
    exc.args = ("sk-secret leaked in body",)
    exc.status_code = 400
    exc.code = "moderation_blocked"
    a, _ = _openai_adapter(exc=exc)
    with pytest.raises(ProviderError) as e:
        await a.generate(model="gpt-image-1", prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.SAFETY_REFUSAL
    assert "sk-secret" not in e.value.detail + str(e.value)


async def test_openai_timeout_maps_to_timeout():
    import openai

    exc = openai.APITimeoutError.__new__(openai.APITimeoutError)
    exc.args = ("secret",)
    a, _ = _openai_adapter(exc=exc)
    with pytest.raises(ProviderError) as e:
        await a.generate(model="gpt-image-1", prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.TIMEOUT


# ---------------------------------------------------------------- Gemini
def _gemini_adapter(*, resp=None, exc=None):
    a = GeminiImageAdapter(api_key="g-test")
    seen = {}

    async def _gc(**kwargs):
        seen.update(kwargs)
        if exc is not None:
            raise exc
        return resp

    a._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=_gc)))
    return a, seen


def _gresp(parts, finish="STOP", block=None):
    return SimpleNamespace(
        prompt_feedback=SimpleNamespace(block_reason=block) if block else None,
        candidates=[SimpleNamespace(finish_reason=finish, content=SimpleNamespace(parts=parts))],
        response_id="r1",
    )


def _img_part(mime="image/png"):
    return SimpleNamespace(inline_data=SimpleNamespace(data=_PNG, mime_type=mime), text=None)


async def test_gemini_requests_image_modality_and_aspect_and_takes_first_image_part():
    text_part = SimpleNamespace(inline_data=None, text="here you go")
    a, seen = _gemini_adapter(resp=_gresp([text_part, _img_part()]))
    out = await a.generate(model="gemini-3.1-flash-image", prompt="p", aspect="landscape", timeout_seconds=30)
    cfg = seen["config"]
    assert list(cfg.response_modalities) == ["IMAGE"]
    assert cfg.image_config.aspect_ratio == "3:2"
    assert out.data == _PNG and out.mime_type == "image/png" and out.request_id == "r1"


async def test_gemini_no_image_part_is_malformed():
    a, _ = _gemini_adapter(resp=_gresp([SimpleNamespace(inline_data=None, text="sorry")]))
    with pytest.raises(ProviderError) as e:
        await a.generate(model="gemini-3.1-flash-image", prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.MALFORMED_OUTPUT


@pytest.mark.parametrize(
    "resp",
    [_gresp([], finish="SAFETY"), _gresp([_img_part()], finish="PROHIBITED_CONTENT"), _gresp([], block="SAFETY")],
)
async def test_gemini_blocks_are_safety_refusals(resp):
    a, _ = _gemini_adapter(resp=resp)
    with pytest.raises(ProviderError) as e:
        await a.generate(model="gemini-3.1-flash-image", prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.SAFETY_REFUSAL


# ---------------------------------------------------------------- Router
class _Fake(ImageAdapter):
    def __init__(self, name, *, result=None, exc=None):
        self.name = name
        self._result, self._exc = result, exc
        self.calls = 0

    async def generate(self, *, model, prompt, aspect, timeout_seconds):
        self.calls += 1
        if self._exc:
            raise self._exc
        return self._result or ImageResult(data=_PNG, mime_type="image/png", model=model, request_id=None)


def _router(*adapters):
    return ImageRouter(
        plans=[ImagePlan(adapter=a, model="m") for a in adapters], per_provider_seconds=5, chain_seconds=10
    )


async def test_router_no_plans_is_no_provider():
    with pytest.raises(ProviderError) as e:
        await _router().run(prompt="p", aspect="square")
    assert e.value.kind is AIErrorKind.NO_PROVIDER


async def test_router_transport_failure_falls_through_to_next_provider():
    a = _Fake("OPENAI", exc=ProviderError(AIErrorKind.SERVER_ERROR))
    b = _Fake("GEMINI")
    res = await _router(a, b).run(prompt="p", aspect="square")
    assert res.provider == "GEMINI" and res.attempts == 2 and (a.calls, b.calls) == (1, 1)


async def test_router_unsupported_capability_is_skipped_never_retried():
    a = _Fake("OPENAI", exc=ProviderError(AIErrorKind.UNSUPPORTED_CAPABILITY))
    b = _Fake("GEMINI")
    assert is_provider_skip(AIErrorKind.UNSUPPORTED_CAPABILITY)
    res = await _router(a, b).run(prompt="p", aspect="square")
    assert res.provider == "GEMINI" and a.calls == 1


async def test_router_safety_refusal_is_terminal_no_fallback():
    a = _Fake("OPENAI", exc=ProviderError(AIErrorKind.SAFETY_REFUSAL))
    b = _Fake("GEMINI")
    with pytest.raises(ProviderError) as e:
        await _router(a, b).run(prompt="p", aspect="square")
    assert e.value.kind is AIErrorKind.SAFETY_REFUSAL and b.calls == 0


async def test_router_output_rejection_allows_exactly_one_more_provider():
    a, b, c = _Fake("OPENAI"), _Fake("GEMINI"), _Fake("XAI")

    def reject(_res):
        raise AIOutputRejected(reason="blank")

    with pytest.raises(ProviderError) as e:
        await _router(a, b, c).run(prompt="p", aspect="square", validate=reject)
    assert e.value.kind is AIErrorKind.VALIDATION_ERROR
    assert (a.calls, b.calls, c.calls) == (1, 1, 0)  # bounded: no third attempt


async def test_router_chain_exhaustion_raises_last_error_without_loop():
    a = _Fake("OPENAI", exc=ProviderError(AIErrorKind.RATE_LIMITED))
    b = _Fake("GEMINI", exc=ProviderError(AIErrorKind.TIMEOUT))
    with pytest.raises(ProviderError) as e:
        await _router(a, b).run(prompt="p", aspect="square")
    assert e.value.kind is AIErrorKind.TIMEOUT and (a.calls, b.calls) == (1, 1)


# ---------------------------------------------------------------- Config
def _entries():
    return [
        ProviderConfigEntry("XAI", "grok-x", True, 0, "xk"),
        ProviderConfigEntry("OPENAI", "gpt-text", True, 1, "ok"),
        ProviderConfigEntry("GEMINI", "gem-text", True, 2, "gk"),
    ]


def test_capability_model():
    assert provider_supports_images("OPENAI") and provider_supports_images("GEMINI")
    assert not provider_supports_images("XAI") and not provider_supports_images("NOPE")


def test_build_image_router_skips_unsupported_and_unmodelled_providers_and_never_uses_text_model():
    seen = []

    def factory(provider, key):
        seen.append(provider)
        if not provider_supports_images(provider):
            raise ProviderError(AIErrorKind.UNSUPPORTED_CAPABILITY, provider=provider)
        return _Fake(provider)

    r = build_image_router(
        _entries(), models={"OPENAI": "gpt-image-1", "XAI": "grok-img"},
        per_provider_seconds=5, chain_seconds=10, adapter_factory=factory,
    )
    assert [p.model for p in r._plans] == ["gpt-image-1"]  # GEMINI unmodelled; text models unused


def test_build_image_router_default_factory_marks_xai_unsupported_not_faked():
    r = build_image_router(
        _entries(), models={"XAI": "grok-img"}, per_provider_seconds=5, chain_seconds=10
    )
    assert r._plans == []


def test_has_usable_image_provider():
    assert has_usable_image_provider(_entries(), {"GEMINI": "gemini-2.5-flash-image"})
    assert not has_usable_image_provider(_entries(), {"XAI": "x"})
    assert not has_usable_image_provider(_entries(), {})
    disabled = [ProviderConfigEntry("OPENAI", "m", False, 0, "k")]
    assert not has_usable_image_provider(disabled, {"OPENAI": "gpt-image-1"})


# ======================================================================
# GMB-10D.3: the static image-model catalog + adapter family/path guards
# ======================================================================
from sendlo_ai import (  # noqa: E402
    IMAGE_CAPABLE_PROVIDERS,
    IMAGE_MODEL_CATALOG,
    image_catalog_as_dicts,
    image_model_spec,
    image_models_for,
    is_supported_image_model,
)
from sendlo_ai.image_catalog import FAMILY_GEMINI_IMAGE, FAMILY_OPENAI_GPT_IMAGE, MODEL_ID_RE  # noqa: E402

_OPENAI_MODELS = ["gpt-image-2.5-sunburst", "gpt-image-2.5-flare"]
_GEMINI_MODELS = ["gemini-3.1-flash-image", "gemini-3.1-flash-lite-image", "gemini-3-pro-image"]


def test_catalog_lists_exactly_the_verified_current_models_per_provider():
    assert [m.model for m in image_models_for("OPENAI")] == _OPENAI_MODELS
    assert [m.model for m in image_models_for("gemini")] == _GEMINI_MODELS  # provider matched case-insensitively
    assert len(IMAGE_MODEL_CATALOG) == 5
    assert all(m.capability == "image" for m in IMAGE_MODEL_CATALOG)


def test_catalog_excludes_legacy_and_shutdown_models():
    for legacy in ("gpt-image-1", "gpt-image-1-mini", "dall-e-3", "dall-e-2", "gemini-2.5-flash-image"):
        assert not any(is_supported_image_model(p, legacy) for p in ("OPENAI", "GEMINI"))


def test_catalog_providers_are_all_image_capable_and_models_are_well_formed():
    assert {m.provider for m in IMAGE_MODEL_CATALOG} <= set(IMAGE_CAPABLE_PROVIDERS)
    assert "XAI" not in {m.provider for m in IMAGE_MODEL_CATALOG}
    for m in IMAGE_MODEL_CATALOG:
        assert MODEL_ID_RE.fullmatch(m.model) and m.label and len(m.model) <= 100


@pytest.mark.parametrize(
    "provider,model",
    [
        ("OPENAI", "gemini-3.1-flash-image"),  # another provider's model
        ("GEMINI", "gpt-image-2.5-flare"),
        ("OPENAI", "gpt-4o"),  # a text-only model
        ("OPENAI", "gpt-image-2.5-FLARE"),  # ids are case-sensitive
        ("OPENAI", "gpt-image-2.5-flare "),  # no silent trimming
        ("XAI", "gpt-image-2.5-flare"),
        ("OPENAI", ""),
        ("", "gpt-image-2.5-flare"),
        ("OPENAI", "../../gpt-image-2.5-flare"),
        ("GEMINI", "gemini-3.1-flash-image/../../v1/other"),
        ("OPENAI", None),
        (None, "gpt-image-2.5-flare"),
    ],
)
def test_unsupported_provider_model_pairs_are_rejected(provider, model):
    assert is_supported_image_model(provider, model) is False


def test_catalog_serialises_provider_first_for_a_dropdown_and_carries_nothing_secret():
    data = image_catalog_as_dicts()
    assert [d["provider"] for d in data] == ["OPENAI", "GEMINI"]
    assert [m["model"] for m in data[0]["models"]] == _OPENAI_MODELS
    flat = repr(data).lower()
    assert "key" not in flat and "secret" not in flat and "token" not in flat


def test_model_id_pattern_blocks_path_and_url_syntax():
    for bad in ("a/b", "../x", "x?y=1", "x#f", "gemini 3", "gemini\n3", "GEMINI-3", "-x", "x" * 101, ""):
        assert not MODEL_ID_RE.fullmatch(bad)


# ---- every catalog model is actually callable by its adapter --------------
@pytest.mark.parametrize("model", _OPENAI_MODELS)
async def test_every_openai_catalog_model_gets_the_gpt_image_request_shape(model):
    spec = image_model_spec("OPENAI", model)
    assert spec.family == FAMILY_OPENAI_GPT_IMAGE
    a, seen = _openai_adapter(resp=_resp(base64.b64encode(_PNG).decode(), "jpeg"))
    out = await a.generate(model=model, prompt="p", aspect="landscape", timeout_seconds=30)
    assert seen["model"] == model and seen["size"] == "1536x1024" and seen["output_format"] == "jpeg"
    assert "response_format" not in seen and seen["n"] == 1
    assert out.data == _PNG


@pytest.mark.parametrize("model", _GEMINI_MODELS)
async def test_every_gemini_catalog_model_passes_the_adapter_guard_and_reaches_the_sdk_unaltered(model):
    spec = image_model_spec("GEMINI", model)
    assert spec.family == FAMILY_GEMINI_IMAGE
    a, seen = _gemini_adapter(resp=_gresp([_img_part()]))
    out = await a.generate(model=model, prompt="p", aspect="landscape", timeout_seconds=30)
    assert seen["model"] == model and seen["config"].image_config.aspect_ratio == "3:2"
    assert out.data == _PNG


@pytest.mark.parametrize(
    "bad_model",
    ["gpt-4o", "gemini-3.1-flash-image", "o3-mini", "text-embedding-3-small", "", "GPT-IMAGE-2.5-FLARE"],
)
async def test_openai_adapter_refuses_an_unsupported_model_family_before_any_network_call(bad_model):
    a, seen = _openai_adapter(resp=_resp(base64.b64encode(_PNG).decode()))
    with pytest.raises(ProviderError) as e:
        await a.generate(model=bad_model, prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.MODEL_UNAVAILABLE and seen == {}  # nothing was sent


@pytest.mark.parametrize(
    "bad_model",
    ["../../v1/other", "gemini-3/../x", "gemini-3?key=1", "gpt-image-2.5-flare", "gemini 3", "gemini-" + "x" * 100, "", "GEMINI-3-PRO-IMAGE"],
)
async def test_gemini_adapter_refuses_unsafe_or_foreign_model_ids_before_any_network_call(bad_model):
    a, seen = _gemini_adapter(resp=_gresp([_img_part()]))
    with pytest.raises(ProviderError) as e:
        await a.generate(model=bad_model, prompt="p", aspect="square", timeout_seconds=5)
    assert e.value.kind is AIErrorKind.MODEL_UNAVAILABLE and seen == {}
    assert not bad_model or bad_model not in e.value.detail  # never echoes the attempted id


async def test_router_routes_each_provider_to_its_own_centrally_chosen_model():
    calls = []

    class _Rec(_Fake):
        async def generate(self, *, model, prompt, aspect, timeout_seconds):
            calls.append((self.name, model))
            return await super().generate(model=model, prompt=prompt, aspect=aspect, timeout_seconds=timeout_seconds)

    plans = [ImagePlan(_Rec("OPENAI", exc=ProviderError(AIErrorKind.RATE_LIMITED)), "gpt-image-2.5-flare"),
             ImagePlan(_Rec("GEMINI"), "gemini-3-pro-image")]
    res = await ImageRouter(plans=plans, per_provider_seconds=5, chain_seconds=10).run(prompt="p", aspect="square")
    assert calls == [("OPENAI", "gpt-image-2.5-flare"), ("GEMINI", "gemini-3-pro-image")]
    assert (res.provider, res.model) == ("GEMINI", "gemini-3-pro-image")


def test_build_image_router_maps_a_central_provider_model_chain_and_skips_xai():
    entries = [ProviderConfigEntry("OPENAI", "irrelevant-text-model", True, 2, "k1"),
               ProviderConfigEntry("XAI", "grok", True, 1, "k2"),
               ProviderConfigEntry("GEMINI", "irrelevant", True, 3, "k3")]
    models = {"OPENAI": "gpt-image-2.5-sunburst", "GEMINI": "gemini-3.1-flash-lite-image"}
    r = build_image_router(entries, models=models, per_provider_seconds=5, chain_seconds=10)
    assert [(p.provider, p.model) for p in r._plans] == [
        ("OPENAI", "gpt-image-2.5-sunburst"), ("GEMINI", "gemini-3.1-flash-lite-image")]


async def test_router_terminal_output_rejection_never_tries_another_provider():
    """GMB-12G-1: the shared `terminal` flag means the same thing for images."""
    a, b = _Fake("OPENAI"), _Fake("GEMINI")

    def reject(_res):
        raise AIOutputRejected(reason="input_caused", terminal=True)

    with pytest.raises(ProviderError) as e:
        await _router(a, b).run(prompt="p", aspect="square", validate=reject)
    assert e.value.kind is AIErrorKind.VALIDATION_ERROR and (a.calls, b.calls) == (1, 0)
