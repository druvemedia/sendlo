"""Asks every gated service whether account restrictions are really enforced (audit AD-05, 2026-12-16).

Accepting a deletion request restricts the account at once. That only means something if the services that act for
the account (send, reply, post, charge) refuse it, and their enforcement is a setting in each of them, off by
default. So a new request is accepted only while all seven confirm it, API and workers, judged by the same rule
admin-service uses before it deletes anything (`sendlo_shared.account_restriction_workers.enforcement_problem`).

Fail closed: disabled, not ready, unreachable, too slow, rejected or unreadable all mean "not confirmed". The caller
gets one fixed answer that names no service and no account; the reason goes to the log.
"""

import asyncio

import httpx

from app.core.config import Settings
from sendlo_shared.account_restriction_workers import RESTRICTION_GATED_SERVICES, enforcement_problem
from sendlo_shared.exceptions import AppException
from sendlo_shared.logging import get_logger

logger = get_logger("auth-service.restriction_enforcement")

_STATUS_PATH = "/api/v1/internal/account-restrictions/status"
_TIMEOUT_SECONDS = 5.0


class AccountDeletionUnavailableException(AppException):
    status_code = 503
    error_code = "TEMPORARILY_UNAVAILABLE"

    def __init__(self) -> None:
        super().__init__("Account deletion is temporarily unavailable. Please try again later.")


class RestrictionEnforcementCheck:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def fetch_status(self, client: httpx.AsyncClient, service: str) -> dict:
        base_url = getattr(self._settings, RESTRICTION_GATED_SERVICES[service]).rstrip("/")
        response = await client.get(base_url + _STATUS_PATH)
        response.raise_for_status()
        return response.json()["data"]

    async def _problem(self, client: httpx.AsyncClient, service: str) -> str | None:
        try:
            data = await asyncio.wait_for(self.fetch_status(client, service), timeout=_TIMEOUT_SECONDS)
            problem = enforcement_problem(service, data)
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, this service did not confirm
            return f"{service} could not be asked ({type(exc).__name__})"
        return problem.message if problem is not None else None

    async def require_confirmed(self) -> None:
        """Returns only if all seven services confirm; otherwise raises the one fixed 503."""
        headers = {"Authorization": f"Bearer {self._settings.admin_service_credential}", "X-Service-Caller": "auth-service"}
        async with httpx.AsyncClient(headers=headers, timeout=_TIMEOUT_SECONDS) as client:
            answers = await asyncio.gather(*(self._problem(client, s) for s in RESTRICTION_GATED_SERVICES))
        problems = [a for a in answers if a is not None]
        if problems:
            logger.error("account_deletion.enforcement_unconfirmed", extra={"problems": problems})
            raise AccountDeletionUnavailableException()
