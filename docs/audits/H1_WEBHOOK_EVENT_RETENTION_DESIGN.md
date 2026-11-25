# Webhook events for deleted accounts: retention design (H1 / M-2, 2026-11-25)

Status: **design only; not implemented** (revised 2026-11-25 for Meta account-id reuse, M-3; marker supersession corrected, M3-A). Implementing it needs the legal and product decisions in section 4, and approval to change `webhook-service`. AGENTS.md §5 lists it as production-critical: it handles live third-party webhooks.

## 1. The problem (verified in code)

- `webhook-service` verifies each Meta webhook's signature, then **stores it first** in `webhook.events`. It resolves the account later, in the outbox worker (`app/workers/outbox_worker.py`, module docstring steps 1–3).
- An event whose account can't be resolved is retried with backoff and then marked `FAILED`. Nothing in `webhook-service/app` ever deletes or prunes events: there is no retention job and no TTL.
- The account deletion's `webhook-service` step deletes the events for the user's account ids. It runs before the Instagram and WhatsApp steps, which still know those ids (`DEPENDS_ON`). It can only delete events that already exist.
- **After deletion, Meta keeps sending events:**
  - WhatsApp numbers can't be unsubscribed from Sendlo's side; a System User token can only be revoked in Meta Business Manager.
  - Instagram unsubscription in `instagram-service`'s purge is best-effort: failures are counted, not retried.
- So events addressed to a deleted user's Instagram account or WhatsApp number keep landing in `webhook.events`, unresolved and `FAILED`, forever. They hold third-party message content, sender ids and phone numbers.

## 2. What the existing policy already says

- The deletion's category for these rows is `messaging_events` (`STEP_CATEGORY`).
- It isn't listed in `CATEGORY_OUTCOME`, so the outcome is **deleted**. D6 retains only billing, review and GMB history.
- Deleting post-deletion events for a purged account is therefore *consistent* with the existing deletion outcome. What isn't decided is:
  - (a) how long the purged-account marker may be kept, the same open question as analytics' `purged_subjects` (D1);
  - (b) what to do with unresolved events for accounts Sendlo **never** knew (misrouted, test or stale apps). No deletion covers those, so they need a general retention period.

## 3. Recommended design (revised 2026-11-25 for Meta account-id reuse, M-3; marker rule corrected, M3-A)

**Why the first version was wrong.** Both the Instagram and the WhatsApp purge delete the account rows, so the same Meta id can later be connected again: by a new Sendlo identity (a re-registered person always gets a new user id, D6), or by a different business. A purged-account marker checked *before* resolving the account would then drop the new owner's legitimate events.

**Why the second version was wrong (M3-A).** It let *any* successful resolution of the Meta id supersede the marker. But the deletion plan runs the webhook-service step **before** the instagram-service and whatsapp-service purges (`DEPENDS_ON` in `admin-service/app/services/account_deletion_worker_service.py`: webhook-service needs the Meta ids those services still hold). Until those purges remove the Redis mapping, every event for the id still resolves, to the identity being deleted, so the deletion would cancel its own marker. A mapping left behind for the old identity would do the same later (see "Stale mappings" below).

The rules below key everything on the **Sendlo identity** the mapping names. Nothing is inferred from Meta timestamps.

### What the outbox can see

- The outbox resolves an event from the Redis account-mapping cache only. An entry counts only when it exists and has `connected = true`.
  - Instagram: `InstagramAccountCacheEntry(user_id, instagram_account_id, connected)`.
  - WhatsApp: `WhatsAppAccountCacheEntry(user_id, whatsapp_account_id, connected)`.
- An entry therefore names the Sendlo `user_id` and the internal account row id. These are the identity signals these rules use.
- The Meta identifiers on the webhook (receiving Instagram user id or phone number id, sender ids, Meta timestamps) identify the business asset, not the Sendlo identity, and are never used for ownership.

### Rules

1. **Resolve first.** The outbox resolves every event against the current mapping, exactly as today. A marker is consulted only for an id that has one.
2. **A live mapping to a different identity always wins.** If the Meta id maps (`connected = true`) to an account whose `user_id` is **not** the identity recorded in the id's current marker, the event belongs to that account and is processed normally.
3. **A mapping to the purged identity is not a live mapping.** If the Meta id maps to the identity recorded in its current marker (same `user_id`, or the same internal account id), the event is treated as **unresolved**: it isn't published, and it's retried like any unresolved event. This covers events during the deletion, before the owning service's purge removes the cache entry, and stale entries left behind afterwards. Such a mapping never supersedes the marker.
4. **Drop only when unresolved, retries exhausted, and a current marker applies.** An event is dropped as belonging to a purged account only when both of these hold:
   - it's still unresolved (under rule 3 or plainly unmapped) after the outbox's normal retry window (8 attempts with capped exponential backoff, ending in `FAILED`);
   - a marker exists for its `(channel, meta_id)` and is **not superseded**.

   Never drop on the first unresolved attempt. webhook-service, instagram-service and whatsapp-service share no transaction, so a just-reconnected account may not be in the cache yet. The retry window is the grace period.
