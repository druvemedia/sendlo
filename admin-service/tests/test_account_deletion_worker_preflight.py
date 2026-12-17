"""H1 / M-B (2026-11-24): the self-service account-deletion worker confirms
account-restriction enforcement in every gated service before it moves an
APPROVED request to DELETING (the point of no return) or runs any cleanup.

The REAL `RestrictionGuard` is used throughout, fed either by an in-memory
status fetcher (one reason per case) or by real HTTP responses through an
in-process `httpx.MockTransport` (404 = an old deployment without the probe,
401, 500). Nothing leaves the process.
"""

import httpx
import pytest

import app.clients.service_client as service_client_module
from app.core.config import get_settings
from app.services.account_deletion_worker_service import SYSTEM_ACTOR
from app.services.deletion_plan import (
    RESTRICTION_GATED_SERVICES,
    RestrictionEnforcementUnavailableException,
    RestrictionGuard,
)
from sendlo_shared.exceptions import ExternalServiceException, NotFoundException, UnauthorizedException
from tests._helpers import healthy_status, worker_state
from tests.test_account_deletion_worker import FakeAuth, FakePurge, env  # noqa: F401 — fixture re-export

pytestmark = pytest.mark.asyncio

class StatusFetch:
    """Per-service status answers; a service mapped to an exception raises it. Records every call."""

    def __init__(self, overrides: dict | None = None) -> None:
        self.overrides = overrides or {}
        self.calls: list[tuple[str, str, str | None]] = []

    async def __call__(self, *, service: str, admin_user_id: str, action_id: str, user_id: str | None) -> dict:
        self.calls.append((service, admin_user_id, user_id))
        answer = self.overrides.get(service, healthy_status(service))
        if isinstance(answer, Exception):
            raise answer
        return answer


def _guard(fetch: StatusFetch) -> RestrictionGuard:
    return RestrictionGuard(fetch_status=fetch)


async def _heartbeat_error(env) -> str | None:
    rows = await env.sql("SELECT last_pass_error_code FROM admin.worker_heartbeats WHERE instance_id = :i",
                         {"i": env.instances[-1]})
    return rows[0][0]


def _due_and_deleting(env, auth: FakeAuth) -> tuple[dict, dict]:
    """One APPROVED request whose window has closed (`to_start`), and one already DELETING with nothing run yet."""
    due = env.track(auth)  # sits in `to_start` until start_due runs
    auth.to_start.remove(due)
    deleting = env.track(auth)
    auth.to_start.remove(deleting)
    auth.deleting.append(deleting)
    auth.to_start.append(due)
    return due, deleting


REFUSALS = [
    pytest.param({"gmb-service": healthy_status("gmb-service", enabled=False)}, "RESTRICTION_ENFORCEMENT_INACTIVE", id="disabled"),
    pytest.param({"review-service": {"ready": True}}, "RESTRICTION_ENFORCEMENT_INACTIVE", id="setting-missing"),
    pytest.param({"whatsapp-service": healthy_status("whatsapp-service", ready=False)},
                 "RESTRICTION_ENFORCEMENT_UNAVAILABLE", id="not-ready"),
    pytest.param({"gmb-service": worker_state("gmb-service", "post_schedule_worker", "disabled")},
                 "RESTRICTION_ENFORCEMENT_INACTIVE", id="api-on-worker-off"),
    pytest.param({"instagram-service": worker_state("instagram-service", "dm_delivery_worker", "stale")},
                 "RESTRICTION_ENFORCEMENT_UNAVAILABLE", id="worker-stale"),
    pytest.param({"payment-service": worker_state("payment-service", "subscription_worker", "missing")},
                 "RESTRICTION_ENFORCEMENT_UNAVAILABLE", id="worker-missing"),
    pytest.param({"instagram-service": ExternalServiceException("Failed to reach instagram-service")},
                 "RESTRICTION_ENFORCEMENT_UNAVAILABLE", id="unreachable"),
    pytest.param({"notification-service": NotFoundException("Not Found")}, "RESTRICTION_ENFORCEMENT_UNAVAILABLE",
                 id="old-deployment-no-probe-route"),
    pytest.param({"automation-service": UnauthorizedException("bad credential")},
                 "RESTRICTION_ENFORCEMENT_UNAVAILABLE", id="unauthorized"),
    pytest.param({"gmb-service": ExternalServiceException("500 from gmb-service")},
                 "RESTRICTION_ENFORCEMENT_UNAVAILABLE", id="server-error"),
]


@pytest.mark.parametrize("overrides, code", REFUSALS)
async def test_no_deleting_transition_and_no_cleanup_unless_every_gated_service_confirms_enforcement(
    env, overrides, code
):
    auth = FakeAuth()
    due, deleting = _due_and_deleting(env, auth)
    fetch = StatusFetch(overrides)
    worker = env.worker(auth, guard=_guard(fetch))

    report = await worker.run_once()

    # Nothing irreversible: the APPROVED request was not started, and the DELETING one had no cleanup step run.
    assert auth.to_start == [due] and due not in auth.deleting
    assert env.log == []
    op, steps = await env.operation(deleting["id"])  # bookkeeping still creates its operation …
    assert op is not None and all((s.attempts or 0) == 0 for s in steps.values())  # … but runs nothing
    assert report.started == 0 and report.steps_completed == 0
    # Auditable: the pass says why, it is alerted, and the heartbeat carries the code.
    assert report.restriction_preflight == code
    assert f"restriction:{code}" in report.errors
    assert "RESTRICTION_ENFORCEMENT_UNCONFIRMED" in {a["code"] for a in report.alerts}
    assert await _heartbeat_error(env) == f"restriction:{code}"  # fits the 50-char column untruncated
    # The probe asked about the gate only, as the worker itself.
    assert fetch.calls and all(admin == SYSTEM_ACTOR and user is None for _, admin, user in fetch.calls)


