# Why Instagram automation data stops on 2026-08-31

**Investigated:** 2026-12-22, read-only. Nothing was changed in production or at Meta.

## Result

Automations stopped because **Meta no longer sends Sendlo any Instagram events**. Analytics is correct: there has been nothing
to count. The most likely trigger is an outage on our side in September and October, during which Sendlo answered Meta's
deliveries with errors.

## Evidence

| When (UTC) | What | Source |
|---|---|---|
| 28 Aug | Code is written that needs 10 new columns in `webhook.events` | git `1a1b841`, `c7c6305` |
| 31 Aug 07:57 | Last Instagram event stored | `webhook.events` |
| 1 Oct 06:12 | Meta delivers twice. One is answered `500`, the next `200`; nothing is stored | nginx log |
| 7 Nov 08:24 | The two missing migrations are applied and the outbox worker recovers after 33,625 restarts | [recovery record](../audits/PRODUCTION_WEBHOOK_RECOVERY_2026-11-07.md) |
| 1 Oct to 22 Dec | No further request from Meta (the log is complete since 29 Sep) | nginx log |

**What works today:** the Instagram account is connected, its token was renewed on 8 Dec and is valid until Feb 2027, its
profile is read every day, two automations are on, and the webhook address answers.

**Not proven:** that Meta stopped *because of* the failed deliveries. Meta can switch off a webhook that keeps failing, and the
timing fits, but only the Meta App dashboard shows whether it did.

## Two settings to correct

| Setting | Now | Effect |
|---|---|---|
| `META_WEBHOOK_FIELDS` (instagram-service) | `comments` | Direct messages and button taps are not subscribed. The code default is `comments,messages,messaging_postbacks`, but `instagram-service/.env.example` still says `comments`. Button taps last arrived on 23 Aug |
| `META_VERIFY_TOKEN` (webhook-service) | the placeholder from the example file | Not a secret. Verifying the address in the dashboard with any other token fails with `403` |

## To restore it (owner, each step needs approval)

1. Meta App dashboard → Webhooks → Instagram: check that the callback address is `https://api.sendlo.app/api/v1/webhook`, that
   the subscription is active and that the app is live, not in development mode.
2. Set a new random `META_VERIFY_TOKEN`, restart webhook-service, and verify the address in the dashboard with the same token.
3. Set `META_WEBHOOK_FIELDS=comments,messages,messaging_postbacks`, restart instagram-service, then run
   `python -m app.scripts.resubscribe_webhook_fields` in its container. It subscribes every connected account again.
4. Comment on a post that has an automation. A row should appear in `webhook.events` within seconds, the reply should be sent,
   and Analytics shows the run the next day.

Events from 31 August until then can't be recovered. Meta doesn't send them again.

**To notice it earlier next time:** alert on `5xx` answers from `/api/v1/webhook`, and on several days without any event while
automations are on. Neither exists today.
