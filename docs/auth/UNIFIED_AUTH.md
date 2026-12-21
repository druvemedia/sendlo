# Unified sign-in and automatic registration (Task 13)

One screen, one phone flow. Nobody chooses between "Log in" and "Register": the backend decides after the code has been
verified. This document holds the audit made before the change, then the design. The OTP rules themselves are unchanged and
stay documented in [OTP_ONLY_AUTH_MIGRATION.md](OTP_ONLY_AUTH_MIGRATION.md) §3.

Status (2026-12-21): implemented on branch `feature/unified-auth` in the backend, website and mobile repositories. Not
released, migrated or deployed. Based on backend `93de471`, website `0f40f03`, mobile `acdd134`.

## 1. Audit

### 1.1 Current behaviour

| Journey | Existing user | New user |
|---|---|---|
| Phone | `POST /login/otp/request` → `/login/otp/verify` → session | `/login/otp/request` answers the same but sends **nothing**; they must find "Create account" and go through `/register/start` → `verify-otp` → `add-identifier` → `verify-otp` → `complete` |
| Google | `POST /google/callback`, matched by Google `sub`, then by **verified** email | Same call creates the account |
| Apple (iOS) | `POST /apple/callback`, matched by Apple `sub` only | Same call creates the account, or 409 `ACCOUNT_LINK_REQUIRED` if the email is taken |

So Google and Apple are already unified in the backend. Phone is not, and both clients present two entry points.

The one structural obstacle: `auth.users.email` is `NOT NULL`, so an account cannot exist from a verified number alone.

### 1.2 What already protects the flows (kept as is)

- OTP: hashed codes, 5-minute expiry, 5 attempts, single use, 60-second cooldown, daily limits per purpose (10), per
  destination (20) and per IP (100), plus per-minute limits per IP on the routes.
- Suspended, soft-deleted and deletion-pending accounts are refused on every sign-in path (`AuthService._may_sign_in`)
  with one generic answer.
- A number typed in by an admin is unverified and is never a credential.
- Unique indexes on lower(email), phone and Google `sub`; unique (provider, subject) and (user, provider) on
  `auth.user_identities`. These decide every race.
- `sendlo_shared.capabilities` refuses gated features (automation-service) until email **and** phone are verified.
- Recovery needs a code sent to the account's email, then one sent to the new number.

### 1.3 Who depends on an account having an email

Every tracked service was searched. Outside auth-service, only these read it:

| Consumer | Without an email |
|---|---|
| `user.registered` event (`email: str`) → analytics, notification | Validation error: **must accept null first** |
| notification-service email dispatch | Retried for about 2.5 hours, then given up. Kept as is: someone who adds their email in that time still gets the welcome email |
| admin-service user list and detail | Passes the JSON through; the panel receives `null` |
| Account deletion | `notify_email` is already nullable; the code goes to the verified number |

payment, usage, gmb, instagram, whatsapp, review, webhook and automation services key everything on `user_id`. No business
data, subscription or entitlement is touched by this change.

Released clients were checked too: the website and mobile app only display the email and tolerate `null`. Both take the
first letter of the **name**, so the name must never be empty.

### 1.4 Affected files and endpoints

| Area | Change |
|---|---|
| auth-service | New `POST /auth/phone/start`, `POST /auth/phone/verify`; `email` nullable; `/auth/me` gains `onboarding_required` |
| shared-lib | `UserRegisteredEvent.email` optional |
| notification-service, analytics-service | No code change: only the new shared library |
| Website | `/login` unified; `/register/*` removed and redirected; new `/welcome` |
| Mobile | Login 1 and 2 unified; the separate sign-up screens replaced by one `onboarding` screen; `/register` leads to Login |
| admin-service, admin sign-in | None. Admin accounts live in another table and stay separate |

### 1.5 Data migration

One additive step: drop `NOT NULL` on `auth.users.email`. No row changes. It is safe under the running code, which never
writes a null. The downgrade fails while accounts without an email exist, on purpose.

### 1.6 Risks and how they are handled

| Risk | Handling |
|---|---|
| Learning whether a number has an account | `phone/start` sends a real code to every valid number. The answer comes only from whoever holds the phone |
| A second account for someone who already has one (for example made with Google, without a number) | §2.3 |
| Taking over an account through an unverified number | Refused: 409 `ACCOUNT_EXISTS`, recovery through email |
| An account with no recovery email | Both clients require name and verified email before anything else |
| More SMS to numbers without an account | Same limits as before. `/register/start` could already do this |
| Released apps | No existing endpoint changes meaning; all `/login/otp/*` and `/register/*` routes stay |
| Consumers rejecting a null email | Release order in §4 |

