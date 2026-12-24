# Push registration session check and session binding (M-A Phases 1 and 2)

> Added 2026-12-24. Verified against `auth-service/app/api/v1/internal_sessions.py`,
> `auth-service/app/repositories/session_repository.py`, `notification-service/app/services/session_validation.py`,
> `notification-service/app/api/deps.py`, `notification-service/app/api/v1/notifications.py`,
> `notification-service/app/repositories/device_token_repository.py` and `notification-service/app/core/config.py`.
> Phase 2 (session binding, `auth.session_revoked`) added 2026-12-24, verified against
> `shared-lib/sendlo_shared/event_bus/events.py`, `auth-service/app/services/session_revocation_events.py`,
> `auth-service/app/services/auth_service.py`, `auth-service/app/services/admin_user_service.py`,
> `auth-service/app/services/account_deletion_service.py`, `notification-service/app/workers/notification_event_consumer.py`
> and migration `notification-service/alembic/versions/e7b2c4d9a1f6_device_token_session_id.py`.
>
> This is implementation documentation. Nothing described here has been migrated, deployed or switched on in
> any environment; every step under "Turning it on" needs its own approval.

## What it does

Access tokens are stateless and last up to 15 minutes, so they keep verifying after their sign-in session ends
(logout, "sign out everywhere", a phone change on another device, phone recovery, refresh-token reuse; see
[handbook §15.10](../frontend-handbook/15-mobile-integration.md#1510-session-lifetime-and-what-logged-out-means-server-side)).
A device token must not be stored, or made valid again, for a session that has ended. With the check on:

1. `POST /api/v1/notifications/device-tokens` asks auth-service whether the access token's session (`sid`) is
   still active for the token's user, **before anything is written**.
2. The registration then takes the user's device-token lock, writes the row (upsert, ownership switch, device
   cap, all unchanged) and asks auth-service **again, after the write and before the commit**. A session ended
   between the two checks is refused and the whole write is rolled back, including any other account's row the
   registration would have switched off.
3. An ended session answers **401 `SESSION_INACTIVE`**. A token without `sid` gets the same answer (auth-service
   always issues `sid`). The client's refresh then fails for that session, so the app signs out.
4. If auth-service cannot answer (down, timeout after 3 s, non-200, malformed body) the registration answers
   **503 `TEMPORARILY_UNAVAILABLE`** and nothing is stored (fail closed). The app retries at its next launch or
   foreground.
5. `GET` and `DELETE /notifications/device-tokens` never call auth-service, so a signing-out device can always
   find and remove its own row, even while auth-service is down.

"Active" means: the session exists, belongs to that user, is not revoked, has not expired, and the account may
still sign in (active, not deleted, no deletion request). That is the same account test sign-in and refresh use.

## The security-event race

`auth.security_event` `SESSIONS_REVOKED` and `PHONE_CHANGED` make the event consumer switch off every device of
the user (`invalidate_all_for_user`; Phase 2 narrows this to the sessions that ended, below). A registration in flight at that moment used to be missed: under READ
COMMITTED the consumer's `UPDATE` saw the committed row (still invalid, or no row at all for a new device), and
the registration then committed a valid token. Both now take a per-user transaction advisory lock
(`DeviceTokenRepository.lock_user`) before they write, so one waits for the other:

- registration first: the consumer waits, then switches the committed row off;
- consumer first: the registration waits, then its second session check sees the ended session (auth-service
  revokes before it publishes) and nothing is stored.

The lock is always on. It does not depend on the switch below.

## Switches

| Variable | Default | Read by | Effect |
|---|---|---|---|
| `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED` | `false` | all four notification processes | On: the two checks above. Off: registration behaves as before and auth-service is never called. |
| `NOTIFICATIONS_PUSH_ENABLED` | `false` | all four notification processes | Requests push delivery. |

Push is delivered only when **both** are `true` (`Settings.push_delivery_enabled`). With
`NOTIFICATIONS_PUSH_ENABLED=true` and the session check off, push stays off exactly as if the push switch were
off (rows are recorded `SUPPRESSED` with the usual `PUSH_DISABLED_REASON`, admin retry of a failed push answers
409), and the API and dispatch worker log `push_switch_misconfigured` at error level when they start. Nothing
turns either switch on automatically.

## Internal endpoint

`POST /api/v1/internal/sessions/status` on auth-service, body `{"session_id": uuid, "user_id": uuid}` (other
fields → 422), peer-service credential (`ADMIN_SERVICE_CREDENTIAL` as a Bearer token, the same check as
`/internal/users/{id}/contact-info`). Answers `{"data": {"active": true|false}}` and nothing else. It only reads.
Nginx exposes no `/api/v1/internal/*` location.

notification-service calls it at `AUTH_SERVICE_URL` with its own `ADMIN_SERVICE_CREDENTIAL`; both are already
configured for the contact-info lookup.

## Turning it on

Each step needs its own approval; nothing here is done by a deploy.

1. Deploy auth-service with the endpoint. It is inert until called.
2. Deploy notification-service. With both switches off nothing changes except the per-user lock.
3. Set `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=true` in `notification-service/.env` and recreate all four
   notification processes (runbook §5.7). Turning it on before step 1 makes every registration answer 503.
4. Check that registrations still succeed: `session_validation.unavailable` and
   `auth_service_client.session_status_*` warnings mean auth-service could not answer;
   `session_validation.refused` is an ended session. Logs carry the stage and reason only, never ids or tokens.
5. Only then, and separately, `NOTIFICATIONS_PUSH_ENABLED=true` (runbook §5.7).

**Roll back:** set `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED=false` and recreate the four processes. Push then
stops as well, by design. The code needs no migration; the previous images can be redeployed as they are.

## Phase 2: registrations bound to sessions

### The binding

`notification.device_tokens.session_id` (nullable UUID, no foreign key: sessions live in auth-service's
schema) records the sign-in session that last registered the row. Every successful
`POST /notifications/device-tokens` writes the access token's `sid` there, whether the session check is on or
off; a device that signed in again moves to its new session. The value is never returned by the API. A token
without `sid` (none are issued) stores NULL.

### Events

auth-service says which sessions ended. Both shapes are off until `SESSION_REVOCATION_EVENTS_ENABLED=true` on
auth-service; while off it publishes exactly what it did before.

`auth.security_event` (`AuthSecurityEvent`) gains two optional fields. Consumers ignore fields they don't know
(pydantic's default), so consumers on an older shared-lib still accept these events.

| Field | Meaning |
|---|---|
| `kept_session_id` | The session that survived (a phone change keeps the session that made it). `null`: none was kept. |
| `sessions_revoked` | `true`: other sessions ended. `false`: none did (a first number added to an account that had none). `null`: not stated (an older publisher, or the switch off), read as `true`. |

| Action | Published by | `kept_session_id` | `sessions_revoked` |
|---|---|---|---|
| `PHONE_CHANGED` (number replaced) | `POST /auth/phone/change/verify` | the caller's session | `true` |
| `PHONE_CHANGED` (first number) | `POST /auth/phone/change/verify` | the caller's session | `false` |
| `PHONE_CHANGED` + `SESSIONS_REVOKED` | phone recovery | `null` (the new session is created afterwards) | `true` |
| `SESSIONS_REVOKED` | `POST /auth/sessions/revoke-all` | `null` (includes the caller) | `true` |

`auth.session_revoked` (`AuthSessionRevokedEvent`) is a separate event for revocations that send no security
notice. It is a new event name rather than a new `action`, because `action` is a fixed list and a consumer on
an older shared-lib would reject an unknown value and dead-letter the message.

| Field | Meaning |
|---|---|
| `user_id` | The account. |
| `session_id` | The one session that ended; `null` when `all_sessions` is `true`. |
| `all_sessions` | `true`: every session of the account ended. Exactly one of `session_id` / `all_sessions` is set. |
| `reason` | Free text, for logs: `LOGOUT`, `REFRESH_REUSE`, `SIGN_UP_RELEASED`, `ACCOUNT_SUSPENDED`, `ACCOUNT_DELETED`, `DELETION_REQUESTED`, `DELETION_LOCKED`, `HARD_DELETED`. Not an enum, so adding one never breaks a consumer. |

| Path | Scope |
|---|---|
| `POST /auth/logout` (only when it actually ended a session) | that session |
| Refresh-token reuse | that session |
| Admin suspension, admin delete, deletion lock, purge | every session |
| Account deletion request (in-app or public) | every session |
| An unfinished sign-up whose number is taken by an older account | every session of the unfinished account |

### Delivery: the session event outbox

While the switch is on, every event in the two tables above is written to `auth.session_event_outbox` **by the
revocation's own transaction** (`SessionRepository.revoke*(outbox_events=...)`): the session is revoked and its
event is stored together, or neither happens. The request does not talk to RabbitMQ for them at all, so a revocation
(logout, "sign out everywhere", a phone change, an admin action) succeeds with the broker down.

Because the revocation writes the outbox row itself, the table has to exist before the switch is on. With
`SESSION_REVOCATION_EVENTS_ENABLED=true`, auth-service checks at start-up, before it accepts any request, that
`auth.session_event_outbox` and every column it writes exist. If not (migration `b9e2d7c4a1f8` has not run) it
logs `auth.session_event_outbox_unavailable` at critical level and **refuses to start**, with an error that names
the migration and the two ways out (run `alembic upgrade head`, or turn the switch off). It never falls back to
publishing directly. Without this check every logout, refresh-token-reuse revocation, "sign out everywhere",
suspension and deletion would fail and roll back, leaving the session signed in. Every session revocation runs in
the auth-service API process, which is the one that runs this check. The check also needs the database at
start-up; with it unreachable, auth-service could not serve anyway, so it exits and Docker restarts it. With the
switch off nothing is checked.

The `auth-session-event-publisher` process (same image as auth-service,
`python -m app.workers.session_event_publisher`) publishes the stored events:

- oldest first, **one row per transaction**: a row is claimed with `FOR UPDATE SKIP LOCKED`, published, then
  deleted or rescheduled and committed before the next is claimed. Only the row being published is locked, so
  more than one publisher is safe and a second one carries on with the next rows while the first waits;
- a broker-level failure (timeout, lost or refused connection, a nack) ends the pass at once: while RabbitMQ is
  away a pass waits for at most one 10 s timeout, not one per row, and the next due row is tried on the next
  pass. "Unroutable" is an answer about one event from a working broker, so the pass goes on with the next row;
- with publisher confirms **and** `require_route`: the broker must accept the event and route it to at least one
  queue, within 10 s;
- on any failure (broker down, no queue bound yet, timeout) the event stays and is retried after 5, 10, 20, 40,
  then every 60 seconds, **for as long as it takes**. Publish errors never discard an event;
- once published, the row is deleted. A crash between the two publishes the same event again (same `event_id`);
  notification-service applies each `event_id` once (below);
- a row that can never be published (its payload no longer matches the event schema) is kept as `FAILED` and
  logged at error level for an operator, never deleted.

With the switch **off**, nothing is written to the outbox and `PHONE_CHANGED` / `SESSIONS_REVOKED` are published
by the request as before. That path is not durable: with the broker down, "sign out everywhere" and phone
recovery fail after the sessions are revoked, and the event is lost. This predates Phase 2; the switch is what
makes it durable.

A first number added (`PHONE_CHANGED`, `sessions_revoked=false`) revokes nothing, so it has no revocation to be
stored with and is still published by the request. It changes no device.

Only notification-service binds `auth.session_revoked`. analytics-service and any other consumer of
`auth.security_event` don't receive it.
analytics-service stores each `auth.security_event` payload whole, so once it runs the new shared-lib it also
records `kept_session_id` and `sessions_revoked` (it already records session ids for sign-ins).

### What the consumer switches off

All of it runs under the per-user lock from Phase 1 and only ever sets `is_valid=false`. Rows are never deleted
and never switched on.

| Event | Rows switched off |
|---|---|
| `PHONE_CHANGED`, `sessions_revoked=false` | none |
| `PHONE_CHANGED` / `SESSIONS_REVOKED` with `kept_session_id` | every row whose session is not the kept one, NULL rows included |
| `PHONE_CHANGED` / `SESSIONS_REVOKED` otherwise, including events from before Phase 2 | every row of the user (as in Phase 0) |
| `auth.session_revoked`, `session_id` | that session's rows **and** the user's NULL rows |
| `auth.session_revoked`, `all_sessions` | every row of the user |

A session id that isn't a UUID is read as "unknown" and switches off every row, never fewer.
`SESSIONS_REVOKED` with `sessions_revoked=false` is treated as `true`. Another account's rows are never touched.
A token that moved to another account belongs to that account's row.

Because each event only switches rows off, the order of different events doesn't change the outcome. What a
**late** event does (one stored in the outbox while RabbitMQ was down, then delivered after the user has signed in
again) depends on its scope:

- **One session** (`auth.session_revoked` with `session_id`: logout, refresh-token reuse) switches off only that
  session's rows (and NULL rows). A device that signed in again registered from its new session, so a late
  single-session event never touches it.
- **All sessions** (`auth.session_revoked` with `all_sessions`; `SESSIONS_REVOKED` / `PHONE_CHANGED`, which
  switch off every row except the kept session's) selects rows by user, not by the sessions that existed when the
  revocation happened. Delivered late, it **also switches off a device registered from a newer session**, created
  after the revocation. This is a deliberate availability trade-off: a late event can only switch off too much,
  never leave a revoked session's device on. The device registers again, and receives push again, on its next
  launch or foreground (handbook 15.9); until then it misses push. Each event does this at most once (below).

### Each event is applied once

Events arrive at least once: the outbox republishes after a crash, RabbitMQ redelivers a message whose ack was
lost, an operator replays one from the DLQ. Applying "every session ended" twice is not harmless: a phone that
signed in again in between would be switched off by the duplicate. So the consumer:

1. applies the device-token side of a session-ending event in **its own transaction**, before the rules engine
   runs, and records the event's `event_id` in `notification.processed_session_events` in that same transaction;
2. skips an `event_id` it has already recorded (a concurrent duplicate waits on the first one's record, then
   skips);
3. retries a transient database error (lost connection, timeout, deadlock) in place after 0.5, 2 and 5 seconds,
   then lets the message go to the DLQ with nothing applied;
4. runs the rules engine afterwards in a separate transaction. Before this, both shared one transaction, so a
   rules-engine error rolled the invalidation back and dead-lettered the message with every device still on.

Records are pruned after 30 days by the consumer itself.

### Rows from before Phase 2 (legacy NULL rows)

The migration does not backfill: rows registered earlier keep `session_id = NULL`, because nothing records which
session registered them. They are handled conservatively:

- **any** session-ending event for the user switches them off, a single logout included (a NULL row may belong to
  the session that ended);
- the next successful registration from that device binds the row to its current session, and from then on it
  is handled like any other row;
- a device switched off this way registers again on its next launch or foreground, as it already does after a
  phone change.

The worst case is one extra re-registration per legacy device. A legacy row is never left valid after an event
that might concern it.

### Races

The Phase 1 lock still orders every registration against every invalidation of the same user:

- a registration in flight for a session that is ending commits first; the consumer then switches it off;
- a legacy row being bound to a still-active session in flight commits first and survives the end of another
  session;
- a phone change and a registration from the kept session, in flight: that row stays valid; a registration
  from any other session, in flight, is switched off;
- the consumer first: the registration waits, then its second session check (with the check on) sees the ended
  session and nothing is stored.

### Migrations

Three, all additive:

| Service | Revision | Down revision | Adds |
|---|---|---|---|
| notification-service | `e7b2c4d9a1f6` | `d3e8b1f5a7c4` | `device_tokens.session_id` + index |
| notification-service | `a4f1c8e2d9b7` | `e7b2c4d9a1f6` | `processed_session_events` (applied event ids) |
| auth-service | `b9e2d7c4a1f8` | `a6d3f9b2c8e4` | `session_event_outbox` |

Each must run before the code that uses it. Downgrade drops what each added. Downgrading `b9e2d7c4a1f8` drops the
outbox **only when it is empty**: while any row is left, `PENDING` or `FAILED` (events that were never published),
it raises `refusing to downgrade b9e2d7c4a1f8, auth.session_event_outbox still holds N pending and M failed
session event(s)…` and changes nothing. It never deletes or archives those rows. Turn the switch off, let the
publisher drain the table, resolve `FAILED` rows (below), then downgrade again.

`e7b2c4d9a1f6` in detail:

- **Upgrade** adds `session_id UUID NULL` and index `ix_device_tokens_user_session (user_id, session_id)`. Adding
  a nullable column without a default is a catalogue change only; the table is small (at most
  `NOTIFICATION_MAX_DEVICES_PER_USER` rows per user).
- **Downgrade** drops the index and the column. Rows keep everything else; only the binding is lost, and every
  row becomes a legacy row again.

The notification-service code maps the column, so **the migration must run before the new notification-service
code starts** (runbook §2: `docker compose run --rm --no-deps notification-service alembic upgrade head` from the
new image). The previous code ignores the column, so the migration can also run while the old code is still up.

### DLQ

A dead-lettered `auth.session_revoked` is replayable like a session-ending `auth.security_event`. Because it switches
devices off, replaying it needs `--confirm-device-token-invalidation`. Replaying an event whose device-token side
was already applied (it went to the DLQ because the rules engine failed afterwards) changes no device: the
`event_id` is already recorded, and only the rules run again.

### Monitoring and recovery

- **Outbox backlog**: `auth-session-event-publisher` logs `session_event_outbox.backlog` every 60 s with
  `pending_count`, `oldest_pending_age_seconds` and `failed_count` (no ids). It is a warning once the oldest
  pending event is older than `SESSION_EVENT_OUTBOX_STALE_SECONDS` (120) or any row is `FAILED`. Each failed
  attempt logs `session_event_outbox.retry_scheduled` with the exception type.
  Read-only check: `SELECT status, count(*), min(created_at) FROM auth.session_event_outbox GROUP BY status;`
- **Broker down**: nothing to do; events wait and go out within about a minute of the broker coming back. Each
  pass waits for at most one publish timeout (10 s) and logs one `retry_scheduled`, so the backlog log keeps its
  rhythm during the outage.
- **auth-service exits at start-up with `auth.session_event_outbox_unavailable`**: the switch is on but migration
  `b9e2d7c4a1f8` has not run. Run it (`alembic upgrade head`) or set the switch back to `false`; no request was
  served, so no revocation was lost.
- **Publisher down** (container stopped or crashing): events wait in the table; start it again. Its health check
  is the usual worker heartbeat, healthy only while connected to RabbitMQ.
- **Unroutable** (`retry_scheduled` with `UnroutableMessageError`): no queue is bound for the event, so
  notification-service's consumer has not started with Phase 2 code. Deploy or start it; the events then go out.
- **`FAILED` rows**: never published. Each needs an operator decision (fix and set it back to `PENDING`, or
  delete it knowingly); until then the user's devices from that event may still be on. None are expected.
- **Consumer side**: `notification_event_consumer.session_event_retry` warnings are transient database errors
  being retried; `dlq.depth` > 0 means messages to inspect and replay (runbook §5.8).

### Deployment order and rollback (Phase 2)

1. Release shared-lib with the new event and fields (it ships inside each service's image).
2. notification-service: run migrations `e7b2c4d9a1f6` and `a4f1c8e2d9b7`, then deploy the code to all four
   notification processes. The consumer queue gains the `auth.session_revoked` binding when the consumer starts.
3. analytics-service: redeploy with the new shared-lib. This is optional, because older consumers already
   ignore the new fields.
4. auth-service: run migration `b9e2d7c4a1f8`, deploy the code, and start `auth-session-event-publisher`. With
   `SESSION_REVOCATION_EVENTS_ENABLED=false` nothing it publishes changes and the publisher finds nothing to do.
5. Then set `SESSION_REVOCATION_EVENTS_ENABLED=true` on auth-service and recreate it (the publisher reads no
   switch). Check the backlog log stays at `pending_count` 0.

The order is enforced, not only documented:

- Switch on before step 2: nothing is lost. The publisher's `require_route` finds no queue bound for
  `auth.session_revoked`, so the events stay in the outbox and are retried until the consumer binds it.
- Switch on before migration `b9e2d7c4a1f8`: auth-service refuses to start (see "Delivery"), so no request is
  served and no revocation can fail halfway.
- Switch on before the publisher runs: events wait in the outbox.

The new security-event fields are harmless at any point.

**Roll back.** Set `SESSION_REVOCATION_EVENTS_ENABLED=false`; auth-service goes back to the Phase 1 events and
the consumer goes back to switching off every device on `PHONE_CHANGED` / `SESSIONS_REVOKED`. Leave the
publisher running until the outbox is empty (`pending_count` 0) before rolling auth-service back to an image
without it; events still in the table would otherwise wait until it runs again. To drop the table as well, recreate
auth-service with the switch off first, then run `alembic downgrade a6d3f9b2c8e4`: it refuses while any event is
left. To roll the notification-service
code back:

1. Redeploy its previous image.
2. Delete the `auth.session_revoked` binding from the `notification_events` queue, or leave it: the previous
   code skips an event name it doesn't know and acks it.
3. Optionally run `alembic downgrade d3e8b1f5a7c4` (drops the applied-event records and the binding).

The migrations are reversible; they lose only the binding, the applied-event records and (auth, only when
empty) the outbox.

None of these steps touches `NOTIFICATIONS_PUSH_ENABLED`, `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED`, realtime,
retention or any rule.

## Limits

- Rows registered before Phase 2 are not re-examined; they stay valid until an event switches them off or the
  device registers again (above).
- Push still needs both switches; Phase 2 adds no switch on notification-service.
- **The window before the event arrives.** The outbox makes the event certain, not instant. While RabbitMQ or the
  publisher is down, a revoked session's device stays on until the event goes out. During that time no new
  event-driven notification is created either (those events also travel through RabbitMQ), but deliveries
  already queued, scheduled checks and campaigns can still be sent to it. Push dispatch does not ask
  auth-service per delivery.
- **A late all-sessions event switches off newer devices once.** An all-sessions event (suspension, deletion,
  "sign out everywhere", a phone change) delivered after the user has already signed in again also switches off
  the device registered from the newer session, until it registers again on its next launch or foreground.
  Availability only: it never leaves a revoked session on. A single-session event (logout, refresh-token reuse)
  never does this. See "What the consumer switches off".
- **Expired sessions are not revocations.** A session that simply expires (refresh token past its lifetime)
  publishes nothing, so its device's row stays valid until the app deletes it or the provider reports the token
  dead.
- **The switch off is not durable** (see "Delivery" above).
- A device that is signed out but never told the server (no `DELETE`) keeps its row until an event switches it
  off. Clients should keep calling `DELETE` before logout.

## Tests

- `auth-service/tests/test_internal_session_status_api.py`: credential, request shape, and every way a session
  ends, through the real sign-in flows.
- `notification-service/tests/test_push_session_validation.py`: switch defaults, the push gate, the client
  contract, the two checks through the API, fail closed, GET/DELETE independence, ownership, and the lock with
  real concurrent Postgres transactions.
- `notification-service/tests/test_unified_notifications_phase2_push_switch.py`: push requested without the
  session check stays suppressed in the rules engine, the dispatcher and admin retry.
- `auth-service/tests/test_session_revocation_events.py` (Phase 2): the switch (off: payloads as before), every
  revocation path and its scope, and that each payload parses with the previous `AuthSecurityEvent`.
- `auth-service/tests/test_session_event_outbox.py` (Phase 2): revocations with the broker down, the event written
  by the revocation's own transaction, retry with backoff for broker down / unroutable / timeout, publication
  after recovery with the same `event_id`, republish after a crash, two publishers, `FAILED` rows, the backlog
  log, a purged account's last event; a broker outage costing one timeout per pass (not one per row), a publisher
  waiting on the broker locking only its own row, unroutable not ending the pass, a cancelled pass losing nothing.
- `auth-service/tests/test_session_event_outbox_safety.py` (Phase 2): downgrade of `b9e2d7c4a1f8` refusing with
  pending or `FAILED` rows and succeeding (and upgrading again) when empty; the start-up check with the migration
  present and missing (table or column), refusal to start with the switch on, nothing checked with it off; every
  revocation running in the API process.
- `notification-service/tests/test_session_event_idempotency.py` (Phase 2): duplicates after a new sign-in,
  concurrent duplicates, late first delivery (all-sessions events switch off a newer device once; a
  single-session event never does), a rules-engine failure, a crash part-way, transient and permanent database
  errors, pruning.
- `notification-service/tests/test_push_session_binding.py` (Phase 2): migration head and column, binding through
  the API (check on and off), legacy rows, refusals leaving rows unchanged, ownership and the device cap, every
  consumer case, order and redelivery, races with real concurrent transactions, and DLQ confirmation.
- `shared-lib/tests/test_auth_session_events.py` (Phase 2): the event contract, and that a consumer on the
  previous shared-lib skips `auth.session_revoked` (acked, not dead-lettered) and ignores the new fields.