async def test_a_worker_without_a_restriction_guard_never_starts_or_cleans_up(env):
    auth = FakeAuth()
    due, deleting = _due_and_deleting(env, auth)
    worker = env.worker(auth, guard=None)

    report = await worker.run_once()

    assert auth.to_start == [due] and env.log == []
    assert report.restriction_preflight == "NOT_CONFIGURED"
    assert "restriction:NOT_CONFIGURED" in report.errors


async def test_every_gated_service_is_probed_before_anything_starts(env):
    auth = FakeAuth()
    env.track(auth)
    fetch = StatusFetch()
    worker = env.worker(auth, guard=_guard(fetch))

    report = await worker.run_once()

    assert report.restriction_preflight == "ok"
    assert {service for service, _, _ in fetch.calls} == set(RESTRICTION_GATED_SERVICES)
    assert report.started == 1 and report.requests_completed == 1


async def test_a_failed_preflight_is_retried_on_the_next_pass_and_the_deletion_then_proceeds(env):
    auth = FakeAuth()
    entry = env.track(auth)
    fetch = StatusFetch({"gmb-service": ExternalServiceException("gmb-service is restarting")})
    worker = env.worker(auth, guard=_guard(fetch))

    first = await worker.run_once()
    assert first.restriction_preflight == "RESTRICTION_ENFORCEMENT_UNAVAILABLE"
    assert auth.to_start == [entry] and env.log == []

    fetch.overrides.clear()  # gmb-service is back
    second = await worker.run_once()

    assert second.restriction_preflight == "ok" and second.errors == []
    assert second.started == 1 and second.requests_completed == 1
    assert entry["id"] in auth.completed
    assert env.log[-1] == "auth-service"  # identity still last


async def test_decisions_and_billing_protection_still_run_while_enforcement_is_unconfirmed(env):
    """Auto-approval is a decision only (the 7-day cancellation window is unchanged) and renewal protection
    PREVENTS a charge — neither is cleanup, so neither waits for the preflight."""
    auth = FakeAuth()
    auth.to_approve = ["req-1"]
    protected: list[str] = []

    async def protect(**kwargs):
        protected.append(kwargs.get("user_id"))
        return {"data": {"cancelled": 0}}

    auth.open_requests["APPROVED"] = [{"id": "req-2", "user_id": "u-2", "deadline_at": "2026-12-01T00:00:00+00:00"}]
    worker = env.worker(auth, guard=_guard(StatusFetch({"gmb-service": healthy_status("gmb-service", enabled=False)})))
    worker._renewal_protection = protect

    report = await worker.run_once()

    assert report.auto_approved == 1
    assert protected == ["u-2"]
    assert report.started == 0


# ----------------------------------------------------------------------------------- real HTTP status responses
def _distinct_hosts():
    """Settings giving every gated service its own (never resolved) host, so answers can differ per service. The
    in-process transport below serves every request; nothing is looked up or contacted."""
    base = get_settings()
    return base.model_copy(update={attr: f"http://{service}.test" for service, attr in RESTRICTION_GATED_SERVICES.items()})


@pytest.fixture
def http_status(monkeypatch):
    """Every gated service answers its status probe with `answers.get(service_host)` (default: healthy 200)."""
    answers: dict[str, httpx.Response] = {}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/api/v1/internal/account-restrictions/status"
        host = str(request.url).split("/api/")[0]
        service = host.removeprefix("http://").removesuffix(".test")
        default = httpx.Response(200, json={"success": True, "message": "", "data": healthy_status(service),
                                            "errors": [], "metadata": None})
        return answers.get(host, default)

    real = httpx.AsyncClient

    def client(*args, **kwargs):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(service_client_module.httpx, "AsyncClient", client)
    return answers, seen


@pytest.mark.parametrize("status_code", [404, 401, 500])
async def test_an_old_unauthorised_or_failing_service_stops_the_worker_over_http(env, http_status, status_code):
    answers, seen = http_status
    settings = _distinct_hosts()
    answers["http://review-service.test"] = httpx.Response(status_code, json={"success": False})
    auth = FakeAuth()
    entry = env.track(auth)
    worker = env.worker(auth, guard=RestrictionGuard.from_settings(settings))

    report = await worker.run_once()

    assert report.restriction_preflight == "RESTRICTION_ENFORCEMENT_UNAVAILABLE"
    assert auth.to_start == [entry] and env.log == []
    assert seen  # the probe really went out (to the in-process transport)


async def test_a_review_url_pointing_at_payment_is_refused_over_http(http_status):
    """D1 (Task 8C): payment-service is healthy and answers as itself, for review-service."""
    _, seen = http_status
    settings = _distinct_hosts()
    guard = RestrictionGuard.from_settings(settings.model_copy(update={"review_service_url": settings.payment_service_url}))

    with pytest.raises(RestrictionEnforcementUnavailableException, match="REVIEW_SERVICE_URL"):
        await guard.preflight(admin_user_id=SYSTEM_ACTOR, action_id="act-1")

    assert "review-service.test" not in {r.url.host for r in seen} and "payment-service.test" in {r.url.host for r in seen}


async def test_all_seven_services_confirming_over_http_lets_the_worker_proceed(env, http_status):
    _, seen = http_status
    auth = FakeAuth()
    env.track(auth)
    worker = env.worker(auth, guard=RestrictionGuard.from_settings(_distinct_hosts()))

    report = await worker.run_once()

    assert report.restriction_preflight == "ok" and report.started == 1
    assert len({str(r.url).split("/api/")[0] for r in seen}) == len(RESTRICTION_GATED_SERVICES)
