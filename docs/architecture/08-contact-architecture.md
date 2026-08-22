# 08 — Contact Architecture

## 1. Current state: no Contact concept exists

Verified directly in code: the commenter/recipient in `instagram-service`
and `automation-service` is never a first-class row — it's a raw string
(`recipient_id`, `sender_instagram_id`, `commenter_instagram_id`) on
`MessageDelivery`/`WorkflowExecution`. `gmb-service` has no
customer/reviewer identity concept at all (a review's reviewer is just
denormalized fields on `GmbReview`). There is nothing today that
represents "the same person across channels" — which is exactly the gap
this document closes, additively.

## 2. The model

One `Contact` per person/organization, channel identities as child rows,
per `03-data-architecture.md` §2's ER diagram. Restated as the rule that
matters most:

> **A channel identity is a row linked to one Contact. It is never a
> parallel Contact type.** No `WhatsAppContact`, `InstagramContact`,
> `GmbReviewer`, etc.

```mermaid
flowchart LR
    Contact["Contact\n(name, email, phone, DOB,\ncustom fields, tags,\nworkspace_id)"]
    Contact --> I1["contact_identity:\nchannel=instagram\nexternal_id=<instagram_user_id>"]
    Contact --> I2["contact_identity:\nchannel=whatsapp\nexternal_id=<wa_id> (future)"]
    Contact --> I3["contact_identity:\nchannel=email\nexternal_id=<email address>"]
    Contact --> I4["contact_identity:\nchannel=gmb\nexternal_id=<reviewer resource> (future)"]
    Contact --> Conv["Conversations\n(one per channel thread)"]
    Contact --> Act["Business Objects\n(appointments, orders, tickets, ...)"]
```

## 3. Identity resolution

Resolving "which Contact is this" happens at the boundary where a channel
event enters the platform, not inside the channel adapter itself — the
channel adapter only knows its own external ID; Contact Core is the only
thing that knows how identities map to people.

```mermaid
sequenceDiagram
    participant Channel as Channel adapter (e.g. Instagram)
    participant Bus as sendlo.events
    participant Core as Contact Core (Identity Resolution)
    participant Flow as Flow Runtime

    Channel->>Bus: instagram_message.received (external_id=X)
    Bus->>Core: consume event
    Core->>Core: Look up contact_identity(channel=instagram, external_id=X)
    alt identity known
        Core->>Core: Attach to existing Contact
    else identity unknown
        Core->>Core: Create new Contact + contact_identity
    end
    Core->>Bus: contact.identity_linked / contact.created
    Bus->>Flow: trigger any flow bound to "contact identified" / "message received"
```

This is the mechanism behind the product vision's cross-channel example:

```mermaid
flowchart LR
    A["Instagram Lead\n(comment or DM)"] --> B["Identity Resolution:\nfind/create Contact"]
    B --> C{"Check WhatsApp\nidentity on Contact"}
    C -->|exists| D["Flow: send WhatsApp message"]
    C -->|missing| E["Flow: send Email instead\n(or request WhatsApp opt-in)"]
    D --> F["Flow: create CRM record\n(via Integration Framework)"]
    E --> F
    F --> G["Flow: update Google Sheet\n(via Integration Framework)"]
```

Every step in this diagram is an ordinary Flow node against the contracts
already defined in `05-automation-architecture.md` and
`07-integration-architecture.md` — nothing about cross-channel automation
requires special-casing inside the Flow Engine itself. That's the point of
having Contact Core own identity resolution centrally: the Flow only ever
asks "does this Contact have a WhatsApp identity," never "go figure out
whether this Instagram user also has a WhatsApp account."

## 4. Merge handling

Two contact_identity rows are sometimes discovered to belong to the same
real person after the fact (e.g. a customer provides their email during a
WhatsApp order, and that same email already exists on a Contact created
from a website form). A `contact.merged` event (per
`04-event-architecture.md` §5) records this — merges are additive
(the surviving Contact gains the losing one's identities/history), never
destructive deletes of history. Automatic merge heuristics (matching on
verified email/phone) versus a manual admin-reviewed merge queue is a
product decision to make when this is actually built, not decided here.

## 5. Migration path from today's raw external IDs

**Nothing forces existing services to change.** `instagram-service` and
`gmb-service` keep storing `instagram_user_id`/`google_user_id` and
whatever raw commenter/reviewer identifiers they already store —
Contact Core is additive, built by *consuming* the events these services
already publish (`instagram_account.connected`, `comment.received`,
`instagram_message.received`, `gmb.review.discovered`), not by requiring
those services to change their own schemas or start writing to a shared
Contact table directly.

```mermaid
flowchart LR
    A["Stage 0 (today)\nInstagram/GMB store raw external IDs\nonly, no Contact concept"] --> B["Stage 1\nContact Core is built,\nconsumes existing events,\nbackfills Contacts from\nhistorical instagram_accounts/\ngmb_reviews via a one-time job"]
    B --> C["Stage 2\nNew inbound events create/link\nContacts automatically, going forward"]
    C --> D["Stage 3 (optional, later)\nFlow authors can reference\nContact fields directly in flows"]
```

The one-time backfill job in Stage 1 is a read-only job against existing
tables (`instagram_accounts`, `gmb_reviews`, etc.) that only ever
**inserts** into the new `core` schema — it never writes back to
`instagram`/`gmb` schemas and can be re-run safely if Contact Core's own
schema changes during development, since it's not the system of record for
anything until Stage 2 begins consuming events live.

## 6. What must remain backward compatible

- `instagram-service`/`gmb-service`/`automation-service`'s existing tables,
  columns, and raw-ID-based logic are unaffected — they don't need to know
  Contact Core exists.
- No existing API response gains, loses, or changes a field because of
  Contact Core's introduction — a `contact_id` becomes available as a
  **new, optional** field on future API responses only, never retrofitted
  as required onto an existing endpoint's response shape.
- Building Contact Core requires zero migrations on any existing schema.
