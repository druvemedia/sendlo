# Notification route map

> Unified Notifications Phase 0, 2026-12-22. Source of truth in code:
> `notification-service/app/core/notification_links.py` (`ROUTE_MAP`). Keep the two in step.

Every notification link leaves notification-service through one of three fields. Each is checked
at render time (dispatch and admin preview). An unsafe link is **dropped**, never redirected.

| Field | Read by | Allowed | Stored / sent as |
|---|---|---|---|
| in-app `action_url` | website bell **and** mobile Activity | a safe relative path, or an absolute URL on `FRONTEND_BASE_URL`'s origin | always the **relative path** (so the mobile app can route it) |
| push `deep_link` | mobile app only | `sendlo://<safe path>` or a safe relative path | `sendlo://<path>` |
| email button `url` | a browser | an absolute URL on `FRONTEND_BASE_URL` (or `NOTIFICATION_EMAIL_LINK_EXTRA_ORIGINS`), or a relative path | absolute URL on that origin; an unsafe button renders as plain text |

A "safe path" starts with a single `/`, uses only URL-safe characters, has no `..`/`.` segment, no
backslash, no control character (tab, CR and LF included: Python's `urlsplit` would otherwise drop
them silently) and no invalid percent-escape, and is at most 500 characters.

## Destinations

Paths checked against the website (`sendlo-frontend` `src/app`, main `2efa699`) and the mobile app
(`sendlo-mobile` `src/app`, main `37817bf`) on 2026-12-22. One `action_url` serves both clients, so
each destination uses a path that exists on both.

| Destination | In-app `action_url` (website + mobile) | Push `deep_link` (mobile) | Used by |
|---|---|---|---|
| `billing` | `/billing` | `sendlo://billing` | subscription expiring soon |
| `usage` | `/billing` (the website has no usage page) | `sendlo://usage` | usage threshold reached |
| `instagram_connection` | `/instagram` | `sendlo://connected-accounts` | Instagram token expiring soon |
| `instagram_automations` | `/instagram` | `sendlo://instagram/automations` | workflow step failed |
| `gmb` | `/gmb` | `sendlo://gmb`; one item: `sendlo://gmb/review/{{gmb_review_id}}`, `sendlo://gmb/post/{{post_id}}` | Phase 1 GMB notifications |
| `security` | `/settings` (website) | `sendlo://security` | Phase 1 account security alert |
| `reviews` (Phase 1B) | `/reviews?business={{business_id}}&section=inbox&inboxTab=feedback` or `...&inboxTab=reviews` (website only) | none used (no push channel); `sendlo://activity` placeholder | private feedback received, review collected |
| `billing` (Phase 1) | `/billing` | `sendlo://billing` | payment and subscription notifications |
| `instagram_connection` (Phase 1) | `/instagram` | `sendlo://connected-accounts` | Instagram connected, disconnected, reconnect needed |
| `activity` (fallback) | `/dashboard` | `sendlo://activity` | not used by a template yet |

There is no per-automation page keyed by `automation_id` on either client, so the workflow-failure
notification opens the automations list.

`security` is the one exception to "a path on both clients": the website keeps account security in
`/settings` and the mobile app in `/security`. The in-app link uses `/settings`; mobile push uses
`sendlo://security`. Until Phase 4's fallback, the mobile Activity screen ignores `/settings`.
The mobile `gmb/review/[id]` route takes Sendlo's review id, which is the event's `gmb_review_id`.

`reviews` is website only. The website's `/reviews` page reads `business`, `section` and `inboxTab`
(`sendlo-frontend` `useReviewParams`, main `2efa699`), opens a business only if the signed-in user owns it, and
review-service's inbox API checks ownership again (404 for anyone else's business). The mobile app
(`sendlo-mobile` main `031e231`) has no review inbox, so the two review notifications have no push channel and
mobile's Activity feed ignores the link.

## Seeded templates corrected

Alembic revision `c9a4d7e2f6b8` publishes a new version of each template below and archives the
seeded one (it skips a template an admin has already republished). `workflow_failed` EMAIL and
IN_APP use `{{dashboard_url}}`, which the rules engine now builds as `FRONTEND_BASE_URL + /instagram`.

| Template | Before (broken) | After |
|---|---|---|
| `workflow_failed` PUSH | `sendlo://automations/{{automation_id}}` | `sendlo://instagram/automations` |
| `workflow_failed` EMAIL / IN_APP (`{{dashboard_url}}`) | `…/automations/{id}` | `…/instagram` (in-app stored as `/instagram`) |
| `usage_threshold_reached` IN_APP | `/usage` | `/billing` |
| `usage_threshold_reached` EMAIL | `https://app.sendlo.app/usage` | `/billing` (resolved to the app origin) |
| `instagram_token_expiring_soon` IN_APP | `/settings/instagram` | `/instagram` |
| `instagram_token_expiring_soon` PUSH | `sendlo://settings/instagram` | `sendlo://connected-accounts` |
| `instagram_token_expiring_soon` EMAIL | `https://app.sendlo.app/settings/instagram` | `/instagram` |
| `subscription_expiring_soon` (all) | `/billing`, `sendlo://billing` | unchanged (already correct) |

## Client responsibilities (later phases)

- **Website (Phase 3):** render `action_url` only when it starts with a single `/` (defence in depth;
  the server already guarantees it). Today the bell renders it as a raw `href`.
- **Mobile (Phase 4):** open a deep link or `action_url` only when expo-router knows the route; for
  anything else open `/activity`. Today the Activity screen ignores unknown paths without a fallback.

Adding a destination: add it to `ROUTE_MAP`, to this table, and use the same path in the template.
