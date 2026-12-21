# Store review sign-in (Apple App Review and Google Play)

Status: implemented 2026-12-17 (Task 12). **Not deployed. Off by default.** Turning it on in production needs the
owner's explicit approval.

Sendlo has no passwords: signing in needs a code sent by SMS. Store reviewers cannot receive that SMS. This feature lets
one dedicated account sign in with a fixed code, and nothing else.

## 1. What it does, and what it does not

While `STORE_REVIEW_DEMO_ENABLED=true`:

| Rule | How it is enforced |
|---|---|
| Only the number **+91 81697 70297** | `STORE_REVIEW_PHONE` in `auth-service/app/services/store_review.py`, compared after the usual normalization (`8169770297`, `+91 81697 70297` and `+918169770297` are the same number). Any other number gets the ordinary SMS flow. |
| Only the review account | The number must belong to the account whose id is `STORE_REVIEW_DEMO_USER_ID`. If the number ever belongs to anyone else (for example a recycled SIM now held by a customer), the fixed code does not work for it and that person gets an ordinary SMS. |
| Only sign-in | Only `POST /auth/phone/start` and `/verify`, and the older `POST /auth/login/otp/request` and `/verify`. Registration, recovery, step-up, number or email change, account deletion and admin codes all keep their ordinary SMS codes. The fixed code is refused there. |
| Not a bypass | The fixed code becomes the code *issued* by a normal sign-in request. The usual limits still apply: 60 s resend cooldown, 10 codes a day per number and 20 per destination, 100 a day per IP, 5 attempts per code, 5-minute expiry, single use, and the per-IP route limits. Suspended, deleted and deletion-pending accounts are still refused, with the same generic "Invalid credentials". |
| Ordinary permissions | Creator accounts have no roles. Admins are separate accounts in admin-service, signed in through their own channel. The review session's token has exactly the claims every creator's token has, and every service scopes data by the token's user id. |
| Guessing is capped | Wrong codes for the review number are counted. After `STORE_REVIEW_DEMO_MAX_FAILURES_PER_DAY` (default 10) within 24 hours, the fixed code stops working for 24 hours and the number falls back to the ordinary SMS flow. |
| No leakage | The code lives only in `STORE_REVIEW_DEMO_OTP` in the server environment. It is not in the repository, the apps, any response or any log. Responses are byte-for-byte the same as for any other number. |

The fixed code is a long-lived shared secret. **Turn the flag off as soon as the review is approved.**

## 2. Provisioning the account

1. Choose a dedicated mailbox the team reads and that no customer uses (for example a new `appreview@` address on a domain
   you own). It becomes the account's verified recovery address and receives its security notices.
2. Dry run, then create:
   ```bash
   docker compose exec auth-service python -m app.scripts.provision_store_review_account --email <mailbox>
   docker compose exec auth-service python -m app.scripts.provision_store_review_account --email <mailbox> --apply
   ```
   It prints `STORE_REVIEW_DEMO_USER_ID=<uuid>`. It refuses, and changes nothing, if the number or the mailbox already
   belongs to another account (it may be a real customer's), or if the review account exists but is suspended, deleted
   or pending deletion. It publishes no signup event, so the account is not counted as a signup and gets no welcome
   email. Running it again only identifies the account.
3. Sample data (Review Collector):
   ```bash
   docker compose exec review-service python -m app.scripts.seed_store_review_demo --user-id <uuid>
   docker compose exec review-service python -m app.scripts.seed_store_review_demo --user-id <uuid> --apply
   ```
   It creates one business labelled "(Sample)", one location, two active QR campaigns, the niche's catalog services (only
   if `app.scripts.seed_questionnaire` has been run) and the AI-writing context. It creates no Google review link and no
   customer ratings, reviews or feedback, so the inbox and analytics start empty. Check the id against step 2's output:
   review-service cannot see accounts and writes to whichever id it is given.
4. Instagram, Google Business Profile and WhatsApp stay **not connected**. Nothing fakes a connection; the app shows its
   real "connect" screens. Say so in the review notes (section 5).

## 3. Turning it on and off

In the production auth-service environment (not in Git):

