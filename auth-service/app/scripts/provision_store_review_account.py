"""Create or identify the store review account, then print its id for
`STORE_REVIEW_DEMO_USER_ID`.

    # dry run (default): says what it would do, changes nothing
    docker compose exec auth-service python -m app.scripts.provision_store_review_account --email <mailbox>
    # create it
    docker compose exec auth-service python -m app.scripts.provision_store_review_account --email <mailbox> --apply

`--email` must be a mailbox the owner reads and that no customer uses: it is
the account's verified recovery address and receives its security notices.

Safety rules:
- Never takes over an account. If the review number or the email belongs to
  any other account (active, suspended or deleted), it refuses and changes
  nothing: that could be a real customer.
- Running it again is safe: an account that already has both the number and
  the email is identified, not recreated, and not modified.
- It does not repair a suspended, deleted or deletion-pending review account.
  That stays an admin decision through the admin panel.
- No `UserRegisteredEvent` is published, so the account is not counted as a
  signup in analytics and gets no welcome email.
- It never reads, prints or sets the review code or the feature flag.
"""

import argparse
import asyncio
import sys
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import database
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.services.store_review import STORE_REVIEW_PHONE
from sendlo_shared.logging import configure_logging
from sendlo_shared.validators import normalize_email, sanitize_text

DEFAULT_NAME = "Sendlo App Review"


@dataclass
class Outcome:
    action: str  # "would_create" | "created" | "identified" | "refused"
    detail: str
    user_id: uuid.UUID | None = None


def _state(user: User) -> str:
    if user.deleted_at is not None:
        return "deleted"
    if user.deletion_requested_at is not None:
        return "deletion pending"
    if not user.is_active:
        return "suspended"
    if user.phone_verified_at is None:
        return "number not verified"
    return "active"


async def provision(session: AsyncSession, *, email: str, name: str, apply: bool) -> Outcome:
    users = UserRepository(session)
    email = normalize_email(email)
    by_phone = await users.get_by_phone(STORE_REVIEW_PHONE, include_deleted=True)
    by_email = await users.get_by_email(email, include_deleted=True)

    if by_phone is not None and by_email is not None and by_phone.id == by_email.id:
        state = _state(by_phone)
        if state != "active":
            return Outcome(
                "refused",
                f"The review account exists but is {state}. Resolve that through the admin panel; "
                "the review sign-in refuses it until then.",
                by_phone.id,
            )
        return Outcome("identified", "The review account already exists and is active.", by_phone.id)
    if by_phone is not None:
        return Outcome(
            "refused",
            "The review number belongs to another account. It may be a real customer's: nothing was changed.",
        )
    if by_email is not None:
        return Outcome("refused", "That email belongs to another account: nothing was changed. Use a dedicated mailbox.")

    if not apply:
        return Outcome("would_create", "No account has this number or email. Run again with --apply to create it.")
    user = await users.create_verified_user(name=name, email=email, phone=STORE_REVIEW_PHONE, email_verified=True)
    return Outcome("created", "Created the review account with a verified number and email.", user.id)


async def run(*, email: str, name: str, apply: bool) -> Outcome:
    try:
        async with database.session_scope() as session:
            return await provision(session, email=email, name=name, apply=apply)
    finally:
        await database.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create or identify the store review account.")
    parser.add_argument("--email", required=True, help="Dedicated mailbox the owner controls.")
    parser.add_argument("--name", default=DEFAULT_NAME)
    parser.add_argument("--apply", action="store_true", help="Create the account. Without it, nothing changes.")
    args = parser.parse_args(argv)

    configure_logging("auth-service.provision_store_review_account", "WARNING", protect_credentials=True)
    name = sanitize_text(args.name) or DEFAULT_NAME
    outcome = asyncio.run(run(email=args.email, name=name[:255], apply=args.apply))
    print(f"{outcome.action}: {outcome.detail}")
    if outcome.user_id is not None:
        print(f"STORE_REVIEW_DEMO_USER_ID={outcome.user_id}")
    return 1 if outcome.action == "refused" else 0


if __name__ == "__main__":
    sys.exit(main())
