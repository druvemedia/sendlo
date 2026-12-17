# ADR 0009 — External Sign-In Identities Live in `auth.user_identities`, Resolved by Provider Subject, Never Merged by Email

**Status**: Accepted (implemented for Sign in with Apple, 2026-10-14; behind `APPLE_SIGN_IN_ENABLED`, off by default)

> **Note, 2026-12-15:** passwords were removed. Where this record says `current_password`, the confirmation is now a
> step-up code (`otp_code`), and where it counts a password as a credential, a verified mobile number counts instead. The
> decision itself is unchanged.

## Context

auth-service represented the only external sign-in provider (Google) as a
single nullable, unique `users.google_id` column. Sign in with Apple needs
more than a subject: the audience/client the token was issued to, and a
provider refresh token that must be stored (encrypted) so Apple access can
be revoked on unlink and on account deletion — Apple's account-deletion
guidance for apps offering Sign in with Apple. Apple may also hide the
user's email behind a private-relay address and only sends name/email on
the first authorization, so email cannot be an identity key. Separately,
the Google flow auto-linked an identity to an existing account by email
without checking the provider's `email_verified` claim (fixed alongside
this ADR).

## Decision

- External identities are rows in a new, additive `auth.user_identities`
  table: `(user_id → users.id ON DELETE CASCADE, provider, provider_subject,
  provider_client_id, email_at_link, is_private_email,
  provider_refresh_token EncryptedString)`, with `UNIQUE(provider,
  provider_subject)` and `UNIQUE(user_id, provider)`. Uniqueness in the
  database is the source of truth under concurrent first sign-ins; inserts
  run in a savepoint and a lost race re-resolves to the winning row.
- An identity is resolved **only** by `(provider, provider_subject)` from a
  cryptographically verified token. Email is audit data on the identity
  row, never a lookup key.
- A new provider identity is **never auto-merged** into an existing account
  on email equality. A collision is `409 ACCOUNT_LINK_REQUIRED`; linking is
  an explicit, authenticated, re-authenticated (`current_password`, or a
  session created by a recent login) operation.
- `users.google_id` is **not** migrated. Google keeps its existing column
  and documented semantics (auto-link by email, now gated on Google's
  verified-email claim). Moving Google into this table is a possible later,
  separate change with its own compatibility plan.
- "Has a usable credential" (`CapabilityChangedEvent.has_credential`) is
  defined once, in `auth-service/app/services/credentials.py`: password,
  Google, or any linked identity. It is not evidence of a verified email
  or phone.
- Provider refresh tokens are encrypted at rest with
  `sendlo_shared.security.encryption.EncryptedString` (ADR 0005), keyed by
  auth-service's own `TOKEN_ENCRYPTION_KEY`; never returned by any API,
  never logged.

## Consequences

- Adding Apple required no change to any existing column, endpoint, JWT
  claim, or event. The canonical user id and session system are reused
  unchanged (`login_method: "APPLE"`).
- Two places now hold provider identities (`users.google_id`,
  `user_identities`). Code that asks "is this account linked to provider X"
  must look in the right one; `has_credential` hides this for the
  capability gate.
- Downgrading the migration is only lossless before any identity exists;
  afterwards it strands Apple-only accounts and discards the tokens needed
  for revocation.
- Account deletion must revoke provider tokens *before* deleting the user
  row (the identity cascades away). `AdminUserService.hard_delete` does
  this and fails (retryably) if Apple can't be reached.

## Alternatives considered

- **An `apple_id` (+ token) column on `users`**: smallest diff, mirrors
  `google_id`, but puts provider-specific secrets on the core user row and
  repeats the pattern per provider.
- **Auto-link Apple by verified email, like Google**: rejected — email
  equality is not proof that the person signing in owns the existing
  account's other credentials, and relay addresses make it unreliable
  anyway.
- **Move Google into `user_identities` now**: rejected for this change —
  a data migration on a production-critical path with no functional need.
