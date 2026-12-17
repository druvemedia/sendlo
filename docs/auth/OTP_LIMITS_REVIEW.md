# OTP limits: review and recommendations

Assessment only, 2026-12-15. **Nothing recommended here is implemented.** The "Today" values are read from the code; the
authoritative description of the flows is [OTP_ONLY_AUTH_MIGRATION.md](OTP_ONLY_AUTH_MIGRATION.md).

**Migrated:** Sendlo backend, website and mobile application.
**Not migrated and explicitly excluded:** Admin panel frontend and separate PHP landing-page CMS.

## 1. Answer

- **Both limits belong in the 5–10 range, and are in it today.** Keep 5 checks per code and 10 codes per number, purpose
  and 24 hours. Don't raise either.
- **The weak point is not the size of the limits but who can use them up.** The 10 codes are counted per number, whoever
  asks for them. Anyone who knows a number can block SMS sign-in for its owner for up to 24 hours, in about 9 minutes.
- **Do first:** limit how much of a number's allowance one network can use, and keep a separate allowance for
  signed-in users (§5, 1 and 2).

## 2. Two different limits

| | Checks per code (verification attempts) | Codes per number (issuing and resending) |
|---|---|---|
| Question | How often may someone guess? | How often may we send? |
| Protects against | Guessing the code | SMS cost, message flooding, and more guesses through new codes |
| Too low | Typing errors force a new SMS | People with poor reception are locked out for a day |
| Too high | Each code becomes easier to guess | Cost, flooding, more total guesses |
| After the limit | Only this code is dead; ask for another | No code for this purpose until the window ends |

They multiply: total guesses = codes × checks. With 10 × 5 an attacker gets 50 guesses a day against one number and
purpose, a 0.005 % chance per day, or about 1.8 % if it went on every day for a year. Allowing 10 checks would double
that and help nobody: after five wrong entries a new code is quicker than five more tries.

## 3. Today and recommended

| Setting | Today (implemented) | Recommended | Why |
|---|---|---|---|
| Code length | 6 digits | Keep | NIST and OWASP ASVS minimum |
| Validity | 5 minutes; wrong guesses don't extend it | Keep | Both allow up to 10. Five is enough for Indian SMS delivery; check against real delivery times |
| Checks per code | 5 | Keep. Acceptable range 3–5; not 10 | §2 |
| Wait between codes | 60 s | 60 s for the first three, then longer (2 min, 5 min) | Slows flooding, unnoticed by most people |
| Codes per number, short window | None | **5 per 30 minutes** | Stops the daily allowance being used in minutes |
| Codes per number and purpose, 24 h | 10 | Keep 10 as the ceiling | Upper end of the range, because every sign-in now needs a code |
| Codes per number, all purposes, 24 h | 20 (admin codes to the same number count too) | Keep for signed-out requests; separate allowance for signed-in ones | §4 |
| Codes per number **from one IP**, 24 h | None | **5** | One network can't use the whole allowance |
| Code requests per IP, 24 h | 100 | Keep; watch it | Mobile carriers put many people behind one IP. Lower blocks real users, higher invites abuse |
| Requests per IP and minute | 5 sign-up, 10 send, 30 check | Keep | |
| Failed checks per account, over all codes | Not counted | Count them; tell the owner and require extra proof well before 100 | NIST's ceiling is 100 in a row |
| Account lockout | None, on purpose | Keep it that way | A lockout would give attackers another way to shut people out |

Production may still set the old, lower values (`OTP_MAX_PER_DAY_PER_IDENTIFIER=5`, `OTP_MAX_PER_DAY_PER_IP=20`) in its
`.env`. This was not checked. 20 per IP would block real users on shared networks.

### What others do

| Source | Checks | Sending |
|---|---|---|
| NIST SP 800-63B-4 ¹ | At most 100 failures in a row per account; code valid ≤ 10 min, used once | — |
| OWASP ASVS 5.0, V6 ¹ | Rate limiting required; ≥ 6 digits; valid ≤ 10 min | Must not allow malicious account lockout |
| Twilio Verify ² | 5 per verification | 5 per 10 minutes |
| Auth0 ² | 3 | 50 passwordless starts per hour and IP |
| UIDAI (Aadhaar) ² | — | 5 in 30 minutes, then about 30 minutes' wait; about 1 minute between codes |

