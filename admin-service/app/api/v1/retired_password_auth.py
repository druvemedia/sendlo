"""The admin password endpoints removed by OTP-only sign-in. They answer 410,
without reading the request, so an admin panel released before the change can
say why."""

from fastapi import APIRouter

from sendlo_shared.exceptions import GoneException

PASSWORD_AUTH_REMOVED = "PASSWORD_AUTH_REMOVED"
_MESSAGE = "Admin passwords have been removed. Sign in with a code sent to your mobile number"

router = APIRouter()


async def _gone() -> None:
    raise GoneException(_MESSAGE, errors=[{"code": PASSWORD_AUTH_REMOVED, "message": _MESSAGE}])


for _path in (
    "/auth/login",
    "/auth/password/forgot",
    "/auth/password/reset",
    "/admins/{target_admin_id}/force-password-reset",
):
    router.add_api_route(
        _path, _gone, methods=["POST"], deprecated=True, status_code=410, summary="Removed (password sign-in)"
    )
