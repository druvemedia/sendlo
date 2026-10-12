"""`ProviderRouter` fallback / deadline behaviour, with fake adapters (no
SDK, no network). Covers the locked policy end to end.

Ported verbatim (AI-COMMON-1) from review-service's `tests/test_ai_router.py`
— only the import paths changed (`app.services.ai.*` -> `sendlo_ai.*`).
"""

import asyncio

import pytest

from sendlo_ai.errors import AIErrorKind, AIOutputRejected, ProviderError
from sendlo_ai.providers.base import AdapterResult
from sendlo_ai.router import ProviderPlan, ProviderRouter

pytestmark = pytest.mark.asyncio


def _ok(text="a grounded review about the haircut and the value", *, model="m") -> AdapterResult:
    return AdapterResult(
        text=text, parsed=None, model=model, prompt_tokens=10, completion_tokens=20,
        finish_reason="stop", request_id="req-1",
    )


class _FakeAdapter:
    def __init__(self, name, *, outcomes):
        self.name = name
        self._outcomes = list(outcomes)
        self.calls = 0
        self.timeouts_seen: list[float] = []

    async def complete(self, *, model, system, user, max_output_tokens, timeout_seconds, json_schema=None):
        self.calls += 1
        self.timeouts_seen.append(timeout_seconds)
        outcome = self._outcomes[min(self.calls - 1, len(self._outcomes) - 1)]
        if isinstance(outcome, tuple) and outcome[0] == "sleep":
            await asyncio.sleep(outcome[1])
            return _ok(model=model)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _router(*plans, per=15.0, chain=45.0):
    return ProviderRouter(
        plans=[ProviderPlan(adapter=a, model=m) for a, m in plans],
        per_provider_seconds=per,
        chain_seconds=chain,
    )


async def _run(router, *, validate=None):
    return await router.run(
        system="s", user="u", max_output_tokens=100, json_schema=None, validate=validate
    )


# ----------------------------------------------------------------------
async def test_default_provider_success_no_fallback():
    a = _FakeAdapter("OPENAI", outcomes=[_ok()])
    b = _FakeAdapter("GEMINI", outcomes=[_ok()])
    rr = await _run(_router((a, "gpt-x"), (b, "gem-y")))
    assert rr.provider == "OPENAI" and rr.attempts == 1
    assert a.calls == 1 and b.calls == 0


async def test_priority_ordering_is_respected():
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok()])
    rr = await _run(_router((a, "x"), (b, "y")))
    assert rr.provider == "GEMINI" and rr.attempts == 2


@pytest.mark.parametrize(
    "kind",
    [
        AIErrorKind.TIMEOUT, AIErrorKind.CONNECTION_ERROR, AIErrorKind.RATE_LIMITED,
        AIErrorKind.SERVER_ERROR, AIErrorKind.PROVIDER_UNAVAILABLE,
    ],
)
async def test_transient_error_falls_back(kind):
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(kind, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok()])
    rr = await _run(_router((a, "x"), (b, "y")))
    assert rr.provider == "GEMINI"


@pytest.mark.parametrize(
    "kind",
    [AIErrorKind.MODEL_UNAVAILABLE, AIErrorKind.AUTHENTICATION_ERROR, AIErrorKind.CONFIGURATION_ERROR],
)
async def test_provider_config_error_skips_that_provider_and_continues(kind):
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(kind, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok()])
    rr = await _run(_router((a, "x"), (b, "y")))
    assert rr.provider == "GEMINI"
    assert a.calls == 1  # tried once, never retried


@pytest.mark.parametrize("kind", [AIErrorKind.SAFETY_REFUSAL, AIErrorKind.INVALID_REQUEST])
async def test_terminal_error_stops_immediately_no_fallback(kind):
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(kind, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok()])
    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y")))
    assert exc.value.kind is kind
    assert b.calls == 0


async def test_output_validation_failure_allows_exactly_one_fallback_then_stops():
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad-a")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok("bad-b")])
    c = _FakeAdapter("XAI", outcomes=[_ok("good-c")])

    def _always_reject(_res):
        raise AIOutputRejected(reason="nope")

    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y"), (c, "z")), validate=_always_reject)
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR
    assert a.calls == 1 and b.calls == 1 and c.calls == 0  # C never reached