¹ Read directly. ² From search summaries, not from the full page: confirm before relying on them. No RBI rule, Firebase or
Amazon Cognito figure was found, so none is quoted.

NIST also classes SMS codes as a *restricted* authenticator: allowed, but the risks must be known and an alternative
offered. Email recovery, Google and Apple are today's alternatives.

## 4. Using up someone else's allowance

Only the phone number is needed; no account, no access to the phone.

1. **Sign-in blocked.** Ten calls to `/login/otp/request`, one a minute, use all 10 sign-in codes in about 9 minutes. The
   owner gets `OTP_DAILY_LIMIT` until 24 hours after the first call. An IP may make 100 requests a day, so one address can
   do this to about ten numbers.
2. **Everything on that number blocked.** Adding `/register/start` for the same number reaches the cap of 20 over all
   purposes. Then step-up and deletion codes, and recovery onto this number, fail too, although the owner is signed in.
3. **Email recovery blocked.** The same works on `/recovery/request` if the email address is known.
4. **A live code burned.** `/login/otp/verify` needs no proof that the caller asked for the code. Five wrong guesses kill the
   code the owner is about to type.

The owner also receives up to 20 unwanted messages a day, and Sendlo pays for them.

**What already limits the damage:** existing sessions keep working; Google and Apple sign-in don't need a code; a caller
blocked by the IP limit can't use up anyone's allowance any more; unknown numbers behave exactly like known ones, so
the limits don't reveal who has an account.

**What doesn't help:** a higher cap (more cost, same attack) or a lockout (the same attack, easier).

## 5. Recommended changes, in order

Each needs its own approval and tests.

| # | Change | Solves |
|---|---|---|
| 1 | At most 5 codes a day for one number from one IP (IPv6: /64) | §4.1–3 from a single network |
| 2 | Separate allowance for signed-in requests (step-up, change, deletion) and for recovery | §4.2: a stranger can't block a signed-in owner |
| 3 | Return a random request id with each code and require it when checking; keep the 5 checks per id | §4.4. ASVS 6.6.2 asks for this binding |
| 4 | 5 per 30 minutes, and a growing wait | Flooding, cost |
| 5 | CAPTCHA (web) or app attestation (mobile) from about the third request for a number | Attacks from many IPs, which 1 doesn't stop |
| 6 | Accept only +91 on the server while India is the only supported country (done 2026-12-15) | Expensive international SMS fraud |
| 7 | Count failed checks per account; notify the owner, then require extra proof | Slow guessing; NIST ceiling |
| 8 | Daily SMS budget with an alert; watch codes sent against codes used | Cost, early warning |
| 9 | Passkeys or an authenticator app as an option | Dependence on SMS, SIM swap |

1, 2, 4, 6 and 8 need no client change: the apps already show the 429 and 422 messages. 3, 5 and 9, and the extra proof in 7,
need web and mobile releases.

## 6. Sources

- [NIST SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html)
- [OWASP ASVS 5.0](https://owasp.org/www-project-application-security-verification-standard/), V6: 6.1.1, 6.5.1, 6.5.4, 6.5.5, 6.6.1–6.6.3
- [OWASP Multifactor Authentication Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Multifactor_Authentication_Cheat_Sheet.html),
  [Forgot Password Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html)
- [Twilio Verify limits](https://www.twilio.com/docs/verify/api/service-rate-limits), errors
  [60202](https://www.twilio.com/docs/api/errors/60202) and [60203](https://www.twilio.com/docs/api/errors/60203)
- [Auth0 OTP attempt limits](https://support.auth0.com/center/s/article/OTP-attempt-Limits)
- [UIDAI advisory on OTP failures (PDF)](https://www.uidai.gov.in/images/resource/Advisory_regarding_improving_Authentication_success_rate_of_OTP_failures.pdf)
- Code: `auth-service/app/services/otp_service.py`, `app/core/config.py`, `app/api/v1/auth.py`