### 1.7 Test plan

Backend: every case in Task 13 Phase 5 against real Postgres and Redis, including races and an upgrade/downgrade of the
migration. Clients: the screens against a mocked API, plus browser tests for the website. All existing suites before and
after.

## 2. Design

### 2.1 Phone

```
POST /auth/phone/start   {phone}                                → 200, always the same answer
POST /auth/phone/verify  {phone, code, device_id?, device_name?} → tokens
```

After the code is accepted:

| The number belongs to | Result |
|---|---|
| nobody | A normal account is created (number verified, no email yet, name "Sendlo user"), `user.registered` is published, session issued |
| an account that verified it | Session issued |
| a suspended, deleted or deletion-pending account | 401 `UNAUTHORIZED`, the same generic answer as everywhere |
| an account that never verified it | 409 `ACCOUNT_EXISTS`: use account recovery |

Both routes use the existing `login_phone` code purpose. The limits are therefore shared with `/login/otp/*`: using both
gains nothing. The app-store review number works on both.

### 2.2 Onboarding

`GET /auth/me` returns `onboarding_required: true` while the account has no email. The clients then show one screen and
nothing else: name (`PATCH /auth/me`), email (`/auth/email/change/start`) and its code (`/auth/email/change/verify`). These
are existing routes with their existing step-up rule: no extra code within 10 minutes of signing in, one to the phone after.

It survives closing the app, because it depends only on the account. The mobile app also asks for agreement to the Terms and
Privacy Policy there, as its sign-up did before, and lets the user delete the account from that screen. The website has no
Terms or Privacy page configured, so it asks for nothing (as before).

### 2.3 "I already had an account"

Someone whose account has no number signs in by phone and gets a new, empty account. Onboarding then finds out, once
they have proven the email: 409 `IDENTIFIER_IN_USE`. They are sent to account recovery, which proves the email and the
number and moves the number to the old account.

For that, `_claim_phone` may take a number from an **unfinished sign-up**: verified number, no email, no Google, no Apple,
not restricted, and created within the last 24 hours. The number is that account's only credential, so whoever has just
verified it is its owner. The unfinished account is signed out and soft-deleted; nothing is erased. Anything else is
refused as before. After 24 hours the answer is also a refusal: the account may have been used, and support must decide.

### 2.4 Google and Apple

Unchanged: server-side validation, provider subject as the key, no merge by unverified email, explicit linking for Apple.
One correction: an Apple ID that hides its email and sends no name was named after the relay address ("x7k2m9q"); it is
now "Sendlo user".

An Apple ID that shares no verified email at all is still refused with 422 `APPLE_EMAIL_REQUIRED` and instructions. The app
always asks for the email, so this is rare, and accepting it could create a duplicate that cannot be linked afterwards.

Apple is offered on iOS only. The website has no Apple sign-in: it needs an Apple Services ID and return URL that do not exist.

## 3. Contract changes

| Change | Kind |
|---|---|
| `POST /auth/phone/start`, `POST /auth/phone/verify` | New |
| `onboarding_required: boolean` on every user object | New field |
| `email` on user objects can be `null` | Widened: only for accounts created through `/auth/phone/verify` |
| `user.registered.email` can be `null` | Widened |
| Admin edit of the number on an account with no email, no Google and no linked Apple ID | Now refused (422), even with the same number: an admin edit always clears the number's verification, which would lock such a user out |

## 4. Release order

1. notification-service and analytics-service, rebuilt with the new shared library, so nothing rejects a null email.
2. The auth migration, then auth-service.
3. Website, then mobile.

Steps 1 and 2 change nothing for existing clients. Rolling auth-service back after accounts without an email exist makes
`/auth/me` fail for those accounts only; fix forward, or give them an email first.

There is no feature flag: the two new endpoints work as soon as auth-service is deployed, and nothing calls them until a client
that uses them is released.

## 5. Open points

- **SMS cost.** `/phone/start` texts any valid number, 10 requests a minute per IP (`/register/start`: 5). Nothing caps the
  total over all IPs. That gap existed before; watch SMS spend after release.
- **An unfinished sign-up older than 24 hours** keeps its number until support frees it.
- **Consent.** An account exists as soon as the code is accepted, before the Terms are agreed to in onboarding. Before, the
  mobile app asked first. Needs a legal opinion.
- **Admin panel.** Its source was not available. Check that its user list and detail accept `email: null` before release.
- **Google can hold an unverified address.** Existing behaviour, unchanged: an account whose email was never verified blocks
  that address with a 409.
- **Not tested:** real SMS, real Google or Apple accounts, any device, and the clients against a running backend.
