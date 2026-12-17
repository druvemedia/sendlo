# Sendlo WhatsApp Backend: Complete Audit and Development Gap Analysis

| | |
|---|---|
| Date | 2026-11-25 |
| Type | Stage 1, audit and report only. No code, configuration, test or other documentation was changed. |
| Repository | `backend/` on branch `feature/gmb-autofix-p3-services` (another session's GMB work). HEAD was `7256323` at the start and `219d105` at the end; both are GMB-only commits. |
| WhatsApp code baseline | The last commit touching `whatsapp-service/` is `b54a0b1` (2026-11-25, H1 account restriction). `origin/main` is 4 commits behind this branch, and none of those 4 touch WhatsApp. |
| Production | **Not inspected live.** Per standing rule, production access needs explicit approval for each task. Production findings come from `docs/audits/PRODUCTION_READONLY_PREFLIGHT_2026-11-07.md` and are marked **UNVERIFIED** for today. |
| Tests run | Isolated throwaway containers (Postgres 16 on 56432, Redis 7 on 56380, RabbitMQ 3.13 on 56673), removed afterwards. The GMB session's `gmbtest-*` containers were not touched. |

Evidence markers used throughout: **[F]** verified fact (code read or command run), **[I]** inference from facts, **[U]** unverified.

---

## 1. Executive summary

`whatsapp-service` is a small, well-engineered, heavily documented service. It covers:

- manual account connection;
- an inbox (conversations, message history, read state);
- free-form **text** replies through a durable outbound queue;
- delivery/read status tracking;
- a realtime WebSocket notification channel.

The outbound queue (H3, `590a39a` and later) is the strongest part of the codebase. It has:

- atomic compare-and-set state transitions;
- a conservative `UNKNOWN` state that is never retried automatically;
- stale-claim recovery;
- bounded retry;
- outcome-persistence retry;
- crash-safe reconstruction of the message row.

All 389 whatsapp-service tests and all 98 webhook-service tests pass. `alembic check` reports no drift between the models and the migrations [F].

The service is **not yet a usable WhatsApp product, and not deployable to customers as-is**, for five reasons:

1. **Inbound delivery depends on a Meta setup step that Sendlo never performs.** No code subscribes a connected WABA to Sendlo's Meta app (`POST /{waba_id}/subscribed_apps`). webhook-service verifies every webhook against a single `META_APP_SECRET`. A customer who pastes a System User token from *their own* Meta app will therefore never have their inbound messages reach Sendlo. The connect step validates the token, but nothing checks that webhooks will actually arrive. No inbound means no conversations, and replies are only possible inside an existing conversation. [F code, I consequence]
2. **Inbound messages can be lost from the inbox without anyone noticing.** Any exception in the inbound consumer, including a brief database blip, sends the RabbitMQ message straight to a dead-letter queue. There is no retry and no replay tooling. Separately, an inbound event for a number whose Redis routing entry is missing (Redis data loss, or the account disconnected) is retried 8 times by webhook-service and then marked `FAILED` permanently. There is no WhatsApp cache-rebuild or event-replay tool. [F]
3. **Production does not run the service.** As of 2026-11-07 the `whatsapp` schema did not exist and the deployed revision predated the outbound queue. Separately, the webhook outbox worker was crash-looping, and no Meta webhook had been stored since 2026-08-31. The health endpoint reports healthy even with no schema. [F as of 11-07, U today]
4. **The webhook signature secret defaults to an empty string**, and no production guard rejects that. If `META_APP_SECRET` is unset in an environment, anyone can forge inbound WhatsApp messages and statuses. [F code, U production value]
5. **Large parts of WhatsApp Business Platform functionality are not built:**
   - templates, so Sendlo cannot message outside the 24-hour window or start a conversation;
   - media;
   - interactive messages;
   - contacts and opt-in/opt-out;
   - business profile;
   - Embedded Signup;
   - automation;
   - analytics.

   This is by design (AGENTS.md §10 limits WhatsApp to phased, approved scope), but it defines the backlog.

**Verdict: DEVELOPMENT IN PROGRESS** (see §20). The implemented scope is reliable on the outbound side. It is not yet a safe or functional production feature.

---

## 2. Repository and architecture overview

### 2.1 Git state [F]

| Item | Value |
|---|---|
| Repository root | `C:/Project/sendlo/backend` (the parent `C:/Project/sendlo` is not a git repo) |
| Branch | `feature/gmb-autofix-p3-services` (do not switch: shared worktree, see §19) |
| HEAD at audit end | `219d105 feat(gmb): add services proposal API and owner approval` (committed by the GMB session **during** this audit) |
| Uncommitted at audit start | 7 modified and 3 untracked files, all under `gmb-service/` and `docs/audits/AI_GMB_AUTOFIX_P3_*`. No WhatsApp overlap. All of them were committed as `219d105` during the audit. |
| Worktrees / stashes | One worktree; no stashes |
| Historical references | `590a39a` (2026-10-02, outbound queue), `ce3da4a` (2026-10-03, CI compose fix) and `780b575` (2026-10-04, docs remediation) all exist and are ancestors of HEAD and `origin/main` |

WhatsApp commit history (`git log --all -- whatsapp-service`):

| Commit | Date | Summary |
|---|---|---|
| `e8600f9` | 2026-08-28 | Phase 1A: service, manual connect |
| `1a1b841` | 2026-08-28 | Webhook ingestion (webhook-service) |
| `c7c6305` | 2026-08-28 | Phase 1C: inbox, manual reply, statuses |
| `1537da0` | 2026-09-03 | Phase 1D: realtime |
| `590a39a` | 2026-10-02 | H3: durable async outbound, retry, stale recovery, status endpoint |
| `a17b6d9` | 2026-10-03 | Worker exception isolation, outcome-persistence retry |
| `70a3ebf`, `ef253f5` | 2026-11-06/07 | Account deletion V1.1: purge, phone-number-ids, restriction snapshot |
| `b54a0b1` | 2026-11-25 | H1: account-restriction enforcement on connect, send and the worker |

### 2.2 Runtime topology [F]

```mermaid
flowchart LR
  Meta[(Meta Cloud API)] -- "POST /webhook (HMAC META_APP_SECRET)" --> WH[webhook-service API]
  WH -- "INSERT webhook.events (unique per wamid/status)" --> PG[(Postgres)]
  OW[webhook outbox-worker] -- "poll PENDING events" --> PG
  OW -- "GET whatsapp_account:by_phone_number_id:*" --> R[(Redis)]
  OW -- "publish whatsapp_message.received / status_updated" --> MQ[(RabbitMQ events exchange)]
  MQ --> IC[whatsapp-inbound-consumer]
  IC -- "conversations / conversation_messages" --> PG
  IC -- "PUBLISH whatsapp:events:user:{id}" --> R
  App[Web / mobile client] -- "REST /api/v1/whatsapp/*" --> NG[Nginx] --> API[whatsapp-service API]
  API -- "INSERT whatsapp_outbound_sends (QUEUED)" --> PG
  API -- "connect: GET /{phone_number_id}" --> Meta
  API -- "cache account mapping" --> R
  App -- "WS /realtime/stream?ticket=" --> NG --> API
  API -- "SUBSCRIBE whatsapp:events:user:{id}" --> R
  OWK[whatsapp-outbound-worker] -- "claim / mark_* / reconstruct" --> PG
  OWK -- "POST /{phone_number_id}/messages" --> Meta
  OWK -- "message.created" --> R
```

| Component | File(s) | Notes |
|---|---|---|
| API (FastAPI) | `whatsapp-service/app/main.py`, `app/api/router.py` | Shared `create_app`; health checks the database and Redis only (`main.py:35-39`) |
| Inbound consumer | `app/workers/whatsapp_inbound_consumer.py` | One queue `whatsapp_inbound_events`, two routing keys, DLQ `…dlq` |
| Outbound worker | `app/workers/whatsapp_outbound_worker.py` | Polls every 2 s, batches of 50, sequential, no RabbitMQ |
| Webhook ingestion | `webhook-service/app/api/v1/webhook.py`, `app/services/webhook_service.py`, `payload_parser.py`, `signature.py` | Shared Meta endpoint for Instagram and WhatsApp |
| Webhook to bus | `webhook-service/app/workers/outbox_worker.py:83-264` | Resolves the account through the Redis cache, publishes events |
| Shared library | `shared-lib/sendlo_shared/{event_bus,rabbitmq,redis,security,cache/whatsapp_account.py,account_restrictions.py}` | |
| Schema | Postgres schema `whatsapp`: 6 tables plus `alembic_version` | |
| Compose | `docker-compose.yml:403-454`: `whatsapp-service`, `whatsapp-inbound-consumer`, `whatsapp-outbound-worker`. `docker-compose.prod.yml` adds Redis auth, `noeviction` and AOF. | Migrations are run by hand (no migrate step in compose) |
| Nginx | `infra/nginx/conf.d/sendlo.conf:77-80, 322-341, 429, 523-529` | `/api/v1/whatsapp` prefix; WebSocket exact-match with 3600 s read timeout; `/internal/*` not routed |
| Redis keys | `whatsapp_account:by_phone_number_id:{id}` (no TTL), `whatsapp:realtime:ticket:{t}` (30 s), `whatsapp:events:user:{id}` (pub/sub), `event_processed:whatsapp_inbound_events:{event_id}`, rate-limit keys, legacy `whatsapp_send:*` (dead path) | |

---

## 3. Current implementation inventory [F]

| Endpoint | Auth | Handler | Status |
|---|---|---|---|
| `POST /api/v1/whatsapp/accounts/connect` | JWT; IP rate limit 10/60 s; restriction gate inside the service | `accounts.py:33-56` → `account_service.py:50-91` | Working |
| `GET /api/v1/whatsapp/accounts` | JWT | `accounts.py:59-68` | Working (unpaginated, unordered) |
| `POST /api/v1/whatsapp/accounts/{id}/disconnect` | JWT | `accounts.py:71-79` | Working (local only) |
| `GET /api/v1/whatsapp/conversations` | JWT | `conversations.py:25-56` | Working (N+1 unread counts) |
| `GET /api/v1/whatsapp/conversations/{id}/messages` | JWT | `conversations.py:59-77` | Working (oldest-first, offset paging) |
| `POST /api/v1/whatsapp/conversations/{id}/read` | JWT | `conversations.py:80-91` | Working |
| `POST /api/v1/whatsapp/conversations/{id}/messages` | JWT plus unrestricted user | `conversations.py:94-128` → `queue_outbound_send` | Working (text only, `201`) |
| `GET /api/v1/whatsapp/conversations/{cid}/outbound/{sid}` | JWT | `conversations.py:131-153` | Working |
| `POST /api/v1/whatsapp/realtime/ticket` | JWT | `realtime.py:52-65` | Working |
| `WS /api/v1/whatsapp/realtime/stream?ticket=` | Single-use ticket | `realtime.py:113-152` | Working |
| `DELETE /api/v1/internal/users/{user_id}/purge` | Admin credential | `internal_whatsapp_account.py:21-33` | Working |
| `GET /api/v1/internal/users/{user_id}/phone-number-ids` | Admin credential | `internal_whatsapp_account.py:36-46` | Working, **undocumented** |
| `GET /api/v1/internal/whatsapp-outbound-sends/{id}` | Admin credential | `internal_whatsapp_outbound_send.py:34-52` | Working (UNKNOWN rows only) |
| `GET /api/v1/internal/account-restrictions/status` | Admin credential | `router.py:40-48` (shared builder) | Working, **undocumented** |

Tables: `whatsapp_accounts`, `conversations`, `conversation_messages`, `whatsapp_unmatched_statuses`, `whatsapp_outbound_sends`, `account_restriction_snapshot`.

Dead code: `ConversationService.send_reply` (`conversation_service.py:234-341`) and its Redis idempotency keys. No route reaches it, but it is still tested.

---

## 4. Account management audit

| Capability | Status | Evidence |
|---|---|---|
| Manual connection (WABA ID, Phone Number ID, System User token) | IMPLEMENTED | `account_service.py:50-91` validates with `GET /{phone_number_id}?fields=verified_name,display_phone_number,quality_rating` (`whatsapp_client.py:101-130`) before persisting |
| Meta Embedded Signup | **NOT IMPLEMENTED** | `config.py:7-11` says it is explicitly deferred; no code |
| WABA webhook subscription (`subscribed_apps`) | **NOT IMPLEMENTED** | No call anywhere (`grep subscribed_apps` finds nothing). See §8.1. |
| WABA ID validation | **PARTIAL** | `waba_id` is stored as typed and never checked against the phone number (Meta's phone-number response is not compared to the WABA) |
| Token encryption at rest | IMPLEMENTED | `EncryptedString` (Fernet), `whatsapp_account.py:54-57`. Production refuses the public dev key (`config.py:124-128`). |
| Token never in responses | IMPLEMENTED | `WhatsAppAccountResponse` (`schemas/whatsapp_account.py:17-26`) has no token field |
| Account listing | IMPLEMENTED | Unpaginated, unordered |
| Disconnect | IMPLEMENTED (local only) | Sets `connected=false` and rewrites the cache entry. The token remains stored, encrypted, until the account is purged. |
| Connection health / revalidation | **NOT IMPLEMENTED** | Nothing rechecks a stored token. Expiry or revocation shows up only as outbound `FAILED` (401/403 → `CONFIRMED_REJECTED_TERMINAL`). There is no `connected` downgrade and no user notification. |
| Credential expiration / rotation | **NOT IMPLEMENTED** | There are no expiry columns. Rotation happens only by reconnecting the same number (upsert). |
| Multiple accounts per user | IMPLEMENTED | One row per phone number; the user can own many |
| Multiple numbers per WABA | IMPLEMENTED (data model) | `waba_id` is an indexed grouping column; no WABA-level entity or API |
| Ownership | IMPLEMENTED | Ownership is per `user_id` (from the JWT). A cross-user claim of the same number returns `409` permanently, even after disconnect (`whatsapp_account_repository.py:28-84`, WA-1 C2). Number transfer is an open product decision. |
| Business / workspace ownership | NOT APPLICABLE today | No workspace or tenant model exists repo-wide (`docs/architecture/09-security-tenancy.md`) |
| `quality_rating` | **PARTIAL** | Requested from Meta (`whatsapp_client.py:111`) but discarded, never stored |

---

## 5. Inbox and conversation audit

| Capability | Status | Evidence / notes |
|---|---|---|
| Conversation listing | IMPLEMENTED | `last_message_at DESC NULLS LAST`, offset paging, no tiebreaker (`conversation_repository.py:104-118`) |
| Unread counts | IMPLEMENTED | REST (`unread_count`, `last_read_at`) and realtime. One `COUNT` query per conversation, an N+1 at `conversations.py:39-41` (up to 101 queries per page of 100). |
| Message history | IMPLEMENTED | Ordered by `occurred_at` ascending only (`conversation_message_repository.py:247`). Page 1 is the **oldest** page, so clients must compute the last page. With no tiebreaker on equal-second timestamps, page order is unstable. Offset paging shifts as new messages arrive. |
| Incoming messages | IMPLEMENTED (persistence) | `record_inbound_message` (`conversation_service.py:91-175`) |
| Outgoing messages | IMPLEMENTED | A `ConversationMessage` is created only after `SENT`, by reconstruction |
| Read receipts (customer read our message) | IMPLEMENTED | Status pipeline, monotonic rank |
| Read receipts sent **to** the customer (mark inbound as read at Meta) | **NOT IMPLEMENTED** | No `POST /messages {status:"read"}` call; the customer never sees blue ticks |
| Mark read (agent side) | IMPLEMENTED | Monotonic `last_read_at` |
| Conversation status (open/closed/archived) | NOT IMPLEMENTED | |
| Assignment | NOT IMPLEMENTED | No team or agent model |
| Search / filtering | NOT IMPLEMENTED | No query parameters other than page |
| Contact identity | PARTIAL | `contact_wa_id` and `contact_name` sit on the conversation; no Contact entity (by design: ADR universal contact, `AGENTS.md` §7) |
| Phone number normalisation | NOT APPLICABLE / PARTIAL | `contact_wa_id` uses Meta's canonical `wa_id` verbatim. No E.164 normalisation exists because Sendlo never accepts a user-typed customer number (no outbound initiation). |
| Message synchronisation / backfill | NOT APPLICABLE | The Cloud API has no history-sync API; only webhooks |
| Inbound messages while disconnected | **LOST from inbox** | See §8.3 |

---

## 6. Outbound messaging audit

### 6.1 State machine (verified against the code) [F]

```
QUEUED --claim (atomic UPDATE ... WHERE status=QUEUED; attempt_count+1)--> SENDING
SENDING --mark_sent (wamid checkpoint)-------------------------------> SENT      (terminal; then reconstruct)
SENDING --mark_failed(NOT_SENT | REJECTED_RETRYABLE, next_retry_at)--> FAILED --requeue_failed--> QUEUED
SENDING --mark_failed(REJECTED_TERMINAL) or attempts exhausted--------> FAILED    (terminal)
SENDING --mark_unknown (5xx / read or write timeout / no wamid / other)-> UNKNOWN (terminal, never retried)
SENDING --recover_stale_sending (claimed_at older than 900 s)---------> UNKNOWN
```

Every transition is one `UPDATE … WHERE id=:id AND status=:expected` (`whatsapp_outbound_send_repository.py:410-670`), so concurrent claimers cannot both win.

| Status | Actual behaviour |
|---|---|
| `QUEUED` | Created by `queue_outbound_send` and committed before the `201` (`conversation_service.py:441-448`). Users whose account deletion is open are skipped by `list_queued` (`repository.py:296-327`). If restriction state is unknown, nothing is sent that pass (`worker.py:903-916`). |
| `SENDING` | Claim commits in its own transaction **before** the Meta call. No database transaction is held across the HTTP call (`worker.py:356-361, 651-754`). |
| `SENT` | Set only when the 2xx body contains `messages[0].id` (`worker.py:343-353`). The `ConversationMessage` and realtime `message.created` are reconstructed by a fast path plus a sweep of `SENT` rows lacking `conversation_message_id`. |
| `FAILED` | Retryable categories: `NOT_SENT` (ConnectTimeout, PoolTimeout, or send target unresolved before any Meta call) and `CONFIRMED_REJECTED_RETRYABLE` (HTTP 429). Backoff 60 s, then 120 s; up to 3 attempts. Terminal: 401/403 and other 4xx. |
| `UNKNOWN` | 5xx, `ReadTimeout`/`WriteTimeout`, `ConnectError`, 2xx without a wamid, any unrecognised exception, or a stale claim. Terminal. Admins can only inspect it (no resolution endpoint). |

### 6.2 Idempotency [F]

- `UNIQUE(user_id, idempotency_key)` is the authority. The same key with the same conversation and text returns the existing row whatever its status. The same key with a different payload returns `409`. A losing concurrent insert is resolved through the SAVEPOINT plus `IntegrityError` (`conversation_service.py:416-439`).
- Meta itself has no idempotency key. The design compensates by never retrying anything ambiguous, which is correct.
- Abuse: keys are per user, so they cannot collide across users. A user can create unlimited sends with fresh keys, and **no rate limit or quota applies to this route** (see §10, S-6).

### 6.3 Race conditions, duplicates and loss

| # | Scenario | Result | Severity |
|---|---|---|---|
| O-1 | Two workers claim the same row | One wins (atomic UPDATE); tested in `test_whatsapp_outbound_send_races.py` | OK |
| O-2 | Worker crashes after the Meta call, before `mark_sent` | Row stays `SENDING`, then becomes `UNKNOWN` after 900 s. Meta did deliver it; the user sees "couldn't confirm". The wamid exists only in the `whatsapp_outbound_worker.sent` log line (`worker.py:743-746`). Later status webhooks for that wamid are parked in `whatsapp_unmatched_statuses` forever. | LOW (by design; no duplicate) |
| O-3 | `mark_sent` persistence exhausted after 3 database retries | Same as O-2 | LOW |
| O-4 | Meta returns 2xx with a non-JSON body | `response.json()` sits outside the `try` (`whatsapp_client.py:176`). The `JSONDecodeError` is caught only by `_safe_item`, so the row sits `SENDING` for 900 s and then becomes `UNKNOWN`. Correctly conservative, but slow. | LOW |
| O-5 | Account disconnected between queue and claim | `_load_send_target` returns `None`, which records `NOT_SENT` and retries up to 3 times (`worker.py:671-706`) | OK |
| O-6 | **Meta rate-limit errors returned as HTTP 400** | Retry is keyed only on HTTP **429** (`worker.py:191-195`). Meta's Cloud API reports throughput and pair-rate limits as error codes (for example 130429, 131056, 80007). If those arrive with HTTP 400, they are classed `CONFIRMED_REJECTED_TERMINAL` and never retried. No Meta error code is inspected anywhere. **Verify against live Meta responses.** | MEDIUM [U] |
| O-7 | `httpx.ConnectError` (refused, DNS) | Classed AMBIGUOUS, so `UNKNOWN`, although no bytes were sent. Conservative, but it produces avoidable `UNKNOWN`s during network blips. | LOW |
| O-8 | User taps "send again" after `UNKNOWN` | New key, new send, possible duplicate. Product-accepted per the docs. | INFO |
| O-9 | Head-of-line blocking | One process sends sequentially. With a 15 s httpx timeout, one batch of 50 can take up to about 12 minutes. `container_name` in compose prevents `--scale`. A second replica is safe (atomic claim) but must be added as another service. | MEDIUM (throughput) |
| O-10 | 24-hour window | Not checked locally. An out-of-window reply fails at Meta (131047) and becomes `FAILED` terminal. There is no template fallback. | P2 feature gap |
| O-11 | Send-state changes are not pushed | No realtime event for `FAILED`/`UNKNOWN`; clients must poll (`docs` ch12 confirms) | MEDIUM (UX / mobile battery) |

**Conclusion:** I found no duplicate-send path inside the system and no silent loss of an accepted send. The design favours `UNKNOWN` over duplicates, and its weak points are classification precision (O-6, O-7) and throughput (O-9).

---

## 7. Incoming webhook audit

### 7.1 Lifecycle, from Meta to the inbox [F]

1. Meta sends `POST /api/v1/webhook` to webhook-service. Nginx routes it, and Meta's dashboard is configured with one callback URL.
2. `verify_meta_signature` computes HMAC-SHA256 over the raw bytes with `META_APP_SECRET` and compares in constant time (`signature.py:17-27`). An invalid signature returns `403`.
3. `parse_whatsapp_message_events` and `parse_whatsapp_status_events` extract text only (`payload_parser.py`). Other types are stored with `message_text=None` and the raw item.
4. Each item is inserted into `webhook.events` with per-type unique indexes, which handles webhook retry deduplication. The Redis fingerprint is read-only before commit and written after `finalize()` commits (WA-1 C1 fix, `webhook_service.py` module docstring).
5. The outbox worker polls PENDING events and resolves `phone_number_id` through Redis `whatsapp_account:by_phone_number_id:*`. If the entry is missing or `connected=false`, it retries with backoff up to **8 attempts**, then marks the event `FAILED` (`outbox_worker.py:141-195`). On success it publishes `whatsapp_message.received` or `whatsapp_message.status_updated` (persistent, publisher-confirmed, not `mandatory`).
6. The `whatsapp-inbound-consumer` queue gets a Redis `event_processed:*` SETNX, then its handler runs.
7. `record_inbound_message` loads the account, runs `get_or_create` on the conversation (SAVEPOINT), and runs `create_if_not_duplicate` on the message. The `UNIQUE(wa_message_id)` constraint is the hard deduplication. It then commits.
8. After the commit, it publishes `message.created` and `conversation.unread_updated` over Redis pub/sub.
9. The client receives the event over the WebSocket and refetches over REST.

| Capability | Status |
|---|---|
| Verification handshake | IMPLEMENTED (`GET /webhook`). Token compared with `!=` (not constant-time); default `"change-me"`. |
| Signature validation | IMPLEMENTED, with a single app secret. **Default `""`** (`webhook-service/app/core/config.py:19`); no production guard. |
| Event parsing | Text messages and statuses only |
| Persistence | IMPLEMENTED |
| Webhook duplicate prevention | IMPLEMENTED (database unique constraint at both layers) |
| Message ordering | **Not guaranteed:** consumer prefetch is 10 with concurrent handlers. Display order comes from Meta's `timestamp` (second resolution), which is acceptable. `last_message_at` is monotonic. |
| Delivery / read / failed statuses | IMPLEMENTED with a monotonic rank, FAILED terminal, early statuses parked and reconciled |
| Media messages | **PARTIAL**: recorded with type and raw payload, no download or URL, `text_body=null` |
| Interactive or button replies | **PARTIAL**: recorded, with no text extracted (the `button.text` / `interactive.*.title` payloads are ignored) |
| Unsupported types | Stored, not crashed (tested) |
| Reactions, edits, deletes, `errors[]` on messages, `system`/`unsupported` | Stored as generic types; no semantics |
| Webhook retries from Meta | Handled by the unique constraints |
| Other webhook fields (`message_template_status_update`, `account_update`, `phone_number_quality_update`, `account_alerts`, …) | **NOT PARSED**; silently ignored (`field != "messages"`) |

### 7.2 Inbound findings

| # | Finding | Severity |
|---|---|---|
| I-1 | **No WABA webhook subscription.** Sendlo never calls `POST /{waba_id}/subscribed_apps`, and the connect flow never checks that inbound will arrive. Webhooks are signed with the secret of the Meta app the WABA is subscribed to, and webhook-service accepts only Sendlo's. A manually connected customer using their own Meta app's System User token gets **no inbound at all** (and so cannot reply either). Connecting "succeeds" regardless. | **CRITICAL (functional)** [F code; I Meta behaviour, consistent with Meta's documented model] |
| I-2 | **Inbound consumer has no retry before DLQ.** `message.process()` nacks without requeue on any exception (`shared-lib/sendlo_shared/rabbitmq/client.py:115-137`), so one transient database error dead-letters the event. **No DLQ replay tool exists repo-wide.** A DLQ depth is only logged (`whatsapp_inbound_consumer.py:79-85`). | **HIGH (message loss from inbox)** |
| I-3 | **Routing-cache dependency.** The Redis cache entry is the only routing source; there is no TTL and **no rebuild tool** for WhatsApp (Instagram has `rebuild_instagram_account_cache`). Redis data loss halts all WhatsApp inbound; after 8 attempts the events are `FAILED` permanently. Production has AOF and `noeviction`, which mitigates this. | **HIGH** |
| I-4 | Inbound messages that arrive while an account is disconnected end `FAILED` in `webhook.events` and never reach the inbox, even after reconnect. This is an undocumented product behaviour. | MEDIUM |
| I-5 | `apply_status_update` reads the row without `FOR UPDATE` (`conversation_message_repository.py:124-153`). Two status events for one message (DELIVERED and READ) processed concurrently can lose an update: final `status=DELIVERED` with `read_at` set, or the reverse. Prefetch 10 makes this reachable. | MEDIUM |
| I-6 | Park-versus-reconcile race: a status parked in transaction A while transaction B creates the message and reconciles (without seeing A's uncommitted row) stays parked forever. The window is narrow. | LOW |
| I-7 | Events are published without `mandatory`. If the inbound queue was never declared (consumer never started, as in production), RabbitMQ silently drops the events and the outbox marks them `PUBLISHED`. | MEDIUM (deployment ordering) |
| I-8 | `WhatsAppMessageStatusEvent` docstring says an unknown-message status is "logged and dropped"; since WA-1 H4 it is parked (`shared-lib/.../events.py:203-206`). | LOW (doc drift) |
| I-9 | The inbound consumer does not check `account.connected`; it relies on webhook-service's cache filter. Consistent today, fragile if a second producer appears. | INFO |

---

## 8. Realtime audit

| Item | Status | Evidence |
|---|---|---|
| Ticket creation | IMPLEMENTED | `secrets.token_urlsafe(32)` with a 30 s TTL in Redis (`realtime.py:52-65`) |
| Expiry | IMPLEMENTED | Redis TTL |
| Single use | **PARTIAL**: `get_json` then `delete` (`realtime.py:132-138`) is not atomic, so two simultaneous connections could both redeem one ticket. Same user, so the impact is low. `GETDEL` fixes it. | LOW |
| WebSocket auth | IMPLEMENTED | Close 4401 before `accept()` |
| Session revalidation | **NOT IMPLEMENTED**: after accept, a socket lives indefinitely. Logout, password change, account restriction or deletion do not close it, and events keep flowing until disconnect. | MEDIUM |
| Heartbeat | IMPLEMENTED | `{"event":"heartbeat"}` after 15 s idle |
| Reconnection | Client-driven; no replay or `last_event_id` (documented) | |
| Event publishing | Redis pub/sub, best-effort, after commit (`conversation_service.py:70-89`) | |
| Multi-device | IMPLEMENTED | Every socket subscribes to the per-user channel |
| Multi-replica | IMPLEMENTED | Redis pub/sub spans API replicas |
| Unread sync | IMPLEMENTED | Realtime and REST |

Event names and payloads, verified in code:

| Event | Payload | Emitted at |
|---|---|---|
| `message.created` | `conversation_id, message_id, direction, wa_message_id, message_type, text_body, occurred_at` (plus `status` for outbound) | `conversation_service.py:156-168` (inbound), `:567-580` (reconstruction) |
| `message.status_updated` | `conversation_id, message_id, wa_message_id, status, sent_at, delivered_at, read_at, failed_reason` | `:218-231` |
| `conversation.unread_updated` | `conversation_id, unread_count` | `:170-174`, `:597-601` |
| `heartbeat` | none | `realtime.py:90` |

There are no events for outbound-send state (`QUEUED`/`SENDING`/`FAILED`/`UNKNOWN`), account connect or disconnect, or token failure.

Stale docstring: `realtime.py:11-14` says unread is not available over REST. It is, since WA-1 H8.

---

## 9. WhatsApp Cloud API feature matrix

Legend: **IMPL** implemented and working end to end in code; **PART** partially implemented; **NOT** not implemented; **N/A** not applicable; **UNV** unverified.

### Messaging
| Feature | Status | Note |
|---|---|---|
| Text, inbound | IMPL | |
| Text, outbound reply | IMPL | Only into an existing conversation, only within the 24 h window (not enforced locally) |
| Image / video / audio / document / sticker, inbound | PART | Type and raw payload stored; no media download, no storage, no API exposure |
| Same, outbound | NOT | |
| Location / contacts message | PART (inbound raw) / NOT (outbound) | |
| Interactive buttons / lists / reply buttons | PART (inbound raw, no text) / NOT (outbound) | |
| Template messages and variables | NOT | |
| Reactions | PART (inbound raw) / NOT (outbound) | |
| Reply-to (context) | NOT | `context.id` neither parsed nor sent |
| Message deletion | N/A | The Cloud API does not support a business deleting a delivered message |
| Status tracking (sent / delivered / read / failed) | IMPL | Lost-update race I-5 |
| Mark inbound as read at Meta | NOT | |
| Typing indicator | NOT | |

### Templates
| Feature | Status |
|---|---|
| List / create / sync / approval and rejection status / language / category / variable validation | NOT (all) |
| `message_template_status_update` webhook | NOT |

### Contacts
| Feature | Status | Note |
|---|---|---|
| Contact management / sync / search / details / blocking / tagging | NOT | Contact must go through the planned universal Contact Core (`docs/architecture/08-contact-architecture.md`, AGENTS.md §7), not a `WhatsAppContact` table |

### Business management
| Feature | Status | Note |
|---|---|---|
| Multiple WABAs / multiple numbers | IMPL (data) / PART | No WABA entity; `waba_id` unverified |
| Business profile (about, description, address, email, websites, vertical, photo) | NOT | |
| Display name | PART | `verified_name` read once at connect, never refreshed |
| Business hours | NOT | Not a Cloud API object; Sendlo-side automation concept |
| Webhook subscription | **NOT** | I-1 |
| Phone number registration / two-step PIN | NOT | Assumed to be done by the customer in Meta Business Manager |
| Quality rating / messaging limit tier | NOT | Fetched and discarded |

### Automation
| Feature | Status |
|---|---|
| Auto replies / keyword triggers / welcome / away / business-hours / workflows / delayed / scheduled / human handover | NOT (all). automation-service is Instagram-specific (`00-current-state.md:294`, no channel abstraction). |

### Analytics
| Feature | Status |
|---|---|
| Outbound / inbound counts, delivery / read / failure rates, template performance, conversation analytics | NOT. Raw data exists in tables; no endpoint, no `analytics-service` consumer. |
| Usage tracking / plan limits | NOT. No `usage-service` metering or entitlement check on WhatsApp sends. |
| Meta conversation-based pricing / billing analytics | NOT |

### Compliance
| Feature | Status | Note |
|---|---|---|
| 24 h customer-service window | NOT enforced; Meta enforces it (131047 becomes terminal `FAILED`) | |
| Template requirement outside the window | NOT (no templates) | |
| Opt-in records | NOT | |
| Opt-out (STOP) handling | NOT | |
| Messaging quality monitoring | NOT | |
| Rate limits (Meta throughput) | PART | 429 only; see O-6 |
| Account restrictions (Meta-side bans) | NOT | `account_update` webhook not parsed |
| Account restriction (Sendlo deletion lock) | IMPL | Connect, send and worker are gated |
| Webhook security | PART | HMAC correct; empty-secret default |

---

## 10. Security audit

No exploitation was attempted. Production was not accessed.

| ID | Severity | Finding | Evidence | Fix direction |
|---|---|---|---|---|
| S-1 | **HIGH** (conditional) [U prod] | `META_APP_SECRET` defaults to `""` with no production validator. An HMAC with an empty key is computable by anyone, which allows forged inbound messages into any inbox whose `phone_number_id` is known, and forged delivered/read/failed statuses. `META_VERIFY_TOKEN` defaults to `"change-me"`. | `webhook-service/app/core/config.py:18-19`; `signature.py:23` | Add a production `model_validator` like `whatsapp-service/app/core/config.py:111-139`; refuse to start on empty or placeholder values |
| S-2 | HIGH (repo-wide, pre-existing, known) | Real credentials are committed: `secrets/AuthKey_*.p8` and a Firebase admin JSON | `git ls-files secrets`; AGENTS.md §12 | Rotate, purge from history (separate approval) |
| S-3 | MEDIUM [I; verify uvicorn version] | IP rate limits use `request.client.host`. Uvicorn runs `--forwarded-allow-ips=*` behind Nginx `$proxy_add_x_forwarded_for`, which appends to a **client-supplied** `X-Forwarded-For`. With all hosts trusted, uvicorn takes the left-most (client-controlled) address, so the connect rate limit can likely be bypassed. | `shared-lib/sendlo_shared/redis/rate_limit.py:18-24`; `whatsapp-service/Dockerfile` CMD; `sendlo.conf:106` | Set `X-Forwarded-For $remote_addr` at the edge, or trust only the Nginx IP; add per-user limits |
| S-4 | MEDIUM | The WebSocket is never revalidated after accept (logout, restriction, deletion) | `realtime.py:113-152` | Periodic ticket/JWT or restriction recheck; close 4401 or 4403 |
| S-5 | MEDIUM | Stored tokens are never revalidated, and a revoked or expired token is not surfaced to the user. Disconnect does not destroy the token (it stays encrypted until purge). | `account_service.py:96-113` | Null the token on disconnect (additive behaviour), add a periodic health check, set an `auth_failed` state |
| S-6 | MEDIUM | No rate limit, quota or entitlement on `POST …/messages`. A compromised or abusive account can enqueue unlimited sends, risking the customer's WABA quality rating or a ban, and nothing is metered. | `conversations.py:94-128` | Per-user and per-number limits; usage-service metering |
| S-7 | LOW | Ticket redemption is not atomic | `realtime.py:132-138` | `GETDEL` |
| S-8 | LOW | Verify token compared with `!=` | `webhook_service.py:101` | `hmac.compare_digest` |
| S-9 | LOW | A single Fernet key with no rotation support (`EncryptedString`, no `MultiFernet`) | `shared-lib/sendlo_shared/security/encryption.py:32` | Key-ring support |
| S-10 | LOW | `access_token` has no max length or format check; `waba_id` is not validated against the number | `schemas/whatsapp_account.py:12-14` | Bound length; compare WABA via Graph |
| S-11 | INFO / OK | IDOR: every user route derives `user_id` from the JWT and checks ownership. Missing and not-owned both return `404`. The outbound status lookup puts both predicates in the SQL `WHERE` (`repository.py:265-294`). Tested (`test_conversations_api.py`, cross-user cases). | | |
| S-12 | INFO / OK | Tokens never appear in responses or logs. `_log_error` excludes headers; exception messages are sanitised (`whatsapp_client.py:37-57`); worker logs exclude `text_body`. `contact_wa_id` and message text are excluded from outbox logs. | | |
| S-13 | INFO / OK | `/internal/*` is not routed by Nginx and uses the `ADMIN_SERVICE_CREDENTIAL` guard, with a production placeholder rejection. Note: per memory, the production host loads the dev override (ports bound to `0.0.0.0`, firewalled). | `router.py:32-48`; `config.py:134-138` | Use the prod overlay (`docker-compose.prod.yml`) |
| S-14 | INFO | Message bodies are stored in plaintext (`text_body`, JSONB `payload`), with no retention policy. `whatsapp_unmatched_statuses` is never cleaned. | | Retention design |
| S-15 | INFO | No internal service-to-service authentication on RabbitMQ events. Trust relies on broker credentials (production uses committed defaults per memory; the prod overlay fixes this). | | |

**Not found:** SQL injection (ORM throughout), credential exposure in API responses, cross-user WebSocket leakage (the channel is derived from the ticket only), or idempotency-key collision across users.

---

## 11. Database and distributed-systems audit

### 11.1 Schema [F]
- `alembic upgrade head` on a fresh database works only after `infra/postgres/init-schemas.sql` has created the `whatsapp` schema. Alembic creates `whatsapp.alembic_version` before the first migration's `CREATE SCHEMA` runs. On a volume created before that init line existed (**the production volume, where the schema is absent**), `alembic upgrade head` fails with `schema "whatsapp" does not exist` unless the schema is created by hand first. Reproduced locally. **Deployment blocker.**
- The migration chain is linear: `c4a1f9d2e6b8 → d8b2e4f7a1c6 → e6c3a9f1b7d4 → f1a4d7c2b9e3 → a2f8c1e6b9d4 → b7c4a1e8f2d9 → e5e2c7d4b6a9` (head). `alembic check` reports **"No new upgrade operations detected"**.
- Foreign keys: `conversations → whatsapp_accounts`, `conversation_messages → conversations`, `outbound_sends → conversations, conversation_messages`. None cascade; purge order is explicit (`admin_purge_service.py:80-85`). Correct.
- Unique constraints: `whatsapp_accounts.phone_number_id`, `(whatsapp_account_id, contact_wa_id)`, `conversation_messages.wa_message_id`, `(user_id, idempotency_key)`, partial unique `outbound_sends.wa_message_id`, and `(wa_message_id, status)` on unmatched statuses. Appropriate.
- Index gaps: `list_queued` orders by `created_at` with a `status` filter, but the index is `(status, next_retry_at)`. `list_sent_pending_reconstruction` scans `status=SENT AND conversation_message_id IS NULL`, so the `SENT` set grows unboundedly. Recommend partial indexes (`WHERE status='QUEUED'`, `WHERE status='SENT' AND conversation_message_id IS NULL`). Messages need `(conversation_id, occurred_at, id)` for history paging and unread counts.

### 11.2 Transactions and consistency
- The outbound side is a correct outbox: the intent is committed before the `201`; the claim is committed before Meta; the outcome is a separate transaction; no transaction spans the HTTP call.
- Inbound commits and then publishes realtime (`_commit_before_publish`). Correct ordering; best-effort notification.
- Webhook-to-bus uses the outbox pattern (`webhook.events`) with publisher confirms. Duplicate publishes are possible (publish succeeds, then `mark_published` fails) and are absorbed by the consumer's `wa_message_id` uniqueness.
- The consumer-side Redis `event_processed` lock is released on failure, but **the message is dead-lettered anyway**, so the lock release does not enable a retry. Only a manual DLQ replay, which does not exist, could use it.

### 11.3 Workers and recovery
| Aspect | Inbound consumer | Outbound worker |
|---|---|---|
| Concurrency | prefetch 10, concurrent callbacks | One process, sequential |
| Retry | **None** (straight to DLQ) | Bounded (3), retryable categories only |
| Dead-letter | `whatsapp_inbound_events.dlq`, depth logged | Terminal `FAILED`/`UNKNOWN` rows |
| Stuck jobs | n/a | Stale `SENDING` becomes `UNKNOWN` after 900 s |
| Restart recovery | Unacked messages are redelivered | Claim, stale-recovery and reconstruction sweeps |
| Liveness | Heartbeat file, RabbitMQ check | Heartbeat file, database check. Runs as an independent task, so a hung `run_once` still looks healthy. |

Can it handle concurrent incoming and outgoing traffic safely? **Yes for correctness** (unique constraints and atomic claims), with two exceptions: the status lost-update race (I-5) and inbound loss on transient errors (I-2). **Throughput is limited** by the sequential outbound worker (O-9).

### 11.4 Observability
| Item | Status |
|---|---|
| Structured JSON logs | Yes (`sendlo_shared.logging`), with stable event names |
| Request ID | Yes on the API (`X-Request-ID` middleware); the consumer uses `correlation_id` (the webhook event id) |
| End-to-end trace (webhook event to message to realtime) | Partial: `correlation_id` links outbox to consumer; outbound uses `outbound_send_id` but has no request-ID link from the `POST` |
| Worker metrics / queue metrics | **None.** `sendlo_shared.metrics` exists but whatsapp-service doesn't use it; only a DLQ-depth log line and `run_once_summary` |
| Error tracking (Sentry or similar) | None found |
| Alerting on `UNKNOWN` / `FAILED` / DLQ / outbox `FAILED` | None |

---

## 12. Test coverage report

**Executed:** 389 of 389 whatsapp-service tests passed in about 63 s, and 98 of 98 webhook-service tests passed in about 8 s. Both ran against isolated Postgres, Redis and RabbitMQ, migrated from scratch.

| Category | Files | Coverage |
|---|---|---|
| Unit (client, config, model, encryption) | `test_whatsapp_client.py`, `test_config.py`, `test_whatsapp_outbound_send_model.py`, `test_encryption_at_rest.py` | Good. The client is mocked with respx; the 131047 shape is covered. |
| Repository / database | `test_conversation_repository.py`, `test_conversation_message_repository.py`, `test_whatsapp_outbound_send_repository.py` | Strong (real Postgres, rolled-back transactions) |
| Service | `test_conversation_service*.py`, `test_account_service.py`, `test_admin_purge_service.py` | Strong |
| API integration | `test_conversations_api.py`, `test_internal_whatsapp_outbound_send_api.py`, `test_realtime_api.py`, `test_whatsapp_connect_deletion_restriction.py` | Good; every public endpoint is covered, including cross-user `404`s |
| Worker | `test_whatsapp_outbound_worker.py` (1411 lines) | Strong: taxonomy, retry, stale, persistence retry, isolation |
| Concurrency | `test_whatsapp_outbound_send_races.py` and `gather`-based tests | Good for outbound and conversation creation |
| Consumer / RabbitMQ | `test_whatsapp_inbound_consumer.py` (7) | Real broker. These tests **error** without RabbitMQ, which is an external-service dependency. |
| Webhook | webhook-service `test_payload_parser.py`, `test_signature.py`, `test_webhook_service.py`, `test_outbox_worker*.py` | Good |
| Security | Ownership, ticket single use, cross-user stream isolation | Partial |

**Missing tests:**
- concurrent status updates on one message (I-5);
- park-versus-reconcile race (I-6);
- consumer behaviour on a transient database error (it would document the DLQ-without-retry behaviour of I-2);
- Redis routing-cache miss followed by reconnect;
- a Meta 400 response with a rate-limit error code;
- a 2xx response with a non-JSON body;
- `httpx.ConnectError` classification;
- concurrent ticket redemption;
- the WebSocket staying open after restriction;
- production-config validation for webhook-service;
- a migration from an empty database without the init script;
- a load or throughput test;
- an end-to-end test that runs webhook, then outbox, then consumer, then the API (each hop is tested only in isolation).

**Not validating production behaviour:**
- Every Meta interaction is mocked. `whatsapp_client.py:15-20` states that nothing has ever been verified against real Meta servers.
- No test proves that webhooks for a manually connected number reach Sendlo (I-1).

---

## 13. Production readiness assessment

| Item | Repository | Production (last known 2026-11-07) | Status |
|---|---|---|---|
| Deployed revision | `219d105` | `219bdf8` (pre-H1, pre-V1.1 restriction) | **Behind** [U today] |
| `whatsapp` schema | Head `e5e2c7d4b6a9` | **Does not exist** | **Blocker**; needs a manual `CREATE SCHEMA` (§11.1) |
| `webhook` schema | Head `b7f2a5c8e913` | Was 2 behind; recovered to `b7f2a5c8e913` on 2026-11-07 | OK [U] |
| Webhook outbox worker | | Was crash-looping (33,555 restarts); fixed 2026-11-07 | [U] |
| Meta webhooks arriving | | **None since 2026-08-31** (0 Nginx requests since at least 2026-10-31) | **Blocker**: Meta subscription or callback |
| `whatsapp-inbound-consumer` / `whatsapp-outbound-worker` | Defined in compose | Not verified running; meaningless without a schema | [U] |
| Health endpoint | Database and Redis only | Reported "healthy" with no schema; reported `"environment":"development"` (2026-10-03) | Health must check the schema revision |
| Compose overlay | `docker-compose.prod.yml` (Redis auth, `noeviction`, no published ports) | Host started with `docker-compose.override.yml` (ports `0.0.0.0`, firewalled); Redis without auth | **Gap** [U] |
| `TOKEN_ENCRYPTION_KEY`, JWT, admin credential | Production guard rejects placeholders | Guard only active if `ENVIRONMENT=production`, and production reported `development` | **Risk**: the guard may be bypassed [U] |
| `META_APP_SECRET` | No guard | Unknown | [U], see S-1 |
| Graph API version | `v21.0` default (`config.py:47-49`) | | v21.0 dates from October 2024. Meta supports each version for about 2 years, so it is at or near end of life. Verify and plan a bump. [U] |
| Restart policy | `unless-stopped` | | OK |
| Worker scaling | `container_name` set, so no `--scale` | | Limitation |
| Logging | JSON to stdout | `docker logs` | OK |

**Production readiness: NOT READY.** Nothing WhatsApp-related is functional in production today, as far as last-known facts show.

---

## 14. Documentation consistency report

| Document | Finding |
|---|---|
| `docs/frontend-integration/12-whatsapp-service.md` (updated `6d68ca3`, 2026-11-25) | **Accurate** against the code for every public route, field, status code (`502`/`409`/`403`/`503`/`422`/`429`), retry policy, `UNKNOWN` handling, realtime event names and payloads, and pagination order. Verified line by line. Gaps: (a) it doesn't say that inbound only works if the WABA's webhooks are delivered to Sendlo's Meta app (I-1); (b) it doesn't say that inbound messages are lost while an account is disconnected (I-4); (c) the "Deployment status" section is dated 2026-10-03, and production is now known to lack the schema entirely. |
| `docs/frontend-handbook/23-endpoint-index.md` (`33b5e15`, 2026-10-12) | Lists 10 public routes and 2 internal routes correctly. **Missing:** `GET /api/v1/internal/users/{user_id}/phone-number-ids` (V1.1.3) and `GET /api/v1/internal/account-restrictions/status` (H1). Both are internal-only, so there's no client impact. |
| `docs/SENDLO_MOBILE_DOCUMENTATION_REMEDIATION_REPORT.md` (`780b575`) | Still valid. Its open items (deployment of `590a39a`, `environment=development`, the manual-token user experience) all remain open. |
| `docs/architecture/00-current-state.md` | WhatsApp rows are accurate. Line 294 ("WhatsApp cannot be added without a channel abstraction") is outdated framing: WhatsApp exists, but outside automation. |
| `docs/architecture/06-channel-architecture.md` | Shows Embedded Signup as future; does not cover webhook subscription or the app-secret model. |
| Code docstrings (drift) | `realtime.py:11-14` (unread not in REST: wrong); `models/whatsapp_outbound_send.py:6-9` ("no repository, no worker": wrong); `whatsapp_outbound_worker.py:80-82` and `docker-compose.yml:438-443` ("nothing creates rows except tests": wrong since H3-5-B); `shared-lib/.../events.py:203-206` ("logged and dropped": now parked); `rabbitmq.py` "no event_publisher yet" (still true). |
| Features documented but not implemented | None found. The docs are conservative. |
| Implemented but undocumented | The two internal routes above; `quality_rating` fetch (discarded); legacy `send_reply` (documented as unreachable) |
| Mobile limitations to document | Oldest-first paging (documented); no push for send-state changes (documented, so polling is needed); no background delivery (FCM/APNs integration for WhatsApp is absent); WebSocket closed in the background (documented) |

---

## 15. Complete development backlog

Complexity: S is 1–2 days, M is 3–5 days, L is 1–2 weeks, XL is more than 2 weeks (backend only, including tests).

### P0: Critical (security, message loss, fundamental reliability)

| Feature | Current status | Missing components | Dependencies | Priority | Complexity |
|---|---|---|---|---|---|
| Webhook secret hardening (S-1, S-8) | Empty default, no guard | Production validator in webhook-service config; constant-time verify-token compare | webhook-service (shared; coordinate) | P0 | S |
| Inbound consumer retry before DLQ (I-2) | Straight to DLQ | Bounded retry (delayed requeue or retry queue with TTL) in the shared `RabbitMQClient.consume` or consumer-local; tests for transient database errors | shared-lib (affects all consumers; opt-in flag) | P0 | M |
| DLQ inspection and replay tool (I-2) | None | Admin-only CLI or `/internal` route to list and replay `whatsapp_inbound_events.dlq` | Retry above | P0 | M |
| WhatsApp routing-cache rebuild and outbox replay (I-3, I-4) | None | `python -m app.workers.rebuild_whatsapp_account_cache` (mirror Instagram); webhook-service admin requeue of `FAILED` whatsapp events by phone number / time window | webhook-service | P0 | M |
| Status update row lock (I-5, I-6) | Lost-update race | `SELECT … FOR UPDATE` in `apply_status_update`; advisory lock or retry-on-commit for the park race | none | P0 | S |
| Production schema bootstrap and health (§11.1, §13) | Schema missing; health lies | Idempotent `CREATE SCHEMA IF NOT EXISTS` before Alembic (env.py, additive) **or** a documented runbook step; health includes `alembic_version` match | Production deploy approval | P0 | S |
| Meta error-code classification (O-6, O-7) | HTTP-status only | Parse `error.code`; map throughput codes to retryable, 131047 to `WINDOW_CLOSED` terminal, 190 to an auth failure that flags the account; treat `ConnectError` as `NOT_SENT` | Live Meta error samples | P0 | S–M |
| Send rate limits / quotas (S-6, S-3) | None / spoofable | Per-user and per-number limits on the send route; fix forwarded-IP trust | Nginx (shared) | P0 | S |

### P1: Core WhatsApp functionality

| Feature | Current status | Missing components | Dependencies | Priority | Complexity |
|---|---|---|---|---|---|
| WABA webhook subscription and inbound verification (I-1) | Not built | On connect: `POST /{waba_id}/subscribed_apps` (with the stored token, Sendlo app); store `webhook_subscribed_at`; `GET` subscription status endpoint; documented requirement that the token belongs to Sendlo's Meta app | **Decision: which Meta app owns customer tokens**; Meta app config | P1 | M |
| Embedded Signup (Tech Provider) | Not built | Facebook Login for Business plus Embedded Signup flow; code-to-token exchange; WABA/phone discovery; auto-subscribe; register number (PIN) | Meta Business Verification, Tech Provider or App Review (external, weeks) | P1 | XL |
| Production deployment of WhatsApp | Not deployed | Schema, migrations, both workers, prod overlay, env audit, smoke test | P0 items; owner approval | P1 | M |
| Outbound send-state realtime event | Poll only | `outbound_send.updated` event (additive) on every transition | none | P1 | S |
| Account health and token failure surfacing (S-5) | None | `auth_status` column; mark on 190/401; periodic revalidation worker; realtime and notification event; null token on disconnect | notification-service | P1 | M |
| Conversation-list performance | N+1 | Single grouped unread query; indexes from §11.1 | none | P1 | S |
| Message history cursor paging (newest-first) | Offset, oldest-first | Additive `before`/`after` cursor params `(occurred_at, id)`; keep the existing contract | Mobile docs | P1 | S |
| Mark-read at Meta (blue ticks) | None | Optional: on `POST …/read`, call `messages {status:"read"}` for the latest inbound wamid, through the outbound worker (new send kind) | Outbound worker generalisation | P1 | S–M |
| WebSocket revalidation (S-4) and atomic ticket (S-7) | Partial | Periodic restriction check; `GETDEL` | none | P1 | S |
| Graph API version upgrade | v21.0 | Bump and regression-test response shapes | Meta changelog | P1 | S |
| Outbound throughput | Sequential | Bounded concurrency inside the worker (`asyncio.Semaphore`), or a second service entry; per-number pacing | O-6 rate-limit handling | P1 | M |
| Observability | Logs only | Metrics (queue depth, sends by status, DLQ, outbox FAILED), alerts on `UNKNOWN`/DLQ | `sendlo_shared.metrics` | P1 | M |

### P2: Advanced WhatsApp functionality

| Feature | Current status | Missing components | Dependencies | Priority | Complexity |
|---|---|---|---|---|---|
| Templates: sync, list, status | Not built | `whatsapp_templates` table; sync worker (`GET /{waba_id}/message_templates`); `message_template_status_update` webhook parsing; list API | P1 subscription | P2 | L |
| Template send / start new conversation | Not built | Outbound send generalised to a `message_kind` (text/template/media/interactive) plus a payload JSONB; variable validation; "new conversation by phone number" with E.164 normalisation; 24 h window computation (last inbound `occurred_at`) | Templates; opt-in | P2 | L |
| 24 h window enforcement and UI hint | Not built | `service_window_expires_at` on the conversation, exposed in REST; reject free-form outside the window with a clear code | none | P2 | S |
| Inbound media | Raw only | Parse media ids; downloader worker (`GET /{media_id}` then the URL with the token) into MinIO (existing `sendlo_shared.storage`); `media` fields in the message response; signed URLs | MinIO; retention policy | P2 | L |
| Outbound media | Not built | Upload endpoint, then MinIO, then Meta `/media` upload or link; size and type validation | Media storage | P2 | L |
| Interactive (buttons / lists), reply buttons, reactions, reply-to context | Raw only | Parse `interactive`/`button`/`reaction`/`context`; outbound kinds | Generalised outbound | P2 | M |
| Contacts (identity, tags, block) | Not built | Through Contact Core per ADR; WhatsApp identity as a channel identity row | Contact Core (not built) | P2 | XL |
| Opt-in / opt-out records | Not built | Consent table keyed by contact and channel; STOP keyword handling; send-time check | Contacts | P2 | M |
| Business profile | Not built | `GET/POST /{phone_number_id}/whatsapp_business_profile`, profile photo upload | Media upload | P2 | M |
| Number quality and limits | Discarded | Store `quality_rating`, `messaging_limit_tier`; parse `phone_number_quality_update` and `account_update` webhooks | P1 subscription | P2 | S–M |

### P3: Automation and intelligence

| Feature | Current status | Missing components | Dependencies | Priority | Complexity |
|---|---|---|---|---|---|
| Channel abstraction for automation | Instagram-only engine | Generic inbound-message event; WhatsApp node types (send text / template) | `05-automation-architecture.md` | P3 | XL |
| Auto-reply, keyword, welcome, away, business hours | Not built | Built on the automation engine, not inside whatsapp-service | Channel abstraction; templates (outside the window) | P3 | L |
| Scheduled / delayed messages | Not built | `scheduled_at` on the outbound send (`list_queued` filter); cancel API | Generalised outbound | P3 | M |
| Human handover, assignment, conversation status | Not built | Workspace and team model | Tenancy (not built) | P3 | L |
| AI replies | Not built | Suggest-only through `ai-lib`; never auto-send without an approval policy | Automation; content policy | P3 | L |
| Analytics | Not built | Event emission (`whatsapp_message.sent/delivered/read/failed`) to analytics-service; dashboard endpoints | Observability events | P3 | M |
| Usage metering and plan limits | Not built | usage-service events; entitlement gate on send | payment/usage | P3 | M |
| Data retention | None | Retention for messages, `unmatched_statuses` and raw events | Policy decision | P3 | S |

---

## 16. Recommended architecture

Principles: stay inside `whatsapp-service` (channel adapter) and `webhook-service` (ingestion), with no new microservice. Reuse the outbox and worker patterns already proven by H3. Make every change additive (AGENTS.md §3–4).

| Capability | Reuse | New models / migrations | New endpoints | Workers | Meta APIs | Mobile changes | Security | Tests |
|---|---|---|---|---|---|---|---|---|
| Consumer retry and DLQ replay | `RabbitMQClient`, `dead_letter.py` | none | `/internal` replay (admin) or CLI | consumer change | none | none | Admin credential | Transient-error, poison-message, replay idempotency (by `wa_message_id`) |
| Cache rebuild / event replay | `account_cache.cache_account_mapping`, webhook `EventRepository` | none | `/internal` requeue in webhook-service | One-shot CLI | none | none | Admin only | Cache-loss recovery end to end |
| Webhook subscription | `WhatsAppClient` | `whatsapp_accounts.webhook_subscribed_at` (nullable, additive) | `GET /whatsapp/accounts/{id}/health` | none | `POST/GET /{waba_id}/subscribed_apps` | Show a "receiving messages" state | Token stays server-side | respx; connect-flow failure modes |
| Generalised outbound (template / media / interactive / read receipts / scheduled) | `whatsapp_outbound_sends` state machine, worker, taxonomy | Add `message_kind` (default `text`), `payload JSONB` (nullable), `scheduled_at` (nullable); keep `text_body` for compatibility | Additive `POST …/messages` body variants or a new `POST /whatsapp/messages` (new conversation) | Same worker, new branch per kind | `/{phone_number_id}/messages` variants | New request shapes; existing text contract unchanged | Payload validation, size caps, per-user limits | Per-kind classification, idempotency per kind |
| Templates | Worker poll pattern | `whatsapp_templates` (waba_id, name, language, category, status, components JSONB, rejected_reason, synced_at) | `GET /whatsapp/templates`, `POST /whatsapp/templates/sync`, later create | `whatsapp-template-sync` (or a sweep inside the existing worker) | `/{waba_id}/message_templates`; status webhook | Template picker | Ownership via the WABA's account | Sync, status webhook, variable validation |
| Media | `sendlo_shared.storage` (MinIO), worker pattern | `whatsapp_media` (message_id, meta_media_id, mime, size, sha256, object_key, status) | `GET /whatsapp/media/{id}` (signed URL), upload endpoint | `whatsapp-media-worker` (download / upload) | `/{media_id}`, `/{phone_number_id}/media` | Render media; upload | MIME allowlist, size limits, malware scanning decision, signed URLs | Download retry, expired URL |
| Account health | Outbound taxonomy | `auth_status`, `last_auth_check_at`, `quality_rating`, `messaging_limit_tier` | Extend the account response (additive fields) | Periodic check sweep | `GET /{phone_number_id}` | Banner on failure | Never expose the token | 190/401 mapping |
| Send-state realtime | `realtime_publisher` | none | none | Publish on transition | none | Handle `outbound_send.updated` | Per-user channel | Event per transition |
| Embedded Signup | auth-service patterns for OAuth state | `whatsapp_signup_sessions` (state, nonce, expiry) | `POST /whatsapp/signup/session`, `POST /whatsapp/signup/complete` | none | FB Login for Business, `debug_token`, `/{waba_id}/phone_numbers`, `/{phone_number_id}/register` | New flow, replacing token paste | CSRF state, short-lived codes, token exchange server-side | Mocked OAuth flow |
| Contacts / consent | Contact Core (to be built per ADR) | Not in whatsapp-service | Contact Core API | — | — | — | Personal data | — |

Do **not**:
- create `WhatsAppContact`;
- put automation logic in whatsapp-service;
- add a second idempotency mechanism (reuse the `UNIQUE(user_id, idempotency_key)` table);
- reuse the Instagram OAuth grant for WhatsApp.

---

## 17. Dependency map

```mermaid
flowchart TD
  D0[Decision: Meta app ownership of customer tokens / Tech Provider status] --> P1a[WABA webhook subscription]
  P0a[Webhook secret guard] --> DEP[Production deployment]
  P0b[Consumer retry + DLQ replay] --> DEP
  P0c[Cache rebuild + outbox replay] --> DEP
  P0d[Status row lock] --> DEP
  P0e[Schema bootstrap + health] --> DEP
  P0f[Meta error-code taxonomy] --> THR[Outbound concurrency]
  P0g[Send rate limits] --> DEP
  P1a --> DEP
  DEP --> ES[Embedded Signup]
  D0 --> ES
  GEN[Generalised outbound send kinds] --> TPL[Template send / new conversation]
  TS[Template sync + status webhook] --> TPL
  P1a --> TS
  WIN[24h window tracking] --> TPL
  CC[Contact Core - not built] --> CONS[Opt-in / opt-out]
  CONS --> TPL
  GEN --> MED[Outbound media]
  STOR[MinIO media pipeline] --> MED
  STOR --> IMED[Inbound media]
  GEN --> SCHED[Scheduled messages]
  CH[Automation channel abstraction] --> AUTO[Auto-replies / workflows / AI]
  TPL --> AUTO
  OBS[Metrics + events] --> ANA[Analytics / usage metering]
```

---

## 18. Prioritised implementation roadmap (proposed; each phase needs its own approval)

| Phase | Scope | Exit criteria |
|---|---|---|
| **WA-2: Reliability and security hardening (P0)** | S-1/S-8 webhook config guard; I-2 consumer bounded retry plus DLQ replay; I-3/I-4 cache rebuild and FAILED-event requeue; I-5/I-6 status locking; O-6/O-7 Meta error-code classification; S-6/S-3 send limits and forwarded-IP fix; schema bootstrap and health revision check; docstring drift fixes | Every item has a regression test; integration tests for any new `/internal` endpoint; no contract change |
| **WA-3: Deployability and inbound enablement (P1)** | Owner decision D0; WABA `subscribed_apps` on connect plus account health endpoint; `outbound_send.updated` event; account auth-status surfacing; unread N+1 and indexes; cursor paging (additive); WebSocket revalidation and `GETDEL`; Graph API bump; worker concurrency; metrics and alerts | A real test WABA receives inbound and sends a reply end to end in staging |
| **WA-4: Production rollout** (operations, separate approval) | Prod overlay, schema, migrations, workers, env audit (`ENVIRONMENT=production`, secrets), Meta callback verification, smoke test | Production health checks the schema; a live inbound/outbound round trip |
| **WA-5: Templates and 24 h window (P2)** | Template sync, status webhook, generalised outbound kinds, template send, start conversation, window tracking | Out-of-window messaging works through templates |
| **WA-6: Media and interactive (P2)** | MinIO media pipeline (in and out), interactive, reactions, reply context, mark-read at Meta | All common message types render and send |
| **WA-7: Business profile and number quality (P2)** | Profile read/write, quality and limit tier, `account_update` handling | |
| **WA-8: Embedded Signup (P1, externally gated)** | After Meta Tech Provider approval | Self-serve onboarding without token paste |
| **WA-9: Contacts and consent (P2, platform-gated)** | After Contact Core exists | Opt-in/out enforced at send |
| **WA-10: Automation, analytics, AI (P3)** | After the channel abstraction | |

---

## 19. Risks and unresolved questions

**Coordination risks (parallel development)**
- The GMB session works **in this same worktree and branch** and committed `219d105` during the audit. Stage 2 must not switch this worktree's branch. Recommendation: create a separate `git worktree` on a new branch cut from `origin/main` (per the branching rule), for example `feature/whatsapp-wa2-hardening`.
- Shared files that WhatsApp work would touch, and which other sessions may also touch:
  - `shared-lib/sendlo_shared/rabbitmq/client.py` (all consumers);
  - `webhook-service/app/core/config.py`, `webhook_service.py`, `outbox_worker.py` (Instagram ingestion);
  - `infra/nginx/conf.d/sendlo.conf`;
  - `docker-compose*.yml`;
  - `docs/frontend-handbook/23-endpoint-index.md`;
  - `docs/architecture/00-current-state.md`.

  No current overlap was observed (the GMB changes are confined to `gmb-service/` and GMB docs).
- This report is an **uncommitted file in the shared worktree**. A broad `git add -A` by another session would sweep it into a GMB commit.

**Unresolved questions (owner decisions)**
1. **Which Meta app owns customer tokens?** Is Sendlo's Meta app added to customer businesses (partner or Tech Provider), or are customers expected to use their own apps? This decides whether manual connect can ever receive inbound messages (I-1).
2. Is Sendlo pursuing Meta Tech Provider status for Embedded Signup? Where are Business Verification and App Review?
3. Is `META_APP_SECRET` set in production today? Is production's `ENVIRONMENT` still `development` (which disables the secret guards)?
4. Should inbound messages received while an account is disconnected be kept and delivered on reconnect, or dropped (I-4)?
5. What is the `UNKNOWN` resolution policy: should an operator be able to mark a send `SENT` or `FAILED` after investigation?
6. Should a phone number be transferable between Sendlo users?
7. What retention period applies to message bodies and media?
8. Do WhatsApp sends count against plan limits, and at what unit (message, conversation, or Meta pricing category)?
9. What is the current production state since 2026-11-07? It needs an approved read-only check.

**Technical risks**
- Graph API v21.0 end of life [U].
- Meta error semantics are unverified against live traffic (O-6).
- Redis is a single point of failure for inbound routing (I-3).
- No end-to-end test crosses the service boundary.

---

## 20. Final readiness verdict

### **DEVELOPMENT IN PROGRESS**

The service isn't "NOT SAFE FOR PRODUCTION" in the sense of being dangerous. The implemented outbound path is careful and safe by design: no duplicate-send path, an atomic state machine, conservative `UNKNOWN` handling, and a correct outbox. Ownership checks, token encryption and log hygiene are sound. 487 tests pass, and the schema has no drift.

It is not "FUNCTIONALLY READY WITH GAPS" either, because the core loop cannot be shown to work for a real customer:

1. **Inbound depends on an unbuilt webhook-subscription step and an undecided Meta-app model (I-1).** Without inbound there are no conversations, and replies are only possible inside an existing conversation.
2. **Inbound messages can be lost from the inbox** on a single transient consumer error or a Redis routing-cache gap, with no replay tooling (I-2, I-3).
3. **The webhook signature secret may be empty** with nothing to stop it (S-1).
4. **Production has no `whatsapp` schema**, has received no Meta webhooks since 2026-08-31, and its health check hides this (§13).
5. **The feature set is text-only inside the 24-hour window.** It has no templates, media, contacts or compliance features (§9).

Completing WA-2 and WA-3 (§18) would move the verdict to **FUNCTIONALLY READY WITH GAPS**. The production rollout (WA-4) and templates (WA-5) are the minimum for a customer-facing launch.

---

*End of Stage 1. No development has been started. Awaiting explicit approval for Stage 2.*
