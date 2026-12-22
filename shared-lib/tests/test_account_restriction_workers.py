"""Audit AD-03 / AD-12: which workers must prove enforcement, the one fail-closed rule that judges a service's answer,
the hook that makes every worker report without code of its own, and the documentation of the settings.

No database here. Writing and reading the rows on real Postgres: gmb-service
`tests/test_gmb_restriction_worker_status.py`.
"""

import ast
import asyncio
import importlib.machinery
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sendlo_shared import account_restriction_workers as workers_module
from sendlo_shared import health
from sendlo_shared.account_restriction_status import STATUS_PATH, build_restriction_status_router
from sendlo_shared.account_restriction_workers import (
    ENFORCEMENT_VERSION,
    REQUIRED_WORKERS,
    RESTRICTION_GATED_SERVICES,
    current_worker_name,
    enforcement_problem,
    longest_staleness_seconds,
)
from sendlo_shared.config import BaseServiceSettings

REPO = Path(__file__).resolve().parents[2]

#: Workers of gated services that don't have to prove enforcement, and why. Anything not here and not in
#: `REQUIRED_WORKERS` fails the test below.
NOT_REQUIRED = {
    "automation-service": {"capability_cache_consumer": "only keeps a cache of plan capabilities"},
    "instagram-service": {
        "automation_matched_consumer": "only records the delivery; dm_delivery_worker / workflow_worker send it",
        "workflow_definition_consumer": "only stores workflow definitions",
        "watermark_cache_consumer": "only keeps a cache",
    },
    "notification-service": {
        "notification_event_consumer": "only records deliveries; notification_dispatch_worker sends them",
        "notification_scheduled_poller": "only records deliveries; notification_dispatch_worker sends them",
        "notification_retention_worker": (
            "only deletes aged notification rows; off by default (NOTIFICATION_RETENTION_ENABLED=false); "
            "sends nothing and consumes no account-restriction events"
        ),
    },
    "review-service": {
        "retention_worker": "only deletes expired rows",
        "review_event_publisher": "only publishes internal events",
    },
    "whatsapp-service": {"whatsapp_inbound_consumer": "only stores incoming messages"},
    "gmb-service": {
        "profile_retention_worker": "only clears expired content; never calls Google",
        "post_content_retention_worker": "only clears expired content; never calls Google",
        "gmb_event_publisher": "only publishes outbox events written by gated work; never calls Google",
    },
    "payment-service": {},
}


def _answer(service: str, /, **over) -> dict:
    return {
        "service": service,
        "enabled": True, "ready": True, "enforcement_version": ENFORCEMENT_VERSION, "max_staleness_seconds": 60.0,
        "workers": [{"worker": w, "state": "ok", "max_staleness_seconds": 60.0} for w in REQUIRED_WORKERS[service]],
        **over,
    }


def _with_worker(service: str, worker: str, state: str | None) -> dict:
    answer = _answer(service)
    answer["workers"] = [w for w in answer["workers"] if w["worker"] != worker]
    if state is not None:
        answer["workers"].append({"worker": worker, "state": state})
    return answer


ALL_WORKERS = [(service, worker) for service, names in REQUIRED_WORKERS.items() for worker in names]


# --------------------------------------------------------------------------------------------------------- the rule
@pytest.mark.parametrize("service", list(RESTRICTION_GATED_SERVICES))
def test_a_service_passes_only_with_its_api_and_every_required_worker_confirmed(service):
    assert enforcement_problem(service, _answer(service)) is None


@pytest.mark.parametrize("service, worker", ALL_WORKERS)
@pytest.mark.parametrize(
    "state", ["disabled", "stale", "missing", "outdated", "not_ready", "unavailable", "surprise", None])
def test_one_bad_worker_fails_the_service_although_its_api_is_healthy(service, worker, state):
    problem = enforcement_problem(service, _with_worker(service, worker, state))
    assert problem is not None and service in problem.message and worker in problem.message
    assert problem.disabled is (state == "disabled")


@pytest.mark.parametrize("over, disabled", [
    ({"enabled": False}, True),
    ({"enabled": None}, True),
    ({"enabled": "true"}, True),  # only a real boolean counts
    ({"ready": False}, False),
    ({"workers": None}, False),  # a service from before AD-03: its API alone is not proof
    ({"enforcement_version": 0}, False),
    ({"enforcement_version": None}, False),
])
def test_an_incomplete_or_older_answer_fails_closed(over, disabled):
    problem = enforcement_problem("review-service", _answer("review-service", **over))  # it has no required workers
    assert problem is not None and problem.disabled is disabled


