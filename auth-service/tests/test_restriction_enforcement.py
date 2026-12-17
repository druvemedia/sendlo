"""Audit AD-05: the check auth-service makes before it accepts a new deletion request. Every request is answered
in-process (`httpx.MockTransport`); no database. The routes that use it: `test_account_deletion_api.py`."""

import asyncio
import logging

import httpx
import pytest

import app.services.restriction_enforcement as module
from app.core.config import get_settings
from app.services.restriction_enforcement import AccountDeletionUnavailableException, RestrictionEnforcementCheck
from sendlo_shared.account_restriction_workers import (
    ENFORCEMENT_VERSION,
    REQUIRED_WORKERS,
    RESTRICTION_GATED_SERVICES,
)

pytestmark = pytest.mark.asyncio


def status(service: str, /, **over) -> dict:
    return {"service": service, "enabled": True, "ready": True, "enforcement_version": ENFORCEMENT_VERSION,
            "max_staleness_seconds": 60.0, "workers": [{"worker": w, "state": "ok"} for w in REQUIRED_WORKERS[service]], **over}


@pytest.fixture
def services(monkeypatch):
    """Seven services that confirm, each answering through `answers[service]` when set."""
    answers: dict = {}
    seen: dict[str, httpx.Request] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        service = request.url.host
        seen[service] = request
        answer = answers.get(service, status(service))
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return await answer()
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json={"data": answer})

    real = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return answers, seen


def _check() -> RestrictionEnforcementCheck:
    return RestrictionEnforcementCheck(get_settings())


async def test_all_seven_services_are_asked_and_confirming(services):
    _, seen = services
    await _check().require_confirmed()
    assert set(seen) == set(RESTRICTION_GATED_SERVICES) and len(seen) == 7
    for request in seen.values():
        assert request.url.path == "/api/v1/internal/account-restrictions/status"
        assert request.headers["Authorization"] == f"Bearer {get_settings().admin_service_credential}"
        assert not request.url.params  # nothing about the user leaves auth-service


async def _never():
    await asyncio.sleep(60)


@pytest.mark.parametrize("service", list(RESTRICTION_GATED_SERVICES))
@pytest.mark.parametrize("answer", [
    pytest.param({"enabled": False}, id="enforcement-disabled"),
    pytest.param({"ready": False}, id="not-ready"),
    pytest.param({"workers": None}, id="does-not-report-workers"),
    pytest.param({"service": None}, id="no-service-name"),
    pytest.param({"service": ""}, id="empty-service-name"),
    pytest.param({"service": "admin-service"}, id="another-service"),
    pytest.param(httpx.ConnectError("refused"), id="unreachable"),
    pytest.param(404, id="no-status-route"),
    pytest.param(401, id="credential-rejected"),
    pytest.param(500, id="server-error"),
    pytest.param("not json", id="unreadable"),
])
async def test_one_service_that_does_not_confirm_is_enough_to_refuse(services, caplog, service, answer):
    answers, _ = services
    if isinstance(answer, dict):
        answer = status(service, **answer)
    elif isinstance(answer, int):
        answer = httpx.Response(answer, json={"success": False})
    elif isinstance(answer, str):
        answer = httpx.Response(200, text=answer)
    answers[service] = answer
    with caplog.at_level(logging.ERROR), pytest.raises(AccountDeletionUnavailableException) as refused:
        await _check().require_confirmed()
    # One fixed answer that names no service; the reason is in the log.
    assert refused.value.status_code == 503 and refused.value.error_code == "TEMPORARILY_UNAVAILABLE"
    assert refused.value.message == "Account deletion is temporarily unavailable. Please try again later."
    assert refused.value.errors == []
    (record,) = [r for r in caplog.records if r.getMessage() == "account_deletion.enforcement_unconfirmed"]
    assert len(record.problems) == 1 and service in record.problems[0]


@pytest.mark.parametrize("state", ["disabled", "stale", "missing", "not_ready"])
async def test_a_healthy_api_with_an_unsafe_worker_is_refused(services, state):
    answers, _ = services
    data = status("gmb-service")
    data["workers"][0]["state"] = state
    answers["gmb-service"] = data
    with pytest.raises(AccountDeletionUnavailableException):
        await _check().require_confirmed()


async def test_a_review_url_pointing_at_payment_is_refused(services, caplog):
    """D1 (Task 8C): payment-service answers, healthy and as itself, for review-service."""
    _, seen = services
    settings = get_settings()
    wrong = settings.model_copy(update={"review_service_url": settings.payment_service_url})
    with caplog.at_level(logging.ERROR), pytest.raises(AccountDeletionUnavailableException):
        await RestrictionEnforcementCheck(wrong).require_confirmed()
    assert "review-service" not in seen and "payment-service" in seen  # the request really went to payment-service
    (record,) = [r for r in caplog.records if r.getMessage() == "account_deletion.enforcement_unconfirmed"]
    assert len(record.problems) == 1 and "REVIEW_SERVICE_URL" in record.problems[0]


async def test_a_hanging_service_is_refused_after_the_time_limit(services, monkeypatch):
    monkeypatch.setattr(module, "_TIMEOUT_SECONDS", 0.05)
    services[0]["review-service"] = _never
    with pytest.raises(AccountDeletionUnavailableException):
        await asyncio.wait_for(_check().require_confirmed(), timeout=5)
