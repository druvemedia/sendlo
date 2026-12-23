# 04 — Event Architecture

## 1. Current mechanics (reused as-is)

One topic exchange, **`sendlo.events`**, one dead-letter exchange,
**`sendlo.dlx`**. Every event is a Pydantic model in
`shared-lib/sendlo_shared/event_bus/events.py`, subclassing `BaseEvent`
(`event_id`, `event_name`, `event_version`, `correlation_id`,
`occurred_at`), registered in `EVENT_REGISTRY` keyed by `event_name` —
also the routing key. Consumers bind a queue to the routing keys they
care about, declare their own DLQ (`<queue>.dlq`, shared `dead_letter_queue_arguments`
helper), and deduplicate via a Redis lock
`event_processed:{queue_name}:{event_id}` (7-day TTL, released on handler
failure so a retried delivery isn't permanently blocked). This pattern is
reused unchanged for every new event described below — it does not need
to be redesigned, only extended.

Correlation IDs propagate automatically: whatever `X-Request-ID` started
the request is attached to every event published during it, so one
end-to-end flow (comment → match → DM, or a future WhatsApp order → payment
→ invoice) is traceable across every service's logs.

## 1a. Event flow, end to end

```mermaid
flowchart LR
    subgraph Producers
        P1["webhook-service\n(comment.received)"]
        P2["payment-service\n(subscription.*, payment.*)"]
        P3["automation-service\n(automation.matched, workflow.published)"]
        P4["Core Platform Service (future)\n(contact.*, order.*, appointment.*)"]
        P5["Channel adapters (future)\n(whatsapp.*, etc.)"]
    end

    Exchange[["sendlo.events\n(topic exchange, routing key = event_name)"]]
    DLX[["sendlo.dlx\n(dead-letter exchange)"]]

    subgraph Consumers
        C1["instagram-service workers"]
        C2["usage-service"]
        C3["analytics-service\n(28 event types today)"]
        C4["notification-service\n(25 bound, 20 can notify)"]
        C5["Flow Runtime (future)"]
        C6["Core Platform Service (future)"]
    end

    P1 & P2 & P3 & P4 & P5 --> Exchange
    Exchange --> C1 & C2 & C3 & C4 & C5 & C6
    Exchange -.->|"handler exception,\nnack without requeue"| DLX
    DLX -.->|"per-queue &lt;queue&gt;.dlq"| Consumers
```

Every consumer binds only the routing keys it cares about; adding a new
producer or a new consumer never requires touching any other producer or
consumer, since the exchange is topic-routed and the registry is purely
additive.

## 2. Current event catalog (56 events, verified from `EVENT_REGISTRY`)

> **Re-verified 2026-10-12 at `ee0f90d`** (SENDLO-BACKEND-DOC-AUDIT-1): `EVENT_REGISTRY` has 52 entries.
> The rows down to "Entitlement" list 35 events (the earlier "32" heading undercounted them) and are
> unchanged; the WhatsApp (2) and Review Collector (15) rows were added (35 + 2 + 15 = 52). Producer → queue → consumer topology,
> queue names and DLQs are in [`docs/operations/runbook.md` §4](../operations/runbook.md#4-rabbitmq-topology).
>
> **2026-12-23 (Unified Notifications):** `EVENT_REGISTRY` has 56 entries: the 52 above, the three gmb-service
> outbox events added by Unified Notifications Phase 1 (`gmb.reply.published`, `gmb.post.published`,
> `gmb.post.failed`) and `subscription.past_due`. Re-verified at `bd09d79` (after PR #12 and PR #13): still 56;
> PR #13 changed two existing review events (version 2, `user_id` added) but registered none. Re-verified at
> `d900a2e` (after PR #17 to PR #20): still 56; none of those PRs registered or changed an event.

| Domain | Events |
|---|---|
| Instagram account | `instagram_account.connected`, `instagram_account.profile_snapshot`, `instagram_status.changed` |
| Instagram inbound | `comment.received`, `instagram_message.received`, `instagram_postback.received` |
| Automation | `automation.matched` |
| Workflow (execution) | `workflow.published`, `workflow_step.started`, `workflow_step.completed`, `workflow_step.failed`, `workflow.completed`, `follow_gate.checked` |
| Instagram delivery | `dm.sent`, `public_reply.sent`, `link.clicked` (reserved, never published) |
| Auth | `user.registered`, `user.logged_in`, `auth.security_event`, `capability.changed` |
| GMB | `gmb.review.discovered`, `gmb.status.changed`, `gmb.reply.published`, `gmb.post.published`, `gmb.post.failed` (the last three via gmb-service's outbox) |
| Payment | `payment.succeeded`, `payment.failed`, `payment.refunded`, `payment.dispute_created` |
| Subscription (v2) | `subscription.created`, `subscription.activated`, `subscription.renewed`, `subscription.cancelled`, `subscription.expired`, `subscription.past_due` (v1: a renewal is due and unpaid; AUTO `subscription.pending` webhook or MANUAL period end) |
| Trial | `trial.started`, `trial.ended` |
| Entitlement | `entitlement.changed`, `plan.free_changed` |
| WhatsApp inbound | `whatsapp_message.received`, `whatsapp_message.status_updated` (published by webhook-service's outbox worker) |
| Review Collector (customer funnel) | `review.page_viewed`, `review.session_started`, `review.rating_selected`, `review.service_selected`, `review.question_answered`, `review.questionnaire_completed`, `review.private_feedback_submitted`, `review.review_collected`, `review.review_generated`, `review.review_generation_failed`, `review.review_edited`, `review.review_copied`, `review.google_redirected` |
| Review Collector (config-time) | `review.questionnaire_published`, `review.niche_questionnaire_published` |

Every `subscription.*` and `entitlement.changed` event already carries a
full "billing-fact snapshot" (plan name, billing interval, amount,
currency, renewal mode) rather than just an ID — added specifically so
`analytics-service` never has to re-derive historical billing facts from a
live, mutable `Plan` row. This is the reference pattern for any new event
that represents a state change with commercial or reporting significance:
**carry the facts, not just the reference**, since the referenced row can
change or be deleted later.

## 3. Consumer map (who listens to what, today)

| Consumer | Bound events |
|---|---|
| `instagram-service` (4 workers) | `automation.matched`, `workflow.published`, `instagram_message.received`, `instagram_postback.received`, `entitlement.changed`, `plan.free_changed` |
| `automation-service` (2 workers) | `comment.received`; `capability.changed`, `instagram_status.changed`, `entitlement.changed`, `plan.free_changed` |
| `usage-service` | `automation.matched`, `dm.sent`, `public_reply.sent` |
| `analytics-service` | 28 events (`SUBSCRIBED_EVENT_NAMES` in `analytics-service/app/services/event_mapper.py`) — no `review.*`, `gmb.*`, `whatsapp_*`, `capability.changed`, `entitlement.changed`, `plan.free_changed`, `public_reply.sent` or `link.clicked` |
| `notification-service` | 25 events (`ROUTING_KEYS` in `notification-service/app/workers/notification_event_consumer.py`). 20 can produce a notification when a rule for them is enabled; the other 5 (`user.registered`, `workflow.completed`, `payment.dispute_created`, `subscription.created`, `trial.ended`) are received and deliberately discarded (no template variables are defined for them, so no rule can use them). Of the 20: `workflow_step.failed` has Phase 0's `workflow_failed` rule, seeded **enabled**; 16 are covered by the 17 Phase 1 rules, seeded **disabled**; 3 (`subscription.past_due`, `review.private_feedback_submitted`, `review.review_collected`) have **no seeded rule**, only 4 disabled activation payloads in `docs/notifications/activation/`: `subscription_past_due`, `review_collected`, and two for `review.private_feedback_submitted` (split by PR #17): `review_private_feedback_received` (IN_APP only, one per feedback) and `review_private_feedback_email` (EMAIL only, at most one per business per UTC hour) (`docs/notifications/PHASE1_EVENTS.md`). High-volume events are never bound (`NEVER_BOUND_HIGH_VOLUME_EVENTS`). Re-verified 2026-12-23 at `d900a2e` |
| `whatsapp-service` | `whatsapp_message.received`, `whatsapp_message.status_updated` |
| *(none)* | `gmb.review.discovered` — the durable queue `gmb_review_discovered_events`, pre-declared by `gmb-review-sync-worker`, still has **no consumer**, so it grows without bound (runbook §4); notification-service receives the same event through its own queue. 14 registered events have no bound queue at all and are dropped by the broker: `link.clicked` and the 13 `review.*` events other than `review.private_feedback_submitted` and `review.review_collected` (bound by notification-service since Phase 1B, 2026-12-23; owner notifications, no rule until an administrator creates one from its activation payload). `gmb.status.changed` is no longer unbound: notification-service binds it since Unified Notifications Phase 1. |

*(Consumer map re-verified 2026-10-12 at `ee0f90d`; it previously omitted `whatsapp-service`, the watermark
consumer's `plan.free_changed` binding, and said analytics consumed 27 events. Re-verified 2026-12-23 at `d900a2e`
for the `notification-service`, `analytics-service` and no-consumer rows: `ROUTING_KEYS` 25, `SUBSCRIBED_EVENT_NAMES` 28,
`EVENT_REGISTRY` 56, of which 14 have no consumer.)*

## 4. Design gap this exposes, and how the target design closes it

`notification-service` proves that **binding to an event is cheap, but
acting on it requires an explicit rule** — of its 25 bound event types, 5
are received and discarded because no notification is defined for them,
and of the other 20 only `workflow_step.failed` has a rule that ships
enabled: the rest notify nobody until an administrator enables (or, for
3 of them, first creates) a `NotificationRule`. This is not an architecture flaw; it's evidence the
event-bus/registry pattern already generalizes correctly — the missing
piece is product configuration (rules/templates), not new plumbing. The
same will be true for every future consumer: adding a new event to
`EVENT_REGISTRY` is necessary but not sufficient — the consuming domain
still needs its own rule/handler for that event to have an effect. Note
this explicitly in any future work rather than assuming "the event exists"
means "something happens."

## 5. Future event namespaces (additive, same registry/exchange)

New domains register new events the same way `payment.*`/`gmb.*` do today
— no new exchange, no new registry mechanism, just new `BaseEvent`
subclasses and `EVENT_REGISTRY` entries.

| Namespace | Example events | Published by |
|---|---|---|
| `contact.*` | `contact.created`, `contact.updated`, `contact.identity_linked`, `contact.merged` | Core Platform Service |
| `conversation.*` | `conversation.started`, `conversation.message_received`, `conversation.message_sent` | Core Platform Service / Channel adapters |
| `whatsapp.*` | **Built (Phase 1A–1D, different naming than this namespace):** `whatsapp_message.received`, `whatsapp_message.status_updated` — see `06-channel-architecture.md` §3 and `whatsapp-service`'s own event consumer. **Future (not built):** the generalized `whatsapp.message.sent`/`whatsapp.message.delivered`/`whatsapp.message.read` names shown here, and migrating the built events onto this namespace's convention. | WhatsApp channel (`whatsapp-service`, in progress) |
| `appointment.*` | `appointment.created`, `appointment.completed`, `appointment.cancelled` | Core Platform Service |
| `order.*` | `order.created`, `order.paid`, `order.shipped`, `order.delivered` | Core Platform Service |
| `invoice.*` | `invoice.created`, `invoice.paid` | Core Platform Service (business invoices) or `payment-service` (billing invoices) — see `03-data-architecture.md` §2 for which is which |
| `integration.*` | `integration.connection_created`, `integration.connection_revoked`, `integration.action_failed` | `integration-service` |
| `flow.*` | `flow.execution_started`, `flow.execution_completed`, `flow.execution_failed`, `flow.step_waiting` | Flow Runtime (generalized from today's `workflow.*`/`workflow_step.*`) |
| `review.*` | **Built (RC-1):** `review.page_viewed`, `review.session_started`, `review.rating_selected`. **Built (RC-2):** `review.service_selected`, `review.question_answered` (carries no answer content — question id/version/kind only), `review.questionnaire_completed`. **Built (RC-2 AI):** `review.questionnaire_published` — a *config-time* event (no session/campaign/location chain), `generated_by` MANUAL\|AI, `business_id` null for the global template. **Built (RC-8):** `review.niche_questionnaire_published` — the niche-level sibling of `review.questionnaire_published`, published when a combined (niche-scoped) questionnaire version goes live; carries `niche_id`/`niche_slug` instead of `service_id`/`service_slug`, same config-time, no-question-text discipline. **Built (RC-3):** `review.private_feedback_submitted`, `review.review_collected` — the two terminal funnel steps, content-free (only rating / row id / lengths / server-derived service+version ids + answer counts; never the customer's feedback or words), standard `business_id→location_id→campaign_id→session_id` chain, enqueued in the same DB transaction as the row + state change, exactly one per first submission (idempotent replay emits nothing). **`event_version=2` (Phase 1B, 2026-12-23):** both add `user_id`, the business owner (`review.businesses.user_id`, resolved server-side from campaign → location → business) — the notification recipient, never the customer; optional in the contract only so version-1 rows already in the outbox still publish. **Built (RC-4):** `review.review_generated` (every SUCCEEDED AI-generation attempt incl. regenerations — `attempt` distinguishes; carries `provider`/`model`/`generated_text_length`, never the text), `review.review_generation_failed` (every FAILED attempt — `attempt`/`error_kind`, an ops signal; never changes the session), `review.review_edited` (first customer edit of an attempt only — `edited_text_length`, never the text). Same content-free / same-DB-transaction / standard-chain discipline. **Built (RC-5):** `review.review_copied` (every `POST /review/copy` — carries `generated_review_id`, a coarse `source` `GENERATED`\|`EDITED` flag, `effective_text_length`, `copy_count`; never the text), `review.google_redirected` (every `POST /review/redirect` — `generated_review_id` + `redirect_count`; **no URL**, no text). Sendlo never submits to Google — these are copy / handoff beacons; emitted on every call (not just the first), enqueued in the same DB transaction as the `review_handoffs` upsert. Nothing further reserved. **RC-6 (owner analytics) adds NO event** — the owner dashboard is computed **live from review-service's own operational tables**, per the RC-0 lock ("must never depend on RabbitMQ delivery"). `analytics-service` still does **not** subscribe to any `review.*` routing key; wiring it up (into `raw_events` / rollups, keyed on `business_id`) for cross-product metrics remains the "add the consuming rule later" future task — the 15 content-free `review.*` events are ready for it with zero further review-service change. | `review-service` (Review Collector), via a transactional outbox (`review.review_outbox`) so the owner dashboard never depends on RabbitMQ delivery |

**Relationship to today's `workflow.*`/`workflow_step.*` events:** these
are Instagram-specific today (published by automation-service/instagram-service).
When the Flow Runtime generalizes (see `05-automation-architecture.md`),
new `flow.*` events are added alongside them — `workflow.*` is not
renamed or removed, since `analytics-service` and others already consume
it by exact name. A future consumer that wants "any flow event regardless
of channel" listens to both namespaces during the transition; nothing is
forced to migrate on a deadline.

## 6. Versioning rule

`event_version` already exists on `BaseEvent` and is already used in
practice (`subscription.*` events are `event_version=2`, having grown
fields since v1). The rule going forward, matching that precedent:

- **Adding an optional field** does not require a version bump.
- **Adding a required field, or changing a field's meaning**, bumps
  `event_version` and is treated the same as an API breaking change (see
  `10-api-architecture.md`) — existing consumers must keep working against
  the old shape until they're explicitly migrated, exactly as `analytics-service`
  presumably already tolerates both `subscription.*` v1 and v2 shapes
  today (verify at implementation time; don't assume without checking).
- **Never remove an event name** a consumer already binds to. Deprecate by
  ceasing to publish it only after confirming (by reading the actual
  consumer code, not assuming) that nothing still depends on it.

## 7. Retry / dead-letter / idempotency — reused, not redesigned

Every future producer/consumer uses exactly what exists today:

- Outbox pattern (durable row in the producer's own DB + a poller/worker)
  for anything that must never silently lose an event — the same pattern
  `webhook-service` and `payment-service` already use, and the pattern any
  new Channel's inbound ingestion should copy exactly (see
  `06-channel-architecture.md`).
- Consumer-side Redis idempotency lock, DB-level unique constraints as the
  hard backstop when Redis is unavailable (webhook-service and
  payment-service both already do both, not just one).
- Per-queue DLQ declared with the shared `dead_letter_queue_arguments`
  helper — no new DLQ mechanism needed.