def test_an_empty_answer_fails_closed():
    assert enforcement_problem("gmb-service", {}) is not None


# --------------------------------------------------------------------------------- D1: who answered (Task 8C)
@pytest.mark.parametrize("asked, answering", [
    (a, b) for a in RESTRICTION_GATED_SERVICES for b in RESTRICTION_GATED_SERVICES if a != b])
def test_a_healthy_answer_from_another_service_is_refused(asked, answering):
    for answer in (_answer(answering), _answer(asked, service=answering)):  # also if it lists the right workers
        problem = enforcement_problem(asked, answer)
        assert problem is not None and problem.disabled is False and asked in problem.message


def test_a_review_url_pointing_at_payment_names_the_setting_to_check():
    """review-service has no required workers, so before D1 any other healthy service could vouch for it."""
    problem = enforcement_problem("review-service", _answer("payment-service"))
    assert problem is not None and "REVIEW_SERVICE_URL" in problem.message


def test_an_answer_without_a_service_name_is_refused():
    answer = _answer("review-service")
    del answer["service"]
    assert enforcement_problem("review-service", answer) is not None


@pytest.mark.parametrize("identity", [
    None, "", " ", "review-service ", " review-service", "REVIEW-SERVICE", "Review-Service", "review_service", "review",
    "review-service\n", "review-service,payment-service", 0, 1, True, ["review-service"], {"service": "review-service"},
])
def test_an_empty_or_malformed_service_name_is_refused_and_never_corrected(identity):
    problem = enforcement_problem("review-service", _answer("review-service", service=identity))
    assert problem is not None and problem.disabled is False


@pytest.mark.parametrize("service", list(RESTRICTION_GATED_SERVICES))
def test_every_gated_service_mounts_its_status_route_under_its_own_name(service):
    tree = ast.parse((REPO / service / "app" / "api" / "router.py").read_text(encoding="utf-8"))
    (call,) = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
               and getattr(n.func, "id", None) == build_restriction_status_router.__name__]
    assert [ast.literal_eval(k.value) for k in call.keywords if k.arg == "service"] == [service]


@pytest.mark.parametrize("service", list(RESTRICTION_GATED_SERVICES))
def test_the_status_route_answers_with_the_name_it_was_mounted_under(service):
    def no_database():
        raise ConnectionError("not needed here")

    app = FastAPI()
    app.include_router(build_restriction_status_router(
        gate_provider=lambda: SimpleNamespace(enabled=False), caller_dependency=lambda: None, service=service,
        worker_table=None, session_factory=no_database))
    assert TestClient(app).get(STATUS_PATH).json()["data"]["service"] == service


def test_the_longest_staleness_includes_the_workers():
    answer = _answer("whatsapp-service")
    answer["workers"][0]["max_staleness_seconds"] = 90.0
    assert longest_staleness_seconds([_answer("gmb-service"), answer]) == 90.0


@pytest.mark.parametrize("value", [None, 0, -1, "60", True])
def test_an_unknown_staleness_is_never_guessed(value):
    api = _answer("gmb-service", max_staleness_seconds=value)
    worker = _answer("gmb-service")
    worker["workers"][0]["max_staleness_seconds"] = value
    assert longest_staleness_seconds([api]) is None and longest_staleness_seconds([worker]) is None


def test_how_one_worker_row_is_judged():
    healthy = {"age_seconds": 5.0, "enforcement_enabled": True, "ready": True, "enforcement_version": ENFORCEMENT_VERSION}
    judge = workers_module._judge
    assert judge(healthy) == "ok"
    assert judge({**healthy, "age_seconds": 61.0}) == "stale"
    assert judge({**healthy, "enforcement_enabled": False}) == "disabled"
    assert judge({**healthy, "ready": False}) == "not_ready"
    assert judge({**healthy, "enforcement_version": ENFORCEMENT_VERSION - 1}) == "outdated"


# ------------------------------------------------------------------------------------- the list matches the deployment
def _compose_workers() -> dict[str, set[str]]:
    """service -> worker modules, from docker-compose.yml (no YAML parser is a dependency of shared-lib)."""
    text = (REPO / "docker-compose.yml").read_text(encoding="utf-8").replace("\r\n", "\n")
    found: dict[str, set[str]] = {service: set() for service in RESTRICTION_GATED_SERVICES}
    for block in re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", text):
        command = re.search(r'command: \["python", "-m", "app\.workers\.(\w+)"\]', block)
        env_file = re.search(r"- \./([a-z-]+)/\.env", block)
        if command and env_file and env_file.group(1) in found:
            found[env_file.group(1)].add(command.group(1))
    return found