5. **Only a different identity supersedes a marker.**
   - The table is `webhook.purged_accounts(account_hash PK, channel, purged_subject_hash, purged_account_hash, purged_at, superseded_at NULL)`. See Part A for the hashes.
   - `superseded_at` is set only when a connect or reconnect for the Meta id has succeeded for an account whose `user_id` hashes to a **different** `purged_subject_hash`, **and** whose internal account id hashes to a different `purged_account_hash`.
   - Either of two signals may set it, whichever comes first. Both apply the same comparison, and both are idempotent:
     - a new internal call from the owning service after its connect commits (it passes channel, Meta id, internal account id and `user_id`);
     - the outbox resolving an event, under rule 2, to such a different identity.
   - The deletion itself can't supersede its own marker: every mapping it can see names the purged identity (rule 3).
   - Rule 4 ignores a superseded marker.
   - If the same id is purged again later, the purge upserts the marker with the new identity hashes, a new `purged_at` and `superseded_at = NULL`.
6. **The decision is taken at outbox time and recorded.**
   - A dropped row is deleted, since it belongs to `messaging_events`, a category the deletion policy deletes. The drop is logged with counts only (`webhook_event.dropped_purged_account`, channel, count).
   - An event held under rule 3 is logged with counts only (`webhook_event.held_mapping_names_purged_identity`, channel, count), so a stale mapping is visible to operations. The outbox never deletes or rewrites another service's cache entry.
   - A retained row stays `FAILED` and falls under Part B.
7. **Ingestion and signature verification are unchanged.** The row is written after the signature check, exactly as today, and Meta still gets its fast 200. Nothing here makes a Meta call.
8. **D6-retained records are out of scope.** Only `webhook.events` rows are ever removed: never review, GMB or billing history, and never a PUBLISHED or PENDING event.

### Stale mappings for the old identity

The cache has no expiry. These paths can leave or re-write an entry for the identity being deleted:

- **Purge ordering.** Each purge deletes its cache keys before its own transaction commits. A cache rebuild (`rebuild_instagram_account_cache`, which writes every account row it reads) or a connect-time write that read the account before the commit can re-write a `connected = true` entry after the delete.
- **Token-refresh failure branch.** instagram-service's token refresh re-writes the mapping with `connected = false` for an account it already loaded. The outbox already treats `connected = false` as unresolved, so this entry can't resolve.

Under rule 3, a `connected = true` entry naming the purged identity is treated exactly like no mapping: events are held, then dropped after the retry window, and the marker stays armed. So a stale entry can't cancel the marker or route events to a deleted account. Removing the entry is an operations repair (re-run the owning service's purge cache cleanup), prompted by the rule 6 log line.

### Part A: the purged-account marker

- `account_hash = sha256("sendlo-purged-account:v1:" + channel + ":" + meta_id)`.
- `purged_subject_hash = sha256("sendlo-purged-subject:v1:" + <user uuid>)`, the same format as `sendlo_shared.purged_subjects`, so the same identity gives the same hash everywhere.
- `purged_account_hash = sha256("sendlo-purged-account-row:v1:" + channel + ":" + <internal account id>)`.
- All three are pseudonymous, with no message content. Anyone holding the UUID can recompute them, as for `purged_subjects`. Retention is D1.
- The webhook-service purge step already receives the user's Meta ids and the identity from admin-service. It upserts one marker per id in the same transaction as its delete, under a per-id advisory lock, the same discipline as `sendlo_shared.purged_subjects`.
- The outbox compares a mapping's `user_id` and internal account id by hashing them the same way, and applies rules 1 to 6.
- **Abandoned deletion.** If a deletion is abandoned after the webhook step (it never reaches the identity step), the markers keep holding the still-existing account's events under rule 3. Releasing them needs an explicit, audited operator action, specified with the implementation (open point 5 in section 4). It must never happen automatically.

### Part B: general retention for unresolved events

- A periodic sweep deletes rows that are `FAILED`, never published, **and still unresolved when the sweep runs** (rule 3 counts as unresolved).
  - It re-resolves each candidate against the live mapping first. One that now resolves under rule 2 is re-queued (`PENDING`) for normal processing instead of being deleted.
  - It never touches `PUBLISHED` or `PENDING` rows.
