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

`auth.session_revoked` is published after the revocation has committed, best effort: a broker failure is logged
(`auth.session_revoked_publish_failed`, reason and error type only) and never fails or undoes the revocation.
If the event is lost, the session check still refuses that session's next registration.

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

Because each event only switches rows off, order and redelivery don't change the outcome. A late
`auth.session_revoked` for a session the device has since left doesn't touch the row the device registered
from its new session.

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

### Migration

`e7b2c4d9a1f6` (down revision `d3e8b1f5a7c4`, notification-service):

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
devices off, replaying it needs `--confirm-device-token-invalidation`.

### Deployment order and rollback (Phase 2)

1. Release shared-lib with the new event and fields (it ships inside each service's image).
2. notification-service: run migration `e7b2c4d9a1f6`, then deploy the code to all four notification processes.
   The consumer queue gains the `auth.session_revoked` binding when the consumer starts.
3. analytics-service: redeploy with the new shared-lib. This is optional, because older consumers already
   ignore the new fields.
4. auth-service: deploy the code. With `SESSION_REVOCATION_EVENTS_ENABLED=false` nothing it publishes changes.
5. Only then set `SESSION_REVOCATION_EVENTS_ENABLED=true` on auth-service and recreate it. Turned on earlier,
   `auth.session_revoked` would find no queue bound and be dropped by the broker. It would not reach a DLQ, but
   those devices would stay on until the next event. The new security-event fields are harmless at any point.

**Roll back.** Set `SESSION_REVOCATION_EVENTS_ENABLED=false`; auth-service goes back to the Phase 1 events and
the consumer goes back to switching off every device on `PHONE_CHANGED` / `SESSIONS_REVOKED`. To roll the
notification-service code back:

1. Redeploy its previous image.
2. Delete the `auth.session_revoked` binding from the `notification_events` queue, or leave it: the previous
   code skips an event name it doesn't know and acks it.
3. Optionally run `alembic downgrade d3e8b1f5a7c4`.

The migration is reversible and loses only the binding.

None of these steps touches `NOTIFICATIONS_PUSH_ENABLED`, `DEVICE_REGISTRATION_SESSION_CHECK_ENABLED`, realtime,
retention or any rule.

## Limits

- Rows registered before Phase 2 are not re-examined; they stay valid until an event switches them off or the
  device registers again (above).
- Push still needs both switches; Phase 2 adds no switch on notification-service.
- A device that is signed out but never told the server (no `DELETE`, no event received) keeps its row until
  the token is dead at the provider. With the events on, this happens only if the event is lost.

## Tests

- `auth-service/tests/test_internal_session_status_api.py`: credential, request shape, and every way a session
  ends, through the real sign-in flows.
- `notification-service/tests/test_push_session_validation.py`: switch defaults, the push gate, the client
  contract, the two checks through the API, fail closed, GET/DELETE independence, ownership, and the lock with
  real concurrent Postgres transactions.
- `notification-service/tests/test_unified_notifications_phase2_push_switch.py`: push requested without the
  session check stays suppressed in the rules engine, the dispatcher and admin retry.
- `auth-service/tests/test_session_revocation_events.py` (Phase 2): the switch (off: payloads as before), every
  revocation path and its scope, best-effort publishing, and that each payload parses with the previous
  `AuthSecurityEvent`.
- `notification-service/tests/test_push_session_binding.py` (Phase 2): migration head and column, binding through
  the API (check on and off), legacy rows, refusals leaving rows unchanged, ownership and the device cap, every
  consumer case, order and redelivery, races with real concurrent transactions, and DLQ confirmation.
- `shared-lib/tests/test_auth_session_events.py` (Phase 2): the event contract, and that a consumer on the
  previous shared-lib skips `auth.session_revoked` (acked, not dead-lettered) and ignores the new fields.
