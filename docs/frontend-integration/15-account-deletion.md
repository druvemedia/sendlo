# 15. Account deletion: creator app and public page (Sendlo V1.1.4)

> Added 2026-11-06. Backend contract for the **creator app** (web + mobile) and the
> **public deletion page**. The frontend apps live outside this repository: creator web
> `druvemedia/sendlo-frontend`, creator mobile `druvemedia/sendlo-mobile` (neither implements this
> chapter yet, as of 2026-11-07). This chapter
> describes what they must implement, and nothing here claims a screen already exists.
> Spec: `docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md` §4–§5, status §8a.

## 15.0 Feature flag

Every endpoint below returns **404** while `ACCOUNT_DELETION_ENABLED=false`, which is the
current default and the state in every environment. Clients should treat 404 on
`GET /api/v1/auth/public/deletion-request/info` as "feature not available". In that state,
hide the entry point. Do not show an error.

## 15.1 What the user is told: always from the backend

`GET /api/v1/auth/public/deletion-request/info` (no auth, rate-limited) returns the **only**
approved wording:

| Field | Use |
|---|---|
| `summary` | Intro paragraph. |
| `timeline[]` | Steps: 7-day cancellation window, review within 14 days (auto-approval at the deadline), "approval never shortens your 7 days". |
| `billing` | Subscription and billing text. |
| `categories[]` | `{code, label, outcome, note}` per data category. `outcome` is `deleted`, `retained` (kept as a historical or legally required record) or `access_revoked` (`account_access`). |
| `retention_notice` | Configurable (`ACCOUNT_DELETION_RETENTION_NOTICE`). It **contains no retention periods** until legal sets them. |
| `support_contact` | Configurable. `null` when unset, so hide the line. |

**Do not hard-code any of this text in the apps.** Legal wording is still open (D1 retention periods,
privacy policy). If
the text changes, only the config or `deletion_copy.py` should need to change.

## 15.2 In-app flow (authenticated creator)

1. **Settings → Delete account.** Show `info` (15.1) and a required confirmation checkbox.
2. **Re-verify.**
   - Accounts with a password send `password`.
   - Google- or Apple-only accounts first call
     `POST /api/v1/auth/me/deletion-request/otp` (Bearer JWT), which returns 202 and emails a
     deletion-scoped code. Then send `otp_code`.
3. `POST /api/v1/auth/me/deletion-request` (Bearer JWT), body
   `{password? | otp_code?, reason?(≤2000)}`:
   - **202**: request created. **200**: a request is already open, and its data is returned.
   - **401**: wrong password or code. **422**: neither credential sent. **429**: rate-limited
     (respect `Retry-After`).
4. **Every session is revoked on creation.** The app must clear its tokens and show a
   confirmation screen with `requested_at`, `cancel_until`, `deadline_at` and the
   `server_time`-based countdown. Do not try to refresh the token.
5. **Status and cancellation from then on use the public OTP flow** (15.3). Deep-link to the
   hosted page (`/api/v1/auth/public/deletion` on the API host, or wherever
   `ACCOUNT_DELETION_PUBLIC_PAGE_URL` points), or implement the same calls natively. While
   that setting is empty, emails contain **no** status link.
6. A user with an open request **cannot log in**. The login error stays generic 401 (audit §7
   item 7), so show a hint linking to the status page.

## 15.3 Public flow (no account session)

All calls go under `/api/v1/auth/public/deletion-request`. The token is sent in the
`X-Deletion-Token` header. Keep it **in memory only**: no storage, no URLs, no logs.

| Call | Result |
|---|---|
| `POST /otp {identifier}` | Always **202** "If an account exists…". The response never confirms whether an account exists. |
| `POST /verify {identifier, code}` | `{deletion_token, expires_in}` (default 900 s). 401 = invalid or expired code. |
| `GET` | `{request: DeletionRequestView \| null}` |
| `POST {reason?}` | 202 created, or 200 for an already-open request. |
| `POST /cancel` | 200 cancelled. **409** once `cancel_until` has passed by the DB clock, or deletion has started, or a decision won. The body's `errors[0]` is `{field:"status", message:<current status>}`, so re-fetch with `GET` and show the current state. |
| `GET /info` | 15.1 |

**401 on any token call** means the session expired. Restart at `/otp`.

## 15.4 `DeletionRequestView`

`id, status, channel, requested_at, cancel_until, deadline_at, approved_at, rejected_at,
rejection_reason_code, cancelled_at, deletion_started_at, completed_at, can_cancel,
server_time, progress[]`.

- **Use `can_cancel`** to decide whether to show Cancel. Do not compute it from the device
  clock. Render countdowns as `cancel_until - server_time`.
- Status meanings:
  - `PENDING`: awaiting review.
  - `APPROVED`: approved, but deletion can't start before `cancel_until`.
  - `DELETING`: in progress.
  - `COMPLETED`: done.
  - `CANCELLED`, `REJECTED`: closed. Map `rejection_reason_code` through the `info` wording.
    `REQUESTER_IDENTITY_NOT_VERIFIED` tells the user what to do.
- `progress[]`: `{code, label, state, note?}` with
  `state ∈ scheduled|pending|in_progress|deleted|retained|access_revoked|blocked|failed`. It is empty
  for CANCELLED and REJECTED.
  - **Never label a request or category "deleted" unless the backend says so.**
  - **Product decision D6 (2026-11-06): deleting an account removes the account and its access; it
    does not erase historical data.** `review_collector`, `review_customer_data`,
    `google_business_profile` and `billing_records` end as `retained`; `account_access` ends as
    `access_revoked`. Show these as "kept as historical records — not accessible to you or to any new
    account", never as "deleted".
  - `failed` means a step was dead-lettered and needs the team: show "delayed — our team is on it".
  - COMPLETED means: account deleted, access removed, the listed records retained. Never word it
    as "all your data was deleted".

## 15.5 Notifications the user receives (email)

| Event | When |
|---|---|
| SUBMITTED | The request is created. |
| APPROVED | Super Admin approval or auto-approval. |
| REJECTED | Rejection, with the reason text. |
| CANCELLED | The user cancels. |
| DELETING | Deletion starts. |
| COMPLETED | Only when the request is truly COMPLETED. |

- Each event is sent **at most once per request** (best-effort at-least-once delivery, so a
  rare duplicate is possible after a crash mid-send).
- The email is sent to the address captured at request time. After a final notice, that
  stored copy is removed.
- **SMS is not sent.** MSG91 requires a DLT-registered template per message, and only the OTP
  template exists. Phone-only accounts get no deletion notices until templates are registered
  (§8a limitations).

## 15.5a Re-registration (D6)

A person who deletes their account and later registers again with the same email or phone gets a
**new account** (new user id). Nothing from the old account is linked to it: no businesses, reviews,
customer data, Google/Instagram/WhatsApp connections, analytics or billing. Connecting the same
Google account again creates a fresh connection; the old account's history stays detached. Apps must
not offer any "restore my old data" flow.

## 15.6 Hosted public page

auth-service serves a self-contained page at **`GET /api/v1/auth/public/deletion`**. nginx
already proxies it through the existing `/api/v1/auth/` location.

- It uses a nonce CSP, no third-party assets, `no-store`, `X-Frame-Options: DENY`, and keeps
  the token in memory only.
- App Store and Play listings need a **stable public URL**. Set
  `ACCOUNT_DELETION_PUBLIC_PAGE_URL` (used in emails) to wherever product decides to expose
  it. A marketing-site page can link to it or re-implement 15.3.
- Hosting and URL choice is an open release item.
