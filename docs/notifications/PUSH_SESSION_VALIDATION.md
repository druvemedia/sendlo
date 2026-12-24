# Push registration session check (M-A Phase 1)

> Added 2026-12-24. Verified against `auth-service/app/api/v1/internal_sessions.py`,
> `auth-service/app/repositories/session_repository.py`, `notification-service/app/services/session_validation.py`,
> `notification-service/app/api/deps.py`, `notification-service/app/api/v1/notifications.py`,
> `notification-service/app/repositories/device_token_repository.py` and `notification-service/app/core/config.py`.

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
the user (`invalidate_all_for_user`). A registration in flight at that moment used to be missed: under READ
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

## Limits

- Rows registered **before** the check was on are not re-examined. The security events still switch them off.
- A plain logout publishes no event, so a device that skipped its own `DELETE` before logout keeps its row valid
  until the token is dead at the provider or the user's sessions are all revoked. The check stops that device
  from registering again; it does not remove the row.
- A phone change keeps the session that made it, but `PHONE_CHANGED` switches off all of the user's devices,
  including that one; it registers again on its next launch or foreground.

A Phase 2 proposal (a `session_id` on each device row and session-scoped events) is kept outside this repository
and needs separate approval.

## Tests

- `auth-service/tests/test_internal_session_status_api.py`: credential, request shape, and every way a session
  ends, through the real sign-in flows.
- `notification-service/tests/test_push_session_validation.py`: switch defaults, the push gate, the client
  contract, the two checks through the API, fail closed, GET/DELETE independence, ownership, and the lock with
  real concurrent Postgres transactions.
- `notification-service/tests/test_unified_notifications_phase2_push_switch.py`: push requested without the
  session check stays suppressed in the rules engine, the dispatcher and admin retry.