async def test_output_validation_failure_then_valid_fallback_succeeds():
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok("this is a valid grounded review")])
    seen = {"n": 0}

    def _reject_first(_res):
        seen["n"] += 1
        if seen["n"] == 1:
            raise AIOutputRejected(reason="first is bad")

    rr = await _run(_router((a, "x"), (b, "y")), validate=_reject_first)
    assert rr.provider == "GEMINI"


async def test_transient_after_output_fallback_used_stops():
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad")])
    b = _FakeAdapter("GEMINI", outcomes=[ProviderError(AIErrorKind.SERVER_ERROR, provider="GEMINI")])
    c = _FakeAdapter("XAI", outcomes=[_ok("good")])

    def _reject_first(_res):
        raise AIOutputRejected(reason="bad")

    with pytest.raises(ProviderError):
        await _run(_router((a, "x"), (b, "y"), (c, "z")), validate=_reject_first)
    assert c.calls == 0  # one output-fallback was spent on B; C is never tried


async def test_all_providers_fail_raises_last_error():
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[ProviderError(AIErrorKind.SERVER_ERROR, provider="GEMINI")])
    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y")))
    assert exc.value.kind is AIErrorKind.SERVER_ERROR


async def test_empty_plan_list_raises_no_provider():
    with pytest.raises(ProviderError) as exc:
        await _run(_router())
    assert exc.value.kind is AIErrorKind.NO_PROVIDER


async def test_one_logical_attempt_per_provider_no_internal_retry():
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[ProviderError(AIErrorKind.RATE_LIMITED, provider="GEMINI")])
    c = _FakeAdapter("XAI", outcomes=[_ok()])
    rr = await _run(_router((a, "x"), (b, "y"), (c, "z")))
    assert (a.calls, b.calls, c.calls) == (1, 1, 1)
    assert rr.attempts == 3


async def test_deadline_remaining_budget_shrinks_for_later_providers():
    # A burns ~1.5s of a 4s chain; B must get the *remaining* budget
    # (~2.5s), not a fresh `per` (3s).
    a = _FakeAdapter("OPENAI", outcomes=[("sleep", 1.5)])
    b = _FakeAdapter("GEMINI", outcomes=[_ok()])
    calls = {"n": 0}

    def _reject_first(_res):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AIOutputRejected(reason="bad")  # force the one output fallback onto B

    await _run(_router((a, "x"), (b, "y"), per=3.0, chain=4.0), validate=_reject_first)
    assert 1.5 < b.timeouts_seen[0] < 3.0  # shrunken remaining budget, not a fresh `per`


async def test_whole_chain_deadline_is_enforced():
    a = _FakeAdapter("OPENAI", outcomes=[("sleep", 5.0)])
    b = _FakeAdapter("GEMINI", outcomes=[("sleep", 5.0)])
    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y"), per=1.0, chain=1.5))
    assert exc.value.kind is AIErrorKind.TIMEOUT
    assert b.calls == 0  # chain deadline was hit before B could be tried


# ----------------------------------------------------------------------
# GMB-12G-1: an input-caused (terminal) rejection never spends the fallback
# ----------------------------------------------------------------------
async def test_terminal_output_rejection_stops_without_a_second_provider():
    a = _FakeAdapter("OPENAI", outcomes=[_ok("unrelated")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok("unrelated too")])

    def _reject_terminal(_res):
        raise AIOutputRejected(reason="unrelated_topic", terminal=True)

    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y")), validate=_reject_terminal)
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR
    assert exc.value.detail == "unrelated_topic" and exc.value.provider == "OPENAI"
    assert a.calls == 1 and b.calls == 0  # exactly one provider call


async def test_non_terminal_rejection_keeps_the_one_fallback_by_default():
    assert AIOutputRejected(reason="x").terminal is False
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok("bad too")])

    def _reject(_res):
        raise AIOutputRejected(reason="unsupported_service")

    with pytest.raises(ProviderError):
        await _run(_router((a, "x"), (b, "y")), validate=_reject)
    assert a.calls == 1 and b.calls == 1  # unchanged: one extra provider