```env
STORE_REVIEW_DEMO_ENABLED=true
STORE_REVIEW_DEMO_USER_ID=<uuid from step 2>
STORE_REVIEW_DEMO_OTP=<the six-digit code agreed with the owner>
STORE_REVIEW_DEMO_MAX_FAILURES_PER_DAY=10
```

Then recreate only auth-service (`docker compose up -d auth-service`). If the id is not a UUID or the code is not exactly
`OTP_LENGTH` digits, auth-service refuses to start, with an error that does not contain the values.

**Off:** set `STORE_REVIEW_DEMO_ENABLED=false` (and clear `STORE_REVIEW_DEMO_OTP`), then recreate auth-service. The number
immediately gets ordinary SMS codes. A code issued before the switch stays valid for at most 5 minutes.

**Rotate the code:** change `STORE_REVIEW_DEMO_OTP` and recreate auth-service; then update both store consoles.

**Clear a lock early** (after checking that the failures were not an attack):
`redis-cli DEL store_review:locked ratelimit:store_review:failures`.

## 4. Monitoring

auth-service log events (JSON, never containing the number or the code):

| Event | Level | Meaning |
|---|---|---|
| `store_review.code_issued` | info | A sign-in request for the review number got the fixed code |
| `store_review.login_succeeded` | info | Someone signed in to the review number |
| `store_review.login_failed` | warning | Failed check for the review number; `reason` = `otp_invalid`, `otp_expired`, `otp_attempts_exceeded` or `not_allowed` |
| `store_review.locked` | error | Failure limit reached; the fixed code is off for 24 hours |
| `store_review.code_refused_locked` | warning | Sign-in request while locked (got the ordinary SMS flow) |
| `store_review.account_mismatch` | warning | Flag on, but the number does not belong to `STORE_REVIEW_DEMO_USER_ID` |

Every attempt is also in `auth.login_attempts` (`identifier = '+918169770297'`) with IP and outcome, and every session in
`auth.sessions`. No alerting is wired up yet: watch for
`store_review.locked` and `store_review.account_mismatch`.

## 5. Entering the credentials in the store consoles

**App Store Connect:** My Apps > Sendlo > the version > **App Review Information** > **Sign-In Information**: tick
"Sign-in required", User name `8169770297`, Password `<the review code>`. In **Notes**, explain:

> Sendlo signs in with a mobile number and a one-time code; there is no password. On the sign-in screen enter the mobile
> number 8169770297 (India, +91), tap "Send code", then enter the code given in the Password field. No SMS is sent to this
> review account. Instagram, Google Business Profile and WhatsApp are not connected on this account, because they need
> the reviewer's own business accounts; the Review Collector shows a sample business.

**Google Play Console:** Sendlo > **App content** > **App access** > "All or some functionality is restricted" > **Add
instructions**: name "Store review account", username `8169770297`, password `<the review code>`, and the same notes as
above in "Any other information required to access your app". Tick that no other information is needed only if that is
true.

Codes expire 5 minutes after "Send code" is tapped, and each can be used once. Re-tapping "Send code" within 60 seconds
is refused by the normal cooldown.

## 6. Known limits (owner decisions)

- **Account deletion cannot be completed by a reviewer.** The in-app deletion request needs a code sent by SMS to the
  account's number (`deletion_phone`), and the fixed code is deliberately not accepted there. Also,
  `ACCOUNT_DELETION_ENABLED` is off in production today, so the deletion routes answer 404. Decide what the review notes
  say about deletion before submitting.
- Step-up for sensitive actions (changing number or email, linking Apple) works without a code for 10 minutes after
  sign-in; after that it needs an SMS the reviewer cannot receive.
- The lock is account-wide: anyone who knows the number can trigger it with wrong codes and block the fixed code for
  24 hours. The trade-off is deliberate: with no lock, a fixed code can be guessed forever.

## 7. Deployment dependencies

- auth-service code only (plus the two scripts). **No migration, no new table, no event or API contract change.**
- Disabled, the change does nothing: the sign-in flow is identical to today's.
- The review-service script needs no migration either; it uses existing tables.
- It depends on the OTP-only sign-in work (`feature/otp-only-auth`, already on `main` at 6f152ba), which is itself not
  deployed yet.
