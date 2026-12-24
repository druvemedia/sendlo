# 12. WhatsApp Service (inbox, queued replies, realtime)

> **New chapter (2026-10-03).** Verified against `whatsapp-service` at `main` @ `9ce9b53` (outbound
> queue introduced in `590a39a`). Every path, field, default and status code below comes from
> `whatsapp-service/app/api/v1/*.py`, `app/schemas/*.py`, `app/services/*.py`,
> `app/workers/whatsapp_outbound_worker.py` and `app/core/config.py`. All paths are under `/api/v1`.
> Audience: web and mobile client engineers.

## What this is

A creator connects a WhatsApp Business phone number (manually, by pasting Meta credentials), then gets
an inbox: conversations started by their customers, the message history, read/unread state, the
ability to type a **free-form text reply** into an existing conversation, and a WebSocket that says
"something changed, refetch."

What it is **not** (yet): no Embedded Signup/OAuth, no message templates, no starting a new
conversation, no media messages, no bulk/campaign sends, no contacts. See
[handbook Chapter 18 §18.8](../frontend-handbook/18-not-implemented.md#188-chat--dm-inbox).

## Deployment status

> **Read this before shipping.** On 2026-10-03, production (`https://api.sendlo.app`) returned `404` for
> `GET /api/v1/whatsapp/conversations/{id}/outbound/{id}` while every other route in this chapter
> returned `401` without a token. Production is therefore **not yet running `590a39a`**, and its
> `POST …/messages` is almost certainly still the **legacy synchronous** contract (described in
> [§Legacy synchronous send](#legacy-synchronous-send-pre-590a39a)). This was inferred from the route
> probe; it was not checked with an authenticated call. Production's whatsapp-service health endpoint
> also reported `"environment":"development"` that day, which backend should look into.
>
> Build the client to accept **both** response shapes until backend confirms the deploy (see
> [§Handling both contracts during rollout](#handling-both-contracts-during-rollout)).

## Authentication

Every REST route below needs `Authorization: Bearer <access_token>` (the normal creator JWT from
`auth-service`). Ownership is always derived from the token, never from a path or body id.
Anything that doesn't exist **or** isn't yours returns `404` (never `403`), so ids can't be enumerated.

The WebSocket can't carry a header, so it uses a short-lived ticket instead (see [§Realtime](#realtime)).

## Endpoint summary

| Method | Path | Purpose | Success |
|---|---|---|---|
| POST | `/whatsapp/accounts/connect` | Connect a WhatsApp Business number | `200` |
| GET | `/whatsapp/accounts` | List your accounts (connected **and** disconnected) | `200` |
| POST | `/whatsapp/accounts/{account_id}/disconnect` | Stop using an account | `200` |
| GET | `/whatsapp/accounts/{account_id}/health` | Can this number receive messages? (WA-3) | `200` |
| POST | `/whatsapp/accounts/{account_id}/health/recheck` | Check it with Meta now (WA-3) | `200` |
| GET | `/whatsapp/conversations` | Inbox list, paginated | `200` |
| GET | `/whatsapp/conversations/{conversation_id}/messages` | Message history, paginated | `200` |
| POST | `/whatsapp/conversations/{conversation_id}/read` | Mark conversation read | `200` |
| POST | `/whatsapp/conversations/{conversation_id}/messages` | Queue a text reply | **`201`** |
| GET | `/whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}` | Status of one queued reply | `200` |
| POST | `/whatsapp/realtime/ticket` | Mint a WebSocket ticket | `200` |
| WS | `/whatsapp/realtime/stream?ticket=…` | Realtime notifications | — |

There are also six `/api/v1/internal/*` routes (user purge, an operator view of a single outbound
send, listing and replaying undelivered inbound events, and reading and changing the send limits). They need the admin service credential, Nginx does not route them, and they must never be
called from a client.

---

## Account management

### `POST /whatsapp/accounts/connect`

Rate limit: **10 requests / 60 s** per caller (scope `whatsapp-accounts-connect`) → `429`.

```json
{
  "waba_id": "102290129340398",
  "phone_number_id": "106540352242922",
  "access_token": "EAAG…"
}
```

| Field | Rules |
|---|---|
| `waba_id` | string, 1–255 chars, required |
| `phone_number_id` | string, 1–255 chars, required |
| `access_token` | string, min 1 char, required — a Meta **System User** access token with access to that number |

Unknown fields are rejected (`extra: "forbid"` → `422`).

Before anything is stored, the backend calls the WhatsApp Cloud API to read the phone number's details
with that token. So a `200` means the token really can use that number.

**200 response** (`data` = `WhatsAppAccountResponse`):
```json
{
  "id": "8f6c…",
  "waba_id": "102290129340398",
  "phone_number_id": "106540352242922",
  "display_phone_number": "+91 98765 43210",
  "verified_name": "Acme Salon",
  "connected": true,
  "created_at": "2026-10-01T09:12:44.120Z",
  "health": "HEALTHY",
  "subscription_status": "SUBSCRIBED"
}
```
The access token is **never** returned by any endpoint.

> **`connected: true` does not prove that messages can be received; `health` does (WA-3).** Meta delivers a customer's
> messages only if their WhatsApp Business Account is subscribed to Sendlo's Meta app. Connecting makes that
> subscription. If Meta can't do it right now, the answer is still `200`, with `health: "PENDING"`, and Sendlo keeps
> trying. See [Account health](#get-whatsappaccountsaccount_idhealth).

Reconnecting the same `phone_number_id` as the same user updates the stored credentials and sets
`connected: true` again.

| Status | `errors[0].code` | When | UI |
|---|---|---|---|
| `502` | `EXTERNAL_SERVICE_ERROR` | Meta rejected the token/phone number id (401/403 from Meta), or Meta was unreachable | "Check your access token and phone number ID" + retry |
| `422` | `WRONG_APP` | The token was made with another Meta app, not Sendlo's (WA-3) | "This token does not belong to Sendlo. Connect again and authorise Sendlo." |
| `422` | `MISSING_PERMISSION` | The token lacks a WhatsApp permission, or access to this WABA (WA-3) | Ask the user to authorise again and select this WhatsApp Business Account |
| `422` | `WRONG_NUMBER` | The phone number does not belong to that WABA (WA-3) | "Check the WABA ID and the phone number ID" |
| `409` | `CONFLICT` | This phone number is, or **ever was**, connected to a different Sendlo user | Explain it belongs to another account; no retry |
| `403` | `ACCOUNT_RESTRICTED` | The Sendlo account is being deleted (deletion requested, or an admin deletion in progress). Checked before the token is sent to Meta or stored (H1, 2026-11-24) | Explain; no retry |
| `503` | `TEMPORARILY_UNAVAILABLE` | The account's restriction state couldn't be confirmed; nothing was validated or stored | Retry shortly |
| `422` | — (schema) | Missing/empty/extra fields | Inline field errors |
| `429` | `RATE_LIMITED` | Connect rate limit hit | Back off |

**Security requirements for clients.** The `access_token` is a long-lived Meta credential.
- Send it only in this request body over HTTPS. Never log it, never put it in a URL, analytics event,
  crash report or persisted form state.
- Don't keep it in client storage after the request completes (clear the input field).
- Disconnecting in Sendlo does **not** revoke the token at Meta. Tell users to rotate/revoke it in Meta
  Business Manager if they want it dead.

### `GET /whatsapp/accounts`

Returns **all** of the caller's accounts as an unpaginated array, including disconnected ones
(`connected: false`). No ordering is guaranteed. Filter on `connected` in the UI.

### `POST /whatsapp/accounts/{account_id}/disconnect`

Marks the account disconnected locally (`data: null`, message "WhatsApp account disconnected").
`404` if not found or not yours. Existing conversations stay readable. Replies into a conversation
whose account is disconnected return `404 "Conversation not found"`.

Messages that customers send while the number is disconnected are **kept for up to 90 days** and appear in the inbox after the same
Sendlo user reconnects the number (WA-3). Until then nothing is shown, and nobody is told about them. They arrive in the
order the customers sent them, with their original time in `occurred_at`, and count as unread. After a long
disconnection this can take several minutes. Messages older than 90 days are deleted and never appear; say so before
the user confirms the disconnection.

### `GET /whatsapp/accounts/{account_id}/health`

The result of the last check. Never calls Meta, so it is safe to call when a screen opens. `404` if not yours.

```json
{
  "whatsapp_account_id": "8f6c…",
  "health": "ACTION_REQUIRED",
  "connected": true,
  "auth_status": "INVALID_TOKEN",
  "subscription_status": "SUBSCRIBED",
  "meta_error_code": 190,
  "checked_at": "2026-12-23T09:12:44Z",
  "next_check_at": "2026-12-23T15:10:02Z",
  "last_inbound_at": "2026-12-23T08:55:10Z"
}
```

| `health` | Meaning | UI |
|---|---|---|
| `HEALTHY` | Token valid, WABA subscribed | Nothing |
| `PENDING` | Meta has not confirmed the subscription yet; Sendlo tries again by itself | "Finishing setup" |
| `ACTION_REQUIRED` | The owner has to act; `auth_status` or `subscription_status` says why | "Reconnect WhatsApp" |
| `UNKNOWN` | **Not checked yet**. Not an error | Nothing |
| `DISCONNECTED` | Disconnected in Sendlo | "Connect" |

`auth_status`: `UNKNOWN`, `OK`, `INVALID_TOKEN`, `WRONG_APP`, `MISSING_PERMISSION`, `WRONG_NUMBER`.
`subscription_status`: `UNKNOWN`, `PENDING`, `SUBSCRIBED`, `FAILED`. Treat a value you don't know as `UNKNOWN`.

### `POST /whatsapp/accounts/{account_id}/health/recheck`

Checks with Meta now, and restores a lost subscription. No body; same response as above. Offer it as "Check again"
after the user fixed something at Meta.

`404` not yours · `409 CONFLICT` account is disconnected · `429 RATE_LIMITED` more than 6 an hour for one account ·
`403 ACCOUNT_RESTRICTED` / `503 TEMPORARILY_UNAVAILABLE` as for connect.

---

## Conversations

### `GET /whatsapp/conversations`

Query: `page` (default 1, min 1), `page_size` (default 20, 1–100).
Order: most recently active first (`last_message_at` desc, nulls last).
Totals: `metadata.page`, `metadata.page_size`, `metadata.total`.

Each item (`ConversationResponse`):
```json
{
  "id": "c1a2…",
  "whatsapp_account_id": "8f6c…",
  "contact_wa_id": "919876543210",
  "contact_name": "Priya",
  "last_message_at": "2026-10-02T14:03:11Z",
  "last_read_at": "2026-10-02T13:59:00Z",
  "unread_count": 2,
  "created_at": "2026-09-30T08:00:00Z"
}
```
- `unread_count` = number of **inbound** messages sent, or received by Sendlo, after `last_read_at` (all inbound
  messages if it was never read). So a message delivered late still counts (WA-3). Your own outbound messages never count.
- Conversations from disconnected accounts are still listed.
- A conversation is created only when a customer messages the number. There is no "new conversation"
  endpoint.
- **`contact_wa_id` can be `null`** (WA5-1a): WhatsApp does not always share a customer's phone number. Show
  `contact_name`, or a neutral label if that is `null` too, and use `id` as the key. The number can appear later in the
  same conversation, and two conversations can show the same number, because numbers pass to other people. Never merge
  them in the client. A reply goes to the number shown in that conversation, so in an old conversation it can reach the
  number's new owner.

### `GET /whatsapp/conversations/{conversation_id}/messages`

Query: `page` (default 1), `page_size` (default 50, 1–100). `404` if not yours.

**Order is oldest first, across the whole conversation.** Page 1 holds the *oldest* messages. To open a
chat at the bottom, read `metadata.total` first and request page `ceil(total / page_size)`, then page
backwards as the user scrolls up.

Each item (`ConversationMessageResponse`):
```json
{
  "id": "m9…",
  "conversation_id": "c1a2…",
  "direction": "OUTBOUND",
  "wa_message_id": "wamid.HBgM…",
  "message_type": "text",
  "text_body": "See you at 5!",
  "occurred_at": "2026-10-02T14:03:11Z",
  "status": "DELIVERED",
  "sent_at": "2026-10-02T14:03:12Z",
  "delivered_at": "2026-10-02T14:03:15Z",
  "read_at": null,
  "failed_reason": null,
  "created_at": "2026-10-02T14:03:12Z"
}
```
- `direction`: `INBOUND` | `OUTBOUND`.
- `status` (outbound only; `null` on inbound): `SENT` → `DELIVERED` → `READ`, or terminal `FAILED`
  (with `failed_reason`). Status only moves forward, also when events arrive late or at the same time. A
  late failure report never replaces `READ`, or a delivery that happened after it.
- `text_body` can be `null` for non-text inbound messages. Render a placeholder by `message_type`.
- A reply you queued does **not** appear here until the worker has delivered it to Meta (see
  [§Message lifecycle](#message-lifecycle)).

### `POST /whatsapp/conversations/{conversation_id}/read`

Marks the conversation read as of now. Response: `{ "unread_count": 0 }` (non-zero only if an inbound
message arrived in the same instant). Also pushes `conversation.unread_updated` on the WebSocket.
`404` if not yours.

---

## Outbound messaging

### `POST /whatsapp/conversations/{conversation_id}/messages`

Queues one free-form text reply. **The request never talks to Meta**; delivery happens afterwards in
`whatsapp-outbound-worker`.

Request (`extra: "forbid"`):
```json
{ "text": "See you at 5!", "idempotency_key": "6c1e0f3a-6d55-4f3c-9b1e-3c1d2a7f9e10" }
```
| Field | Rules |
|---|---|
| `text` | 1–4096 chars, required |
| `idempotency_key` | 1–255 chars, **required** |

**201 response** (`data` = `QueuedOutboundSendResponse`, message `"Message queued"`):
```json
{
  "id": "0b7d…",
  "conversation_id": "c1a2…",
  "status": "QUEUED",
  "text_body": "See you at 5!",
  "created_at": "2026-10-03T06:41:02Z"
}
```
`id` is the **outbound send id**, not a message id. Keep it to poll status.

| Status | `errors[0].code` | When |
|---|---|---|
| `201` | — | Queued, **or** an idempotent repeat (see below) |
| `404` | `NOT_FOUND` | Conversation doesn't exist, isn't yours, or its account is disconnected/not yours |
| `409` | `CONFLICT` | This `idempotency_key` was already used for a different conversation or different text, or `contact_wa_id` is `null`: replies to such a conversation are not possible yet (WA5-1a). Show `message`; no retry |
| `403` | `ACCOUNT_RESTRICTED` | The Sendlo account is being deleted; nothing was queued (H1, 2026-11-24) |
| `503` | `TEMPORARILY_UNAVAILABLE` | The account's restriction state couldn't be confirmed; nothing was queued — retry shortly |
| `422` | — (schema) | Empty/too long `text`, missing key, extra fields |
| `429` | `RATE_LIMITED` | Too many new messages (WA-2); nothing was queued. Defaults: 20 a minute per conversation, 60 a minute per user, 5000 a day per WhatsApp number. An admin can change them, so don't write the numbers into the client. Tell the user to wait, then retry with the **same** `idempotency_key`. Repeating a key that is already queued is never limited |

#### Idempotency

The key is scoped to **your user** (`UNIQUE(user_id, idempotency_key)` in the database).
- **Same key + same conversation + same text** → `201` with the **existing** send, in whatever status it
  is now (`QUEUED`, `SENDING`, `SENT`, `FAILED` or `UNKNOWN`). Nothing is re-queued or re-sent. Two
  concurrent first requests with the same key also resolve to one send.
- **Same key + different conversation or text** → `409`.
- **New key** → a new send. That is how duplicates happen.

Client rules:
1. Generate the key (UUID v4) **once, when the user taps Send**, and store it with the pending message.
2. Reuse that exact key for every network retry of that message (timeouts, app restarts, offline
   replays).
3. Only mint a new key when the user deliberately sends again (see [UNKNOWN](#how-to-handle-unknown)).

### Message lifecycle

```mermaid
stateDiagram-v2
    [*] --> QUEUED: POST .../messages (201)
    QUEUED --> SENDING: worker claims it
    SENDING --> SENT: Meta returned a wamid
    SENDING --> FAILED: definite rejection or not sent
    SENDING --> UNKNOWN: ambiguous outcome / stale claim
    FAILED --> QUEUED: retryable and attempts left (after backoff)
    SENT --> [*]: ConversationMessage created + message.created pushed
```

| Status | Meaning | Terminal? |
|---|---|---|
| `QUEUED` | Saved, waiting for the worker (polls about every 2 s by default) | No |
| `SENDING` | The worker is calling Meta now | No |
| `SENT` | Meta accepted it. `wa_message_id` and, shortly after, `conversation_message_id` are set. Delivery/read receipts then show on the **message** (`status` on the messages list / `message.status_updated`) | Yes, for the send |
| `FAILED` with `next_retry_at` set | Failed, but Sendlo knows Meta never took it (rate-limited by Meta under any HTTP status, couldn't connect, or account disconnected before sending). It will be re-queued automatically at `next_retry_at` | No |
| `FAILED` with `next_retry_at = null` | Definitely rejected (bad credentials, a 4xx from Meta) or out of retries | Yes |
| `UNKNOWN` | Sendlo can't tell whether Meta got it (timeout, Meta 5xx, a success response with no message id, or the worker died mid-send for over 15 min). **Never retried automatically** | Yes |

Retry policy (backend defaults): at most `WHATSAPP_OUTBOUND_MAX_ATTEMPTS` = **3** Meta attempts per send;
waits between attempts of 60 s, then 120 s (`60 × 2^(n-1)`, capped at 1 h). A send stuck in `SENDING`
longer than 900 s is moved to `UNKNOWN`, never back to `QUEUED`.

The `failure category` the worker uses is not exposed. Use `status` + `next_retry_at` as above, and show
`last_error` only as a diagnostic (it is sanitized server-side and never contains tokens or message
text).

### Outbound status

#### `GET /whatsapp/conversations/{conversation_id}/outbound/{outbound_send_id}`

Read-only and database-only: it never calls Meta and never changes anything. `404` if the send doesn't
exist, isn't yours, or belongs to a different conversation.

```json
{
  "id": "0b7d…",
  "conversation_id": "c1a2…",
  "status": "FAILED",
  "text_body": "See you at 5!",
  "attempt_count": 1,
  "wa_message_id": null,
  "conversation_message_id": null,
  "last_error": "HTTP 429: …",
  "next_retry_at": "2026-10-03T06:42:05Z",
  "claimed_at": "2026-10-03T06:41:04Z",
  "created_at": "2026-10-03T06:41:02Z",
  "updated_at": "2026-10-03T06:41:05Z"
}
```

Since WA-3 the WebSocket sends `outbound_send.updated` on every change of `status`. The event is a hint and can be
lost, so keep polling as the fallback (back off: 2 s, 4 s, 8 s… capped ~30 s; stop at `SENT`, terminal `FAILED` or
`UNKNOWN`), and always poll when the socket is closed. `message.created` still fires once the send is `SENT`.

#### How to handle `UNKNOWN`

`UNKNOWN` means the customer **may already have the message**. The client must not resend it silently.
1. Show the bubble with a neutral "Delivery couldn't be confirmed" state, not "Failed."
2. Re-fetch the latest page of messages. If an outbound message with the same text shows up after the
   send's `created_at`, treat it as delivered.
3. Otherwise offer an explicit **"Send again"** action that warns it may duplicate. That action creates a
   **new** `idempotency_key`. Never reuse the old key for this; it would just return the same `UNKNOWN`
   send.
4. Never auto-retry `UNKNOWN`, and never map it to `FAILED`.

For terminal `FAILED`, show "Not sent" with a retry button (new key). For `FAILED` with `next_retry_at`,
show "Retrying…".

### Handling both contracts during rollout

Until backend confirms `590a39a` is deployed (see [§Deployment status](#deployment-status)), handle
both responses from `POST …/messages`. The request body is the same for both.

| Response | Contract | What to do |
|---|---|---|
| `201`, `data.status` present, no `data.wa_message_id` | Queued (this chapter) | Track `data.id` as the outbound send id; poll status / wait for `message.created` |
| `200`, `data.wa_message_id` + `data.direction` present, message `"Message sent"` | Legacy synchronous | `data` is already the final `ConversationMessageResponse`; render it as sent |

#### Legacy synchronous send (pre-`590a39a`)

For reference only. The old route called Meta inside the request and returned `200` with a
`ConversationMessageResponse`. Its idempotency was a Redis lock (30 s) plus a 24 h cached response per
`(user, key)`. A concurrent duplicate got `409 "A send with this idempotency key is already in progress"`,
and Meta errors surfaced directly as `502`. At HEAD this code path still exists (`send_reply`) but no
route reaches it.

---

## Realtime

A **notification channel only**: PostgreSQL via REST stays the source of truth, and every event means
"refetch the affected thing."

### 1. Get a ticket — `POST /whatsapp/realtime/ticket`

Bearer JWT required. Response:
```json
{ "ticket": "q2Zk…", "expires_in": 30 }
```
The ticket is random, valid for **30 seconds**, **single use** (deleted on the first connection attempt),
and bound to your user. Mint a new one for every connection and reconnection.

### 2. Connect — `GET wss://api.sendlo.app/api/v1/whatsapp/realtime/stream?ticket=<ticket>`

Production Nginx keeps this socket open for up to 3600 s of read inactivity. Heartbeats arrive well
inside that window.

| Situation | What happens |
|---|---|
| Missing, expired, already-used or unknown ticket | Socket closed with code **4401** before accept. Mint a new ticket; if the second attempt also gets 4401, refresh your access token first |
| Connected | Server relays your events; sends `{"event":"heartbeat"}` after ~15 s idle |
| Your access token expires while connected (WA-3) | Closed with **4401**. Refresh the token, mint a ticket, reconnect |
| The account is restricted (WA-3) | Closed with **4403**. Do **not** reconnect |
| The server can't tell whether the account is restricted (WA-3) | Closed with **1013**. Reconnect with backoff |
| Server or network drops | Ordinary close/error. Reconnect (below) |

### 3. Events

Every frame is JSON: `{"event": "<type>", "data": {…}}`.

| `event` | `data` | Client action |
|---|---|---|
| `message.created` | `conversation_id`, `message_id`, `direction`, `wa_message_id`, `message_type`, `text_body`, `occurred_at`; plus `status` when it's your own delivered reply | Append/refetch the thread; move the conversation to the top |
| `message.status_updated` | `conversation_id`, `message_id`, `wa_message_id`, `status`, `sent_at`, `delivered_at`, `read_at`, `failed_reason`, `updated_at` | Update that message's ticks. Ignore an event whose `updated_at` is older than the one you have |
| `outbound_send.updated` | `conversation_id`, `outbound_send_id`, `status`, `next_retry_at`, `updated_at` | Update that reply's state. Same rule for `updated_at`. For `last_error`, call the status endpoint |
| `conversation.unread_updated` | `conversation_id`, `unread_count` | Update the badge |
| `heartbeat` | none | Ignore (optionally use as liveness) |

`outbound_send.updated` reports `SENDING`, `SENT`, `FAILED`, `UNKNOWN`, and `QUEUED` when a failed send is tried again.
There is no event for the first `QUEUED`; that is the `201` answer. There is no event replay and no `last_event_id`.

### 4. Reconnection and REST resync

1. Reconnect with exponential backoff (e.g. 1 s, 2 s, 4 s… cap 30 s, with jitter), minting a new ticket
   each time.
2. After every successful (re)connect, refetch `GET /whatsapp/conversations` and the open thread's
   latest page, and poll any outbound sends still pending. Events that happened while disconnected are
   gone.
3. On mobile, close the socket when the app goes to the background and reconnect on resume (handbook
   [Chapter 15](../frontend-handbook/15-mobile-integration.md#whatsapp-realtime-on-mobile)).

---

## Integration examples

### Send a reply with retry-safe idempotency (TypeScript)
```ts
async function sendReply(conversationId: string, text: string, pending: PendingStore) {
  const key = pending.keyFor(conversationId, text) ?? crypto.randomUUID(); // once per user tap
  pending.save(conversationId, text, key);
  const res = await api.raw.post(`/whatsapp/conversations/${conversationId}/messages`, {
    text, idempotency_key: key,
  });
  if (res.status === 201) return { kind: "queued", sendId: res.data.data.id };
  if (res.status === 200) return { kind: "sent", message: res.data.data }; // legacy contract
  throw res;
}
```

### Poll a queued send
```ts
async function waitForSend(conversationId: string, sendId: string) {
  for (let delay = 2000; ; delay = Math.min(delay * 2, 30000)) {
    const s = (await api.get(`/whatsapp/conversations/${conversationId}/outbound/${sendId}`)).data;
    if (s.status === "SENT") return s;                       // then refetch messages
    if (s.status === "UNKNOWN") return s;                    // see "How to handle UNKNOWN"
    if (s.status === "FAILED" && !s.next_retry_at) return s; // terminal
    await sleep(delay);
  }
}
```

## Checklist

- [ ] Base URL `https://api.sendlo.app`; WebSocket `wss://api.sendlo.app/api/v1/whatsapp/realtime/stream`
- [ ] Access token never logged or persisted after connect
- [ ] Message history opened at the **last** page (oldest-first ordering)
- [ ] One `idempotency_key` per user send, reused across retries
- [ ] `201` queued and `200` legacy responses both handled until the deploy is confirmed
- [ ] `UNKNOWN` shown as "couldn't confirm", never auto-resent
- [ ] `health` shown for each account; `UNKNOWN` not shown as an error
- [ ] Fresh ticket per connection; 4401, 4403 and 1013 handled; REST resync after every reconnect