def test_every_worker_container_of_a_gated_service_is_required_or_exempt_with_a_reason():
    assert set(REQUIRED_WORKERS) == set(RESTRICTION_GATED_SERVICES) == set(NOT_REQUIRED) and len(REQUIRED_WORKERS) == 7
    for service, running in _compose_workers().items():
        assert running, f"no worker found for {service}: the compose file changed shape"
        required, exempt = set(REQUIRED_WORKERS[service]), set(NOT_REQUIRED[service])
        assert not required & exempt
        assert required | exempt == running, f"{service}: {sorted((required | exempt) ^ running)}"


def test_the_notification_retention_worker_runs_but_is_exempt_not_required():
    assert "notification_retention_worker" in _compose_workers()["notification-service"]
    assert NOT_REQUIRED["notification-service"]["notification_retention_worker"]
    assert "notification_retention_worker" not in REQUIRED_WORKERS["notification-service"]


@pytest.mark.parametrize("service, worker", ALL_WORKERS)
def test_every_required_worker_runs_the_heartbeat_that_carries_its_report(service, worker):
    source = (REPO / service / "app" / "workers" / f"{worker}.py").read_text(encoding="utf-8")
    assert "run_heartbeat(" in source


# ------------------------------------------------------------------------------------------------------- the hook
def test_the_worker_name_comes_from_how_the_process_was_started(monkeypatch):
    assert current_worker_name() is None  # pytest, like the API process, is not a worker
    main = SimpleNamespace(__spec__=importlib.machinery.ModuleSpec("app.workers.comment_consumer", None))
    monkeypatch.setitem(sys.modules, "__main__", main)
    assert current_worker_name() == "comment_consumer"
    main.__spec__ = importlib.machinery.ModuleSpec("uvicorn.__main__", None)
    assert current_worker_name() is None


@pytest.mark.asyncio
async def test_the_heartbeat_runs_companions_and_lets_them_clean_up(tmp_path, monkeypatch):
    log: list[str] = []

    async def companion() -> None:
        log.append("started")
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0)
            log.append("cleaned up")

    async def broken() -> None:
        raise RuntimeError("must not disturb the worker")

    monkeypatch.setattr(health, "_companions", [companion, broken])
    alive = tmp_path / "alive"
    task = asyncio.create_task(health.run_heartbeat(path=str(alive), interval_seconds=0.01))
    await asyncio.sleep(0.1)
    assert alive.exists() and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log == ["started", "cleaned up"]


@pytest.mark.asyncio
async def test_a_worker_whose_status_cannot_be_written_keeps_running():
    beats = 0

    class _Reporter(workers_module.WorkerEnforcementReporter):
        async def beat(self) -> None:
            nonlocal beats
            beats += 1
            raise ConnectionError("database down")

        async def retire(self) -> None:
            raise ConnectionError("database down")

    reporter = _Reporter(gate=None, table=None, session_factory=None, worker="w", service_version="1",
                         interval_seconds=0.01)
    task = asyncio.create_task(reporter.run())
    await asyncio.sleep(0.2)
    assert beats >= 2 and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ------------------------------------------------------------------------------------------------ AD-12: documentation
SETTINGS = [f.alias for f in BaseServiceSettings.model_fields.values()
            if (f.alias or "").startswith("ACCOUNT_RESTRICTION_")]


def test_the_restriction_settings_are_the_ones_checked_below():
    assert sorted(SETTINGS) == [
        "ACCOUNT_RESTRICTION_AUTH_URL", "ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED",
        "ACCOUNT_RESTRICTION_MAX_STALENESS_SECONDS", "ACCOUNT_RESTRICTION_REFRESH_SECONDS",
    ]


@pytest.mark.parametrize("service", list(RESTRICTION_GATED_SERVICES))
def test_every_gated_service_documents_every_restriction_setting(service):
    text = (REPO / service / ".env.example").read_text(encoding="utf-8")
    documented = dict(line.split("=", 1) for line in text.splitlines() if line.startswith("ACCOUNT_RESTRICTION_"))
    assert set(documented) == set(SETTINGS)
    assert documented["ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED"] == "false"  # switched on per deployment, never here
    assert "ALL six" not in text


def test_the_configuration_reference_lists_every_restriction_setting_and_service():
    text = (REPO / "docs" / "operations" / "configuration-reference.md").read_text(encoding="utf-8")
    for name in (*SETTINGS, *RESTRICTION_GATED_SERVICES):
        assert f"`{name}`" in text, name
