"""Provider adapter unit tests.

No network, no paid calls. Each adapter is built with a dummy key and its
SDK client swapped for a fake, OR fed bare SDK exception instances to
exercise `_map_exception`. Asserts:

  * success -> `AdapterResult` with normalised finish_reason + token usage
  * structured-output request -> `response_format` / `response_json_schema`
    wired, JSON parsed into `.parsed`
  * malformed / empty output -> `ProviderError(MALFORMED_OUTPUT)`
  * safety / content refusal -> `ProviderError(SAFETY_REFUSAL)` (terminal)
  * every SDK failure class -> the right `AIErrorKind`
  * `ProviderError.detail` never carries `str(sdk_exc)` (no key / body leak)

Ported verbatim (AI-COMMON-1) from review-service's
`tests/test_ai_provider_adapters.py` — only the import paths changed
(`app.services.ai.*` -> `sendlo_ai.*`).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

openai = pytest.importorskip("openai")
genai_errors = pytest.importorskip("google.genai.errors")

from sendlo_ai.errors import AIErrorKind, ProviderError
from sendlo_ai.providers.gemini_adapter import GeminiAdapter
from sendlo_ai.providers.openai_adapter import OpenAIAdapter, XAIAdapter

pytestmark = pytest.mark.asyncio

_LEAK = "sk-secret-KEY-material plus a whole request body here"


def _bare(cls, **attrs):
    """An instance that satisfies `isinstance` without running the SDK
    exception ctor (which wants a real httpx request/response)."""
    exc = cls.__new__(cls)
    exc.args = (_LEAK,)
    for k, v in attrs.items():
        setattr(exc, k, v)
    return exc


# ======================================================================
# OpenAI  (shared transport for XAIAdapter)
# ======================================================================
class _FakeChat:
    def __init__(self, *, result=None, exc=None):
        self._result, self._exc = result, exc
        self.last_kwargs = None
        self.completions = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.last_kwargs = kwargs
        if self._exc is not None:
            raise self._exc
        return self._result


def _oai_resp(content, *, finish="stop", model="gpt-x"):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content=content), finish_reason=finish
        )],
        usage=SimpleNamespace(prompt_tokens=13, completion_tokens=27),
        model=model,
        id="resp_abc123",
    )


def _oai(*, result=None, exc=None):
    a = OpenAIAdapter(api_key="sk-test-DUMMY")
    a._client = SimpleNamespace(chat=_FakeChat(result=result, exc=exc))
    return a


async def test_openai_success_maps_to_adapter_result():
    a = _oai(result=_oai_resp("A calm, grounded review of the haircut."))
    r = await a.complete(model="gpt-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert r.text == "A calm, grounded review of the haircut."
    assert r.finish_reason == "stop"
    assert (r.prompt_tokens, r.completion_tokens) == (13, 27)
    assert r.request_id == "resp_abc123"
    assert r.parsed is None


async def test_openai_structured_output_wires_response_format_and_parses():
    schema = {"type": "object", "properties": {"questions": {"type": "array"}}}
    a = _oai(result=_oai_resp('{"questions": []}'))
    r = await a.complete(model="gpt-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0, json_schema=schema)
    rf = a._client.chat.last_kwargs["response_format"]
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["schema"] is schema
    assert rf["json_schema"]["strict"] is True
    assert r.parsed == {"questions": []}


async def test_openai_non_object_json_is_malformed():
    a = _oai(result=_oai_resp("[1, 2, 3]"))
    with pytest.raises(ProviderError) as exc:
        await a.complete(model="gpt-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0, json_schema={"type": "object"})
    assert exc.value.kind is AIErrorKind.MALFORMED_OUTPUT


async def test_openai_content_filter_is_safety_refusal():
    a = _oai(result=_oai_resp("", finish="content_filter"))
    with pytest.raises(ProviderError) as exc:
        await a.complete(model="gpt-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert exc.value.kind is AIErrorKind.SAFETY_REFUSAL


async def test_openai_no_choices_is_malformed():
    a = _oai(result=SimpleNamespace(choices=[], usage=None, model="gpt-x", id="x"))
    with pytest.raises(ProviderError) as exc:
        await a.complete(model="gpt-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert exc.value.kind is AIErrorKind.MALFORMED_OUTPUT


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_bare(openai.APITimeoutError), AIErrorKind.TIMEOUT),
        (_bare(openai.APIConnectionError), AIErrorKind.CONNECTION_ERROR),
        (_bare(openai.RateLimitError, status_code=429), AIErrorKind.RATE_LIMITED),
        (_bare(openai.AuthenticationError, status_code=401), AIErrorKind.AUTHENTICATION_ERROR),
        (_bare(openai.PermissionDeniedError, status_code=403), AIErrorKind.AUTHENTICATION_ERROR),
        (_bare(openai.NotFoundError, status_code=404), AIErrorKind.MODEL_UNAVAILABLE),
        (_bare(openai.UnprocessableEntityError, status_code=422), AIErrorKind.INVALID_REQUEST),
        (_bare(openai.BadRequestError, status_code=400), AIErrorKind.MODEL_UNAVAILABLE),
        (_bare(openai.InternalServerError, status_code=500), AIErrorKind.SERVER_ERROR),
        (_bare(openai.APIStatusError, status_code=429), AIErrorKind.RATE_LIMITED),
        (_bare(openai.APIStatusError, status_code=503), AIErrorKind.PROVIDER_UNAVAILABLE),
        (_bare(openai.APIStatusError, status_code=500), AIErrorKind.SERVER_ERROR),
        (_bare(openai.APIStatusError, status_code=401), AIErrorKind.AUTHENTICATION_ERROR),
        (_bare(openai.APIStatusError, status_code=404), AIErrorKind.MODEL_UNAVAILABLE),
        (_bare(openai.APIError), AIErrorKind.PROVIDER_UNAVAILABLE),
        (ValueError("nope"), AIErrorKind.UNKNOWN),
    ],
)
async def test_openai_exception_mapping(exc, expected):
    a = _oai(exc=exc)
    with pytest.raises(ProviderError) as got:
        await a.complete(model="gpt-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert got.value.kind is expected
    assert got.value.provider == "OPENAI"
    # detail is a status phrase or the exception class name — never str(exc)
    assert _LEAK not in got.value.detail
    assert _LEAK not in str(got.value)


async def test_xai_adapter_identity_and_base_url():
    a = XAIAdapter(api_key="xai-DUMMY")
    assert a.name == "XAI"
    assert "x.ai" in str(a._client.base_url)
    # it still normalises OpenAI-wire exceptions
    a._client = SimpleNamespace(chat=_FakeChat(exc=_bare(openai.RateLimitError, status_code=429)))
    with pytest.raises(ProviderError) as exc:
        await a.complete(model="grok-x", system="s", user="u", max_output_tokens=50,
                         timeout_seconds=5.0)
    assert exc.value.kind is AIErrorKind.RATE_LIMITED
    assert exc.value.provider == "XAI"


# ======================================================================
# Gemini
# ======================================================================
class _FakeGenAIModels:
    def __init__(self, *, result=None, exc=None):
        self._result, self._exc = result, exc
        self.last = None

    async def generate_content(self, *, model, contents, config):
        self.last = SimpleNamespace(model=model, contents=contents, config=config)
        if self._exc is not None:
            raise self._exc
        return self._result


def _gem_resp(text, *, finish="STOP", model="gemini-x"):
    return SimpleNamespace(
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name=finish))],
        text=text,
        usage_metadata=SimpleNamespace(prompt_token_count=9, candidates_token_count=17),
        model_version=model,
        response_id="gem_req_1",
    )


def _gem(*, result=None, exc=None):
    a = GeminiAdapter(api_key="gem-DUMMY")
    models = _FakeGenAIModels(result=result, exc=exc)
    a._client = SimpleNamespace(aio=SimpleNamespace(models=models))
    return a


async def test_gemini_success_maps_to_adapter_result():
    a = _gem(result=_gem_resp("A grounded review about the salon visit."))
    r = await a.complete(model="gemini-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert r.text == "A grounded review about the salon visit."
    assert r.finish_reason == "stop"
    assert (r.prompt_tokens, r.completion_tokens) == (9, 17)
    assert r.request_id == "gem_req_1"


async def test_gemini_disables_sdk_retries_and_sets_timeout():
    # One HTTP call per logical attempt — SDK retry explicitly off.
    a = _gem(result=_gem_resp("ok"))
    await a.complete(model="gemini-x", system="s", user="u", max_output_tokens=100,
                     timeout_seconds=7.0)
    http_opts = a._client.aio.models.last.config.http_options
    assert http_opts.retry_options is not None
    assert http_opts.retry_options.attempts == 1  # tenacity stop_after_attempt(1) => no retry
    assert http_opts.timeout == 7000  # provider budget, in ms


async def test_gemini_structured_output_wires_schema_and_parses():
    schema = {"type": "object", "properties": {"questions": {"type": "array"}}}
    a = _gem(result=_gem_resp('{"questions": []}'))
    r = await a.complete(model="gemini-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0, json_schema=schema)
    cfg = a._client.aio.models.last.config
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_json_schema is schema
    assert r.parsed == {"questions": []}


async def test_gemini_empty_text_is_malformed():
    a = _gem(result=_gem_resp(""))
    with pytest.raises(ProviderError) as exc:
        await a.complete(model="gemini-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert exc.value.kind is AIErrorKind.MALFORMED_OUTPUT


@pytest.mark.parametrize("finish", ["SAFETY", "RECITATION", "PROHIBITED_CONTENT"])
async def test_gemini_safety_finish_is_refusal(finish):
    a = _gem(result=_gem_resp("blocked", finish=finish))
    with pytest.raises(ProviderError) as exc:
        await a.complete(model="gemini-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert exc.value.kind is AIErrorKind.SAFETY_REFUSAL


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError(), AIErrorKind.TIMEOUT),
        (_bare(genai_errors.ServerError, code=503), AIErrorKind.PROVIDER_UNAVAILABLE),
        (_bare(genai_errors.ServerError, code=500), AIErrorKind.SERVER_ERROR),
        (_bare(genai_errors.ClientError, code=429), AIErrorKind.RATE_LIMITED),
        (_bare(genai_errors.ClientError, code=401), AIErrorKind.AUTHENTICATION_ERROR),
        (_bare(genai_errors.ClientError, code=404), AIErrorKind.MODEL_UNAVAILABLE),
        (_bare(genai_errors.ClientError, code=400), AIErrorKind.MODEL_UNAVAILABLE),
        (_bare(genai_errors.ClientError, code=418), AIErrorKind.INVALID_REQUEST),
        (_bare(genai_errors.APIError, code=None), AIErrorKind.PROVIDER_UNAVAILABLE),
        (ConnectionError("down"), AIErrorKind.CONNECTION_ERROR),
        (ValueError("nope"), AIErrorKind.UNKNOWN),
    ],
)
async def test_gemini_exception_mapping(exc, expected):
    a = _gem(exc=exc)
    with pytest.raises(ProviderError) as got:
        await a.complete(model="gemini-x", system="s", user="u", max_output_tokens=100,
                         timeout_seconds=5.0)
    assert got.value.kind is expected
    assert got.value.provider == "GEMINI"
    assert _LEAK not in got.value.detail
    assert _LEAK not in str(got.value)