- It applies only to rows older than `WEBHOOK_UNRESOLVED_RETENTION_DAYS`. **It's off by default.**
- A dry-run mode logs counts without deleting, and every pass logs counts per channel.
- The period is decision 2 below and must not be invented in code.

### Examples

1. **The same identity still resolves during the deletion.**
   - The webhook step writes the marker, recording the user's identity. instagram-service and whatsapp-service haven't purged yet, so the cache still maps the id to that user.
   - Events now resolve to the purged identity, so rule 3 treats them as unresolved: not published, retried, and the marker is **not** superseded.
   - The owning service's purge then deletes the mapping. The held events stay unresolved and are dropped once their retries are exhausted (rule 4).
2. **The old identity's cache entry remains stale.**
   - A rebuild racing the purge re-writes a `connected = true` entry for the deleted user.
   - Every event resolves to the purged identity: held under rule 3, dropped after the retry window. It's logged as `held_mapping_names_purged_identity`, and the marker stays armed.
   - A `connected = false` entry from the token-refresh failure branch is plainly unresolved, with the same outcome.
3. **The old identity is fully purged, and no live mapping exists.**
   - Meta keeps sending events for the number or account. Each stays unresolved, exhausts its retries, and is dropped because a current marker applies (rule 4).
   - Events for ids that never had a marker (never connected, test apps) stay `FAILED`. They follow Part B's retention once a period is approved.
4. **A different Sendlo identity reconnects the same Meta account id.**
   - A new person (a new `user_id`, even if it's the same human re-registered, D6) or a different business connects the id. The connect commits, and the cache maps the id to the new account.
   - The owning service's post-connect call, or the outbox's first resolution under rule 2, compares identities: different `user_id` and different internal account id. So the marker is superseded.
   - Every later event resolves to the new owner and is processed. Nothing is dropped.
   - The race: an event evaluated just before the new mapping is visible is unresolved, so it's retried with backoff and resolves on a later attempt. Only an event *still* unresolved after the whole window can be dropped, and only against a marker that isn't superseded. The remaining gap is a reconnect that becomes visible only after an event's retries are exhausted. The retry window bounds it, and lengthening that window for marked ids is a configuration choice.
5. **A delayed old event arrives after the new identity connects.**
   - It resolves to the *new* owner, because resolution is by Meta id and the id now maps to the new account.
   - **The limitation:** the Meta identifiers on a webhook identify the business asset, not the Sendlo identity that owned it at a given moment. So a message a third party sent while the old owner was connected can't reliably be told apart from one sent to the new owner using the identifiers available.
   - Meta's event timestamp isn't an ownership signal. It can be delayed or retried, and it reflects the sender's action, not Sendlo's connection state.
   - This design therefore does **not** try to attribute such an event to the deleted identity, and never infers ownership from timestamps. These events get today's behaviour: they're processed for whoever is connected. Changing that is decision 4 below, a product and legal decision, not a technical inference.

### Tests to add with the implementation

- Rule 2: an event for a marked id that resolves to a *different* identity is processed, never dropped, and supersedes the marker.
- Rule 3: an event resolving to the *purged* identity (same `user_id`, or same internal account id) is held, is not published, and doesn't supersede the marker. This covers both during the deletion (before the owning purge) and a stale `connected = true` entry afterwards.
- Rule 4: an unresolved event for a marked id is retried normally, and dropped only after its retries are exhausted.
- Rule 5: the post-connect call supersedes only for a different identity. The same identity, including the post-connect call made by a cache rebuild or a token refresh, leaves the marker armed, and a later purge of the same id re-arms it.
- Example 4's race: an event first evaluated before the reconnect is visible resolves on a retry.
- Example 5: a delayed old event after the reconnection is processed for the new owner. This pins the documented behaviour until decision 4.
- Part B: re-resolution re-queues instead of deleting; only old, FAILED, unresolved rows are deleted; dry-run deletes nothing.
- Signature verification is unchanged: bad signatures are still rejected at ingestion.

## 4. Decisions needed before implementation

1. **D1, extended:** how long may a purged-account marker be kept? It's the same question already open for `analytics.purged_subjects` and the new `usage.purged_subjects`.
2. **Retention for unresolved webhook events** that belong to no known account: the value of `WEBHOOK_UNRESOLVED_RETENTION_DAYS`, and whether it should be on in production.
3. **Approval to change `webhook-service`**, under AGENTS.md §5.
4. **Events sent before the current owner connected** (example 5): keep today's behaviour (processed for the connected owner), or hold or drop them. It's a product and legal decision about third parties' messages, which the Meta identifiers can't settle.
5. **Releasing markers for an abandoned deletion** (Part A): who may release them, how it's audited, and how long held events may wait first. This needs specifying before implementation.

Until then, the gap is a documented residual risk (runbook, *What the restriction covers*).
