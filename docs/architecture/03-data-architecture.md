# 03 — Data Architecture

## 1. Current state (reuse as-is)

One physical PostgreSQL 16 instance, one schema per service, enforced in
code via `sendlo_shared.models.build_base(schema)` — every model's table
name is schema-qualified regardless of the connection's `search_path`, so
there is no way for a service to accidentally write outside its own
schema even with a misconfigured `search_path`. Ten schemas exist today:
`auth`, `instagram`, `automation`, `webhook`, `payment`, `analytics`,
`admin`, `gmb`, `usage`, `notification` (all pre-created by
`infra/postgres/init-schemas.sql`).

**No cross-schema foreign keys exist anywhere in the codebase.**
Cross-service references (`user_id` on almost every table) are plain UUID
columns, trusted from the JWT, joined in application code or not joined at
all. Each service runs its own independent Alembic migration history.

This is deliberately reused, not replaced, for the same reason it was
chosen originally: one connection pool to size, one instance to back up
and monitor, cheap ad-hoc cross-schema queries for internal reporting if
ever needed, while the schema boundary still enforces logical ownership
against accidental coupling. Splitting any one schema into its own
physical database later is a `DATABASE_URL` change for that one service,
no application code changes — already true today, and still true after
everything in this document.

## 2. What's introduced: a `core` schema

A new schema, `core`, owned by the new Core Platform Service
(`01-platform-architecture.md` §3), following the exact same
`build_base("core")` pattern as every other schema. It holds Contact,
Identity Resolution, Conversation, and generic Business Objects.

```mermaid
erDiagram
    CONTACT ||--o{ CONTACT_IDENTITY : "has channel identities"
    CONTACT ||--o{ CONVERSATION : "participates in"
    CONTACT ||--o{ BUSINESS_OBJECT : "is linked to"
    CONVERSATION ||--o{ CONVERSATION_MESSAGE : contains
    CONVERSATION }o--|| CHANNEL_IDENTITY_REF : "happens on"
    BUSINESS_OBJECT ||--o{ BUSINESS_OBJECT_RELATION : "relates to"

    CONTACT {
        uuid id PK
        uuid workspace_id
        string name
        string email
        string phone
        date dob
        jsonb custom_fields
        jsonb tags
        timestamp created_at
    }
    CONTACT_IDENTITY {
        uuid id PK
        uuid contact_id FK
        string channel_type "instagram, whatsapp, email, gmb, sms, ..."
        string external_id "e.g. instagram_user_id, wa_id"
        jsonb metadata
        timestamp linked_at
    }
    CONVERSATION {
        uuid id PK
        uuid workspace_id
        uuid contact_id FK
        string channel_type
        string external_thread_id
        timestamp last_message_at
    }
    CONVERSATION_MESSAGE {
        uuid id PK
        uuid conversation_id FK
        string direction "inbound, outbound"
        text content
        jsonb payload
        timestamp occurred_at
    }
    BUSINESS_OBJECT {
        uuid id PK
        uuid workspace_id
        uuid contact_id FK
        string object_type "appointment, order, invoice, ticket, custom:..."
        jsonb data
        string status
        timestamp created_at
    }
    BUSINESS_OBJECT_RELATION {
        uuid id PK
        uuid from_object_id FK
        uuid to_object_id FK
        string relation_type
    }
```

Design choices worth calling out explicitly:

- **One `contacts` table, not one table per channel.** A channel identity
  is a row in `contact_identities` linked to exactly one contact — this is
  the load-bearing decision behind "do not design WhatsAppContact,
  InstagramContact, etc." See `08-contact-architecture.md` and
  `decisions/0001-universal-contact.md`.
- **`business_objects` starts generic (`object_type` + `data` JSONB)**
  rather than one table per object type (Appointment, Order, Invoice, ...).
  This is the same trade-off `payment-service`'s `Plan.limits`/`Plan.features`
  JSONB columns already make in this codebase, for the same reason: the
  full shape of every future object type (including businesses' own custom
  objects) isn't known yet, and a generic table with indexed, well-known
  top-level columns (`object_type`, `status`, `contact_id`, `workspace_id`)
  plus JSONB for the type-specific payload avoids a migration for every
  new object type. High-traffic, well-understood object types (e.g. Order,
  once volume justifies it) can graduate to a dedicated table later — an
  additive migration, not a breaking one, following the same "generic
  first, dedicated later" path `usage-service`'s metric registry already
  demonstrates.
- **`workspace_id` from day one on every `core` table.** Unlike the
  existing 10 schemas (which predate any tenancy concept and use
  `user_id`), every new table in `core` is workspace-scoped from the
  start. See §4 for how `workspace_id` gets backfilled onto *existing*
  tables without breaking them.

## 3. What's extended vs. reused in existing schemas

| Existing schema | What's reused as-is | What's extended |
|---|---|---|
| `auth` | `users`, `sessions`, JWT issuance | New `workspaces`, `workspace_members` tables (additive; see `09-security-tenancy.md`) |
| `payment` | Entire billing model | `Plan`/`Subscription` gain an optional `workspace_id` alongside `user_id` during the tenancy migration (§4); `RazorpayProvider` gains a `PaymentProvider` interface (no schema change) |
| `instagram`, `gmb` | Entire OAuth/account/media model | Eventually, `InstagramAccount`/`GmbAccount` gain an optional `workspace_id` once a workspace can own more than one connected account per creator — not required for the current single-owner model to keep working |
| `usage`, `analytics`, `notification`, `webhook`, `automation`, `admin` | Entire model | No changes required for the target architecture to work; `workspace_id` can be added later if/when these need workspace-level rather than user-level rollups |

