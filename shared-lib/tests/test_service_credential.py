"""Tests for `build_admin_service_auth_dependency` — the shared gate every
admin-scoped endpoint (auth-service's `/internal/users`, payment-service's
`/internal/plans`/`subscriptions`/`payments`) uses to authenticate inbound
calls from admin-service. Calls the returned dependency function directly
with explicit keyword args, same as any other plain async function — the
`Header(default=...)` FastAPI wiring only matters when the app is actually
serving a request, not when calling it from a test.
"""

import pytest

from sendlo_shared.exceptions import UnauthorizedException
from sendlo_shared.security import (
    AdminServiceCaller,
    build_admin_service_auth_dependency,
    build_service_auth_dependency,
)

CREDENTIAL = "test-service-credential"

_verify = build_admin_service_auth_dependency(expected_credential=CREDENTIAL)


@pytest.mark.asyncio
async def test_accepts_a_correctly_authenticated_request() -> None:
    caller = await _verify(
        authorization=f"Bearer {CREDENTIAL}",
        x_admin_service_identity="admin-service",
        x_admin_user_id="admin-42",
        x_admin_action_id="action-1",
    )

    assert caller == AdminServiceCaller(admin_user_id="admin-42", action_id="action-1")


@pytest.mark.asyncio
async def test_rejects_missing_authorization_header() -> None:
    with pytest.raises(UnauthorizedException):
        await _verify(
            authorization=None, x_admin_service_identity="admin-service", x_admin_user_id="admin-42"
        )


@pytest.mark.asyncio
async def test_rejects_wrong_credential() -> None:
    with pytest.raises(UnauthorizedException):
        await _verify(
            authorization="Bearer wrong-credential",
            x_admin_service_identity="admin-service",
            x_admin_user_id="admin-42",
        )


@pytest.mark.asyncio
async def test_rejects_missing_service_identity_header() -> None:
    """A forged/missing identity header fails authentication even with the
    right credential — the credential alone isn't sufficient, defense in
    depth against a credential leaking without the rest of the contract."""
    with pytest.raises(UnauthorizedException):
        await _verify(
            authorization=f"Bearer {CREDENTIAL}", x_admin_service_identity=None, x_admin_user_id="admin-42"
        )


@pytest.mark.asyncio
async def test_rejects_missing_acting_admin_id() -> None:
    """`X-Admin-User-ID` is audit context, but its absence still fails
    *authentication* — the caller must always identify which admin it's
    acting for, even though that identity carries no authorization weight
    of its own (see the module's docstring)."""
    with pytest.raises(UnauthorizedException):
        await _verify(
            authorization=f"Bearer {CREDENTIAL}", x_admin_service_identity="admin-service", x_admin_user_id=None
        )


@pytest.mark.asyncio
async def test_action_id_is_optional() -> None:
    # `x_admin_action_id` explicitly passed as None here (rather than
    # omitted) — calling the dependency directly bypasses FastAPI's
    # `Header()` resolution, so an omitted argument would keep the
    # `Header(default=None)` sentinel object instead of resolving to `None`
    # the way it does for a real request.
    caller = await _verify(
        authorization=f"Bearer {CREDENTIAL}",
        x_admin_service_identity="admin-service",
        x_admin_user_id="admin-42",
        x_admin_action_id=None,
    )
    assert caller.action_id is None


# ----------------------------------------------------------------------
# `build_service_auth_dependency` — Notification Platform project, Gate 2.
# Plain peer-service credential check, no admin-identity/acting-admin
# requirements at all (see that function's own docstring for why it's a
# distinct dependency rather than reusing the one above).
# ----------------------------------------------------------------------
_verify_service = build_service_auth_dependency(expected_credential=CREDENTIAL)


@pytest.mark.asyncio
async def test_service_dependency_accepts_a_bare_correct_credential() -> None:
    # Returns None (no acting-admin context to extract) — must not raise.
    await _verify_service(authorization=f"Bearer {CREDENTIAL}")


@pytest.mark.asyncio
async def test_service_dependency_rejects_missing_authorization_header() -> None:
    with pytest.raises(UnauthorizedException):
        await _verify_service(authorization=None)


@pytest.mark.asyncio
async def test_service_dependency_rejects_wrong_credential() -> None:
    with pytest.raises(UnauthorizedException):
        await _verify_service(authorization="Bearer wrong-credential")


@pytest.mark.asyncio
async def test_service_dependency_rejects_malformed_authorization_header() -> None:
    with pytest.raises(UnauthorizedException):
        await _verify_service(authorization=CREDENTIAL)  # missing "Bearer " prefix
