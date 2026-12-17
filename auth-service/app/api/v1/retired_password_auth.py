"""The password endpoints removed by OTP-only sign-in.

They answer 410 instead of 404 so an app released before the change can show
its user a reason. Nothing is parsed, looked up or logged: whatever the body
holds, no account can be read or signed in to from here.
"""

from fastapi import APIRouter

from sendlo_shared.exceptions import GoneException

PASSWORD_AUTH_REMOVED = "PASSWORD_AUTH_REMOVED"
_MESSAGE = "Sendlo no longer uses passwords. Update the app, then sign in with a code sent to your mobile number"

router = APIRouter()


async def _gone() -> None:
    raise GoneException(_MESSAGE, errors=[{"code": PASSWORD_AUTH_REMOVED, "message": _MESSAGE}])


for _path in (
    "/login",
    "/register/set-password",
    "/password/forgot",
    "/password/reset",
    "/password/change",
):
    router.add_api_route(
        _path, _gone, methods=["POST"], deprecated=True, status_code=410, summary="Removed (password sign-in)"
    )