**Nothing here requires a destructive migration.** Every change described
is: a new nullable column, a new table, or a new schema. Existing
`user_id`-scoped queries keep working exactly as they do today.

## 4. Migration strategy: introducing `workspace_id` without a rewrite

Because no `Workspace` entity exists today, the transition is staged so
that at every step the system is fully functional for both old
(`user_id`-only) and new (`workspace_id`-aware) code paths:

```mermaid
flowchart LR
    A["Stage 0 (today)\nEvery table keyed by user_id"] --> B["Stage 1\nAdd workspaces/workspace_members\nin auth schema.\nEvery existing user gets an\nimplicit 1:1 personal workspace\n(backfill, additive)"]
    B --> C["Stage 2\nNew core schema tables are\nworkspace_id-native from birth.\nExisting services unchanged."]
    C --> D["Stage 3 (opt-in, per service)\nAdd nullable workspace_id to an\nexisting table only when that\nservice needs multi-member\nworkspaces (e.g. a business\nadding a teammate)"]
    D --> E["Stage 4 (only if ever needed)\nMake workspace_id required on\nthat table, once every row is\nbackfilled and every write path\nsupplies it"]
```

At Stage 1, "implicit 1:1 personal workspace" means: for every existing
`auth.users` row, a `workspaces` row is created with that user as its sole
member and owner. Every existing API keeps working unchanged because
nothing yet requires a caller to specify a workspace — a user's JWT
resolves to exactly one workspace, same as it resolves to exactly one
`user_id` today. This is what makes Stage 1 fully backward compatible: it
adds data, it does not change what any existing endpoint returns or
requires.

Only once a real product need exists (a business wants to add a teammate,
or a business wants its own Razorpay connection separate from its
creator's personal one) does a given table move to Stage 3 for that
specific need — and even then, `workspace_id` is added as nullable first,
with application code treating `NULL` as "falls back to the owner's
personal workspace," before ever being made required. See
`09-security-tenancy.md` for the full tenancy design and
`decisions/0008-tenancy-backfill-strategy.md` for the ADR.

## 5. What should eventually be migrated (not now)

- **Physically separating a schema into its own database** remains the
  documented escape hatch (`docs/architecture.md`'s own words: "revisit
  around the 100k+ creators mark, not before"). Nothing in this design
  changes that threshold or that story.
- **Generic `business_objects.data` JSONB fields graduating to dedicated
  columns/tables** for object types that turn out to be extremely
  high-volume or need real foreign-key/indexing guarantees (Order line
  items, for instance) — an additive migration when the need is concrete,
  not a speculative one now.

## 6. What must remain backward compatible, explicitly

- Every existing table's primary scoping column (`user_id`) stays exactly
  as-is, forever, in every existing schema. A workspace is additive
  context, never a replacement key.
- No existing service's queries change their filtering semantics because
  a `workspace_id` column now exists elsewhere.
- `core` schema tables are new; nothing reads or writes them until the
  Core Platform Service exists, so there is zero compatibility risk in
  adding them.

## 7. Review Collector operational retention (RC-7)

The Review Collector's operational tables (`review_sessions` and its
`ON DELETE CASCADE` children) grow one row-set per QR scan. RC-7 bounds
customer-content lifetime **without deleting any session row**, run by the
dedicated `review-retention-worker` process (Postgres-only; no RabbitMQ,
no Redis).

- **`retention_anchor_at`** — the retention clock for a session is its
  *latest lifecycle timestamp*: `GREATEST(started_at, rated_at,
  questionnaire_completed_at, completed_at)` (Postgres `GREATEST` ignores
  NULLs; `started_at` is always set). This deliberately means the clock
  starts from last customer activity / completion, not session creation
  or expiry.
- **Redaction (default 90 days past the anchor)** — customer free-text
  (`review_collections.customer_words` → `''`, `private_feedback.feedback_text`
  → `''`, `session_answers.text_value` → `NULL`, `generated_reviews.generated_text`
  / `edited_text` / `input_snapshot` → `NULL`) and weak session
  identifiers (`review_sessions.ip_hash` / `device` / `referrer` → `NULL`,
  `session_token` → `''`, plus `review_handoffs.google_review_url` → `NULL`)
  are cleared in place; `review_sessions.redacted_at` is stamped as the
  single idempotency marker. Structural columns are untouched, so the RC-6
  owner analytics remain numerically identical (the `reviews_edited` metric
  is anchored on the content-free `edited_at`, not on `edited_text`).
- **Published-outbox pruning (default 14 days)** — `review_outbox` rows
  that have been `PUBLISHED` past the window are deleted. `PENDING` and
  `FAILED` rows are always retained.
- **Schema delta** — one additive nullable column `review_sessions.redacted_at`;
  the global `UNIQUE (session_token)` becomes a partial unique index
  `WHERE redacted_at IS NULL` (redacted rows share the `''` sentinel; no
  code path resolves a session by `''`); two partial support indexes. No
  new table, no enum, no `session_state` value, no destructive migration.
- **Not a promise of archival** — Review Collector does not retain
  generated or edited review text indefinitely; it is operational
  customer content and is redacted on the schedule above. A permanent
  review archive, if required, is a separate architecture.
- The 90 / 14-day windows are **engineering defaults** (`REVIEW_RETENTION_*`
  env), pending a stated business/legal retention policy.
