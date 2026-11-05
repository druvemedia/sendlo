"""Native Postgres enum types for `auth-service` models."""

from enum import StrEnum


class AvatarSource(StrEnum):
    """Where a `User.avatar_url` image currently came from — both values
    always point at a Sendlo-controlled MinIO object, never a third-party
    URL (see `AvatarService`); this only tracks provenance so a Google
    login knows whether it's safe to auto-refresh the picture.

    GOOGLE   — mirrored from the Google account's own picture at login time.
    UPLOADED — the creator uploaded their own image; a later Google login
               must never silently overwrite this.
    """

    GOOGLE = "GOOGLE"
    UPLOADED = "UPLOADED"


class IdentityProvider(StrEnum):
    """External identity providers stored in `auth.user_identities`.

    Stored as a plain string column (not a native Postgres enum) so adding
    a provider later is a code change, not an `ALTER TYPE` migration.
    Google is deliberately NOT here: Google identities live on
    `users.google_id` exactly as before and are not migrated (see
    docs/architecture/decisions/0009-external-identity-linking.md).
    """

    APPLE = "APPLE"


class DeletionRequestStatus(StrEnum):
    """`auth.account_deletion_requests.status` (plain string column, same
    convention as `IdentityProvider`). Lifecycle and transition rules:
    docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md §4.2 and §4.8.

    PENDING   — submitted; access restricted; awaiting Super Admin decision.
    APPROVED  — a decision only (Super Admin, or system at the 14-day
                deadline). Deletion has NOT started; the user can still
                cancel until `cancel_until`.
    DELETING  — the point of no return; entered only once the DB clock is
                at or past `cancel_until`.
    COMPLETED — every required cleanup step succeeded (or recorded its
                legally justified retention).
    CANCELLED — withdrawn by the user before `cancel_until`.
    REJECTED  — Super Admin rejection on a predefined ground, before the
                deadline.
    """

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    DELETING = "DELETING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


#: Statuses that hold the account restricted and block a second request.
OPEN_DELETION_STATUSES: tuple[str, ...] = (
    DeletionRequestStatus.PENDING.value,
    DeletionRequestStatus.APPROVED.value,
    DeletionRequestStatus.DELETING.value,
)


class DeletionRequestChannel(StrEnum):
    APP = "APP"  # in-app, authenticated (JWT + re-verification)
    WEB = "WEB"  # public web page, OTP-verified


class DeletionRejectionReason(StrEnum):
    """The ONLY grounds on which a Super Admin may reject a deletion request
    (final audit §4.4). Proposed list, pending legal confirmation (§7) —
    business reasons (unpaid balance, retention offers) are deliberately
    not representable."""

    LEGAL_HOLD = "LEGAL_HOLD"
    ACTIVE_FRAUD_OR_ABUSE_INVESTIGATION = "ACTIVE_FRAUD_OR_ABUSE_INVESTIGATION"
    OPEN_PAYMENT_DISPUTE = "OPEN_PAYMENT_DISPUTE"
    REQUESTER_IDENTITY_NOT_VERIFIED = "REQUESTER_IDENTITY_NOT_VERIFIED"


class DeletionActor(StrEnum):
    USER = "USER"
    ADMIN = "ADMIN"
    SYSTEM = "SYSTEM"
