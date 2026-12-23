# 09 — Security & Multi-Tenancy

## 1. Urgent, non-architectural finding first

During this audit, two real credential files were found **committed to
git right now**: `secrets/AuthKey_T6LY796BV4.p8` (an Apple Sign-in/APNs
private key) and `secrets/sendlo-5398d-firebase-adminsdk-fbsvc-715c1dbd34.json`
(a Firebase Admin SDK service account). The repo's own `.gitignore`
contains a comment stating these were removed once before ("Gate 9
hardening after two such files were found sitting untracked in the repo
root across Gates 7/8") — but the actual ignore patterns beneath that
comment (`/secrets/`, `*firebase-adminsdk*.json`, `AuthKey_*.p8`) are all
commented out, so the fix never took effect and both files are still
tracked. This is not addressed by anything else in this document set — it
needs its own remediation (rotate the credentials, strip them from git
history, uncomment the `.gitignore` patterns) as a separate, explicit task
with the project owner, independent of the architecture work here. **No
change was made to these files or to `.gitignore` as part of this audit**,
per the no-code-changes constraint on this task.

**Re-verified 2026-10-14 (Sign in with Apple implementation), file not opened:**
`secrets/AuthKey_T6LY796BV4.p8` is still tracked (added in `836367a`; earlier
in pushed commit `5cc87ff`, per `docs/NOTIFICATION_PLATFORM_IMPLEMENTATION_PLAN.md`),
and the `.gitignore` patterns for it are still commented out. Repository docs
describe it as an APNs auth key, inferred from its shape only. An Apple `.p8`
key can be enabled for APNs **and/or Sign in with Apple** — which services it
is enabled for can only be checked in the Apple Developer account
(Certificates, Identifiers & Profiles › Keys › `T6LY796BV4`). No code or
config references it. The new Sign in with Apple integration deliberately
does **not** use it: `APPLE_PRIVATE_KEY` must be a newly created key, injected
as a secret, and the auth-service docs/`.env.example` say so. Owner action
still required (unchanged by this work, needs its own approved plan): revoke
`T6LY796BV4` in the Apple Developer account (after replacing any APNs use),
then decide on history cleanup and the `.gitignore` fix.

**Update 2026-10-14 (Sign in with Apple key rotation):** a Sign in with Apple
key, `R4KK9RXS66`, was exposed (part of it was printed in a compose
parse error) and then committed to git as `secrets/AuthKey_R4KK9RXS66.p8`
in `8db1cc5`, which is pushed. The owner reports the key has been rotated.
Treat `R4KK9RXS66` as compromised: confirm it is revoked in the Apple
Developer account, and make sure no environment's `APPLE_KEY_ID` /
`APPLE_PRIVATE_KEY` still uses it. The replacement key is supplied only as
a secret in the auth-service environment and must not be added to
`secrets/`. The file stays tracked until the history cleanup and
`.gitignore` fix above are done.

## 2. Current state (reused as-is)

- **JWTs carry identity, not authorization.** `sendlo_shared.security.jwt`
  issues HS256 tokens with `sub`/`type`/`exp`/`iat`/`jti`/`sid`/`iss`/`aud`
  — no role, no tenant claim. Every service's authorization beyond "who is
  this" is its own logic.
- **Two separate trust domains already exist and are kept separate**:
  creator JWTs (issued by `auth-service`) and admin JWTs (issued by
  `admin-service`, different secret **and** different audience — a creator
  token cannot decode against admin-service's verifier and vice versa).
  This pattern — distinct signing material per trust domain — is the
  reference for any future workspace-scoped token design.
- **Service-to-service auth is a shared secret, not JWT impersonation.**
  `ADMIN_SERVICE_CREDENTIAL` (bearer + `X-Admin-Service-Identity` +
  `X-Admin-User-ID` audit headers) for admin-initiated calls, a plainer
  peer-service credential for non-admin internal calls (e.g.
  notification-service reading auth-service's contact-info endpoint).
  Explicitly authentication-only; each callee still decides authorization.
- **Encryption at rest** for OAuth tokens uses `sendlo_shared.security.encryption.EncryptedString`
  (Fernet), applied identically by `instagram-service` and `gmb-service` —
  the reference primitive for any future secret-at-rest need
  (`07-integration-architecture.md`'s Credential Vault reuses this, not a
  new mechanism).
- **Webhook signature verification** is HMAC-based and constant-time-compared
  in both places it exists today (`webhook-service`'s
  `X-Hub-Signature-256`, `payment-service`'s Razorpay signature) — the
  reference pattern for any future webhook-receiving surface (WhatsApp,
  future integrations' custom webhooks).
- **Idempotency and rate limiting** are Redis-backed and uniform across
  every service already, as documented throughout `00-current-state.md`
  and `04-event-architecture.md`.
- **admin-service holds no shadow copy of business data** and audits every
  mutation (`admin_audit_log`, committed synchronously so it survives even
  the caller's own rollback) — the reference pattern for any future
  platform-operator surface over new domains (Contact Core, Integration
  connections).

### 2a. Verified security behaviours and open findings (2026-10-12)

The SENDLO-BACKEND-DOC-AUDIT-1 repository audit (`ee0f90d`) verified these in source and recorded
them as findings. Details and recommended actions are in
[`docs/audits/backend-documentation-coverage.md` §5](../audits/backend-documentation-coverage.md#5-findings).
Only F-01 has been changed in code since.

- **Client IP was client-influenced** (F-01). Fixed in code 2026-12-15, not yet deployed: Nginx overwrites
  `X-Forwarded-For` and uvicorn trusts private ranges only ([runbook §6.3](../operations/runbook.md)).
- **Access tokens are stateless.** Logout, revoke-all, account recovery and admin suspension stop refresh,
  not access tokens already issued, which live until `exp` (F-02).
- **payment-service's webhook HMAC secret is not fail-closed when empty** (F-07; webhook-service's is since WA-2). instagram/gmb `TOKEN_ENCRYPTION_KEY`
  default to a committed dev key (F-06), which both services refuse in production. whatsapp-, instagram-, gmb- and
  admin-service, and webhook-service for its Meta secrets, reject placeholder secrets at startup in production.
- **`/platform-analytics/*` has no auth dependency** (network perimeter only, F-18). `/{svc}/openapi.json`
  is publicly routed and describes internal routes (F-14).
- There is no creator self-service account deletion (F-03). Sign in with Apple (2026-10-14, off by
  default) adds Apple token revocation to the existing admin hard-delete step only.

## 3. What's missing: tenant isolation

There is currently **no Workspace/Organization/Tenant entity anywhere**.
Every table is scoped to a flat `user_id`. This is the one place the
current architecture genuinely cannot support the product vision as
stated ("one business must never access another business's contacts,
conversations, WhatsApp account, Instagram account, GMB account, Shopify
connection, Razorpay connection, ... flow data, execution data") — because
there is no concept of "a business" distinct from "a single user account"
to isolate in the first place.

## 4. Target tenancy model

```mermaid
flowchart TB
    Org["Organization\n(optional, for a business with\nmultiple workspaces)"]
    Org --> WS1["Workspace"]
    Org --> WS2["Workspace"]
    WS1 --> Users["Users / Teams\n(role-scoped membership)"]
    WS1 --> Contacts["Contacts"]
    WS1 --> Channels["Channel connections\n(Instagram account, GMB account,\nWhatsApp number - future)"]
    WS1 --> Integrations["Integration connections\n(Razorpay, Shopify, custom REST)"]
    WS1 --> Flows["Flows / automations"]
    WS1 --> BizData["Business data\n(orders, appointments, invoices)"]
```

`Organization` is included in the model for completeness (a business that
eventually runs multiple workspaces — e.g. multiple restaurant locations)
but is **not required to build Workspace-level isolation first**. A single
implicit Organization per Workspace is a valid, simpler starting point;
see `decisions/0008-tenancy-backfill-strategy.md`.

Every tenant-owned resource carries a `workspace_id`. Isolation is
enforced the same way ownership is already enforced today (a service-level
check that the caller's resolved identity — today `user_id`, tomorrow
`user_id` + `workspace_id` — matches the resource's owner), not by a new
cross-cutting mechanism. Row-level security at the database layer is a
reasonable defense-in-depth addition when this is actually built, but the
existing codebase's convention is application-level ownership checks, not
DB-level RLS — match that convention rather than introducing a second
enforcement mechanism unless a concrete incident justifies it.

## 5. Introducing tenancy without a rewrite

Full staged migration lives in `03-data-architecture.md` §4. The security-relevant
summary:

1. `workspaces`/`workspace_members` tables are added to the `auth` schema
   (additive). Every existing user is backfilled an implicit personal
   workspace where they are sole owner — **every existing JWT and every
   existing API call keeps working unchanged**, because a user's identity
   still resolves to exactly one workspace automatically, same as it
   resolves to exactly one `user_id` today.
2. New `core`/`integration-service` schemas are workspace-native from
   birth — no migration needed for anything genuinely new.
3. Only when a concrete need arises (a business adding a teammate; a
   business wanting per-workspace-not-per-creator channel ownership) does
   an *existing* table gain a nullable `workspace_id`, defaulting to the
   owner's personal workspace when absent.
4. A workspace-scoped JWT claim (or a short-lived workspace-context token
   issued alongside the existing user JWT) is added only once a real
   multi-member workspace exists — until then, "current workspace" is
   simply "the caller's personal workspace," resolvable from `user_id`
   alone, so no JWT shape change is forced on day one.

## 6. RBAC evolution

Two RBAC systems already coexist cleanly (admin-service's fixed
role/permission catalog for platform operators; each creator-facing
service's own capability/entitlement gate for creators) — the target model
adds a **third, workspace-scoped** layer without touching either existing
one:

| Layer | Who | Model | Status |
|---|---|---|---|
| Platform operator RBAC | Sendlo staff | Fixed roles (`SUPER_ADMIN`, `ADMIN`, `SUPPORT`, `ANALYST`, `FINANCE`, `OPERATIONS`), ~25 permission codes | Exists, unchanged |
| Creator capability/entitlement gate | A single creator | Redis-cached, plan-driven (email/phone verified, feature flags, usage limits) | Exists, unchanged |
| Workspace RBAC | Members of a workspace | Role per `workspace_members` row (e.g. Owner/Admin/Member), scoped to that workspace's resources only | **New** |

A workspace role answers "can this member of this workspace do X to this
workspace's data" — a different question from admin-service's "is this
platform operator allowed to do X" and from the capability gate's "has
this creator's plan unlocked feature Y." All three can and do apply
simultaneously to a single request once workspaces exist; they are not
merged into one system.

## 7. Secrets, encryption, and integration credentials

- Integration connection credentials (`07-integration-architecture.md`)
  reuse `EncryptedString`, isolated per Connection, never embedded in a
  flow definition, never returned to a frontend — see
  `decisions/0005-credential-isolation.md`.
- OAuth tokens for any future channel follow the existing pattern exactly:
  encrypted column, never logged, never returned in an API response.
- Webhook secrets (per channel, per integration Connection) are stored the
  same way — never inline in code, never in a flow definition.
- Credential rotation: no rotation mechanism exists today for any stored
  credential (OAuth tokens refresh automatically via the existing
  worker/on-demand patterns, but that's token *refresh*, not secret
  *rotation* for e.g. a webhook signing secret). This is a genuine gap
  worth solving when the Integration Framework is built — a Connection
  should support re-authenticating/rotating without losing its
  history/associations, mirroring how `gmb-service`'s OAuth callback
  already preserves a `refresh_token` across re-consent rather than
  overwriting it with NULL.

## 8. Audit logging for new domains

Every new domain that performs sensitive mutations (Integration connection
creation/revocation, Flow publish, Contact merge) should get its own
`audit_log` table, following the exact pattern already proven in
`payment-service` and `admin-service`: append-only, FK-free `entity_id`
(so a hard-deleted entity never orphans its audit trail), synchronous
commit independent of the triggering transaction's own rollback. This is
not a new central "audit service" — the existing convention is
per-service, and that convention should continue.

## Sign in with Apple — security controls (added 2026-10-14)

auth-service, behind `APPLE_SIGN_IN_ENABLED` (default off; routes `404` while off). See ADR 0009 and
`docs/frontend-integration/01-authentication.md` §4A.

- **Token verification:** RS256 only (algorithm checked before any key lookup, so `none`/HMAC tokens
  never trigger a fetch); key selected by `kid` from Apple's JWKS, cached 1h, at most one refetch per 60s
  for unknown `kid`s; exact issuer; exact audience allow-list (single-string `aud` only); `exp` with 60s
  skew; `iat` not in the future and no older than `APPLE_ID_TOKEN_MAX_AGE_SECONDS`.
- **Nonce + replay:** `nonce` claim must equal SHA-256(raw nonce) (constant-time compare), mandatory;
  each verified token is claimed once in Redis (`acquire_idempotency_lock`, TTL bounded by the max age).
- **Identity:** resolved only by Apple `sub`; never merged by email (`409 ACCOUNT_LINK_REQUIRED`);
  linking requires re-authentication; DB unique constraints + savepoints make concurrent first sign-ins
  converge on one account.
- **Secrets:** Apple refresh tokens Fernet-encrypted at rest (`TOKEN_ENCRYPTION_KEY`), never returned or
  logged; client-secret JWTs minted per call (5-minute lifetime); identity tokens, codes, refresh tokens
  and the private key never appear in logs or error messages (fixed client-facing messages; only short
  reason codes are logged). Settings validation errors no longer echo env values (`hide_input_in_errors`).
- **Revocation:** on unlink (Apple first; failure aborts the unlink, `502`, nothing changed) and on admin
  hard delete (before the row is deleted; failure fails the saga step, retryable). Soft delete does not
  revoke (it is reversible).
- **Known limitations:** no Apple server-to-server notification endpoint yet (consent-revoked /
  account-delete / email-disabled are not processed); `AuthSecurityEvent` is not emitted for Apple
  link/unlink (consumer-compatibility, see the auth guide §4A.6); per-IP rate limits share the
  `auth-login` scope and inherit the client-IP derivation behind Nginx.