async def test_terminal_rejection_on_the_fallback_provider_also_stops():
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok("unrelated")])
    c = _FakeAdapter("XAI", outcomes=[_ok("good")])
    seen = {"n": 0}

    def _validate(_res):
        seen["n"] += 1
        raise AIOutputRejected(reason="unsupported_offer" if seen["n"] == 1 else "unrelated_topic",
                               terminal=seen["n"] > 1)

    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y"), (c, "z")), validate=_validate)
    assert exc.value.detail == "unrelated_topic" and c.calls == 0


# ----------------------------------------------------------------------
# GMB-13A (F-3): `will_fallback` is a log field only, and reports a fallback
# only when the chain actually has another plan after the failing one.
# ----------------------------------------------------------------------
def _capture(monkeypatch) -> list[tuple[str, dict]]:
    from sendlo_ai import router as router_module

    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(router_module.logger, "warning", lambda event, extra=None, **_: logged.append((event, extra)))
    return logged


def _reject(_res):
    raise AIOutputRejected(reason="unsupported_service")


async def test_single_provider_validation_rejection_logs_no_fallback(monkeypatch):
    logged = _capture(monkeypatch)
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad")])
    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x")), validate=_reject)
    assert exc.value.kind is AIErrorKind.VALIDATION_ERROR and a.calls == 1
    rejected = [extra for event, extra in logged if event == "ai_router.output_rejected"]
    assert [e["will_fallback"] for e in rejected] == [False]
    exhausted = [extra for event, extra in logged if event == "ai_router.chain_exhausted"]
    assert exhausted[0]["attempts"] == 1


async def test_multiple_providers_validation_rejection_logs_the_fallback_that_happens(monkeypatch):
    logged = _capture(monkeypatch)
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad-a")])
    b = _FakeAdapter("GEMINI", outcomes=[_ok("bad-b")])
    with pytest.raises(ProviderError):
        await _run(_router((a, "x"), (b, "y")), validate=_reject)
    assert (a.calls, b.calls) == (1, 1)  # control flow unchanged: exactly one fallback
    rejected = [(extra["provider"], extra["will_fallback"]) for event, extra in logged
                if event == "ai_router.output_rejected"]
    assert rejected == [("OPENAI", True)]
    assert [extra["provider"] for event, extra in logged if event == "ai_router.output_rejected_final"] == ["GEMINI"]


async def test_transient_failure_on_the_last_plan_logs_no_fallback(monkeypatch):
    logged = _capture(monkeypatch)
    a = _FakeAdapter("OPENAI", outcomes=[ProviderError(AIErrorKind.RATE_LIMITED, provider="OPENAI")])
    b = _FakeAdapter("GEMINI", outcomes=[ProviderError(AIErrorKind.SERVER_ERROR, provider="GEMINI")])
    with pytest.raises(ProviderError):
        await _run(_router((a, "x"), (b, "y")))
    assert (a.calls, b.calls) == (1, 1)
    failed = [(extra["provider"], extra["will_fallback"]) for event, extra in logged
              if event == "ai_router.provider_failed"]
    assert failed == [("OPENAI", True), ("GEMINI", False)]


async def test_timeout_after_the_output_fallback_logs_no_fallback(monkeypatch):
    logged = _capture(monkeypatch)
    a = _FakeAdapter("OPENAI", outcomes=[_ok("bad")])
    b = _FakeAdapter("GEMINI", outcomes=[("sleep", 5)])
    c = _FakeAdapter("XAI", outcomes=[_ok("good")])
    with pytest.raises(ProviderError) as exc:
        await _run(_router((a, "x"), (b, "y"), (c, "z"), per=1.0, chain=10.0), validate=_reject)
    assert exc.value.kind is AIErrorKind.TIMEOUT and c.calls == 0
    failed = [extra["will_fallback"] for event, extra in logged if event == "ai_router.provider_failed"]
    assert failed == [False]
