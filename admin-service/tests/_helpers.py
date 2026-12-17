"""Shared test helpers for admin-service's API-layer tests.

`create_real_admin` commits a real `AdminUser` (+ role assignments) via the
app's own `database` singleton, not the `db_session` rollback fixture —
API tests exercise `TestClient` against the real app, which reads through
its own connection via `get_db` and would never see an uncommitted
savepoint. Same accepted pattern as `payment-service/tests/test_plans_api.py`
et al.: rows created this way are never cleaned up afterward (harmless test
data in an isolated dev DB), same tradeoff already made throughout this
codebase's test suite.
"""

import random
import uuid
from datetime import datetime, timezone

from app.core.config import get_settings
from app.db.session import database
from app.models.admin_user import AdminUser
from app.repositories.admin_user_repository import AdminUserRepository
from app.repositories.rbac_repository import RbacRepository
from sendlo_shared.exceptions import ValidationException
from sendlo_shared.security import create_access_token


async def create_real_admin(*, roles: list[str]) -> tuple[AdminUser, str]:
    async with database.session_scope() as session:
        admin_user = AdminUser(
            email=f"test-{uuid.uuid4().hex[:10]}@example.com",
            name="Test Admin",
        )
        await AdminUserRepository(session).save(admin_user)

        rbac_repo = RbacRepository(session)
        for role_name in roles:
            role = await rbac_repo.get_role_by_name(role_name)
            await rbac_repo.assign_role(admin_user_id=admin_user.id, role_id=role.id)

    await database.dispose()

    settings = get_settings()
    token = create_access_token(
        subject=str(admin_user.id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return admin_user, token


def auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def new_phone() -> str:
    return f"+919{random.randrange(10**9):09d}"


async def create_enrolled_admin(*, roles: list[str]) -> AdminUser:
    """Unlike `create_real_admin`, this one has a verified mobile number, so
    the caller can sign in for real (see `FakeOtpClient`) — only a genuine
    sign-in creates an `AdminSession` row and embeds a `sid` claim."""
    admin_user, _ = await create_real_admin(roles=roles)
    async with database.session_scope() as session:
        row = await AdminUserRepository(session).get_by_id(admin_user.id)
        row.phone = new_phone()
        row.phone_verified_at = datetime.now(timezone.utc)
    await database.dispose()
    return row


class FakeOtpClient:
    """Stands in for `AuthServiceClient`'s code methods. Like the real thing
    it accepts a code once, only for the channel and identifier it was
    delivered to."""

    CODE = "123456"

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._live: set[tuple[str, str]] = set()

    @property
    def delivered(self) -> list[tuple[str, str]]:
        return [(r["channel"], r["identifier"]) for r in self.requests if r["deliver"]]

    async def request_otp(self, **kwargs) -> dict:
        self.requests.append(kwargs)
        if kwargs["deliver"]:
            self._live.add((kwargs["channel"], kwargs["identifier"]))
        return {"success": True}

    async def verify_otp(self, *, admin_user_id: str, action_id: str, channel: str, identifier: str, code: str) -> dict:
        if code != self.CODE or (channel, identifier) not in self._live:
            raise ValidationException(
                "Code verification failed", errors=[{"field": "code", "message": "wrong", "code": "OTP_INVALID"}]
            )
        self._live.discard((channel, identifier))
        return {"success": True}


def healthy_status(service: str, /, **over) -> dict:
    """What a gated service's status probe answers when its API and every required worker enforce restrictions."""
    from sendlo_shared.account_restriction_workers import ENFORCEMENT_VERSION, REQUIRED_WORKERS

    workers = [{"worker": w, "state": "ok", "instances": 1, "max_staleness_seconds": 60.0} for w in REQUIRED_WORKERS[service]]
    return {"service": service, "enabled": True, "ready": True, "refresh_after_seconds": 15.0, "max_staleness_seconds": 60.0,
            "user_state": None, "enforcement_version": ENFORCEMENT_VERSION, "workers": workers, **over}


def worker_state(service: str, worker: str, state: str | None, **over) -> dict:
    """`healthy_status`, but one worker reports `state` (None: the service doesn't mention it at all)."""
    status = healthy_status(service)
    status["workers"] = [
        {**w, "state": state, **over} if w["worker"] == worker else w
        for w in status["workers"] if state is not None or w["worker"] != worker
    ]
    return status
