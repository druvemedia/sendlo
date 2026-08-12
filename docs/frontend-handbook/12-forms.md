# 12. Forms

Client-side validation rules below **mirror** the backend's actual constraints (from
[Chapter 5](05-api-integration-guide.md)'s per-endpoint bodies) so the common cases never round-trip to
the server just to fail — but the backend remains the authority. Always still handle the corresponding
`422`/`409` from the server (see [Chapter 10](10-error-handling.md)), since a mirrored client rule can
drift or miss an edge case the server enforces (e.g. duplicate-identifier conflicts can never be fully
validated client-side without an extra lookup call that doesn't exist).

## 12.1 Email

- Standard email format check (any reasonable regex/library — the backend uses Pydantic's `EmailStr`,
  which is close to RFC 5322).
- No further client-side normalization needed — the backend lowercases/trims server-side
  (`normalize_email`); do not pre-lowercase in the UI in a way that fights the user's input while
  typing.

## 12.2 Phone

- Accept free-form input; the backend normalizes via `phonenumbers` (Google's libphonenumber),
  **assuming region `IN`** for a bare national number with no country code. If you support international
  creators, use a phone-input component that lets the user pick a country code explicitly (e.g.
  `react-phone-number-input` / Expo equivalent) rather than relying on the backend's India-biased
  default assumption.
- Client-side: validate non-empty and a plausible length (7–15 digits); leave full E.164 validity
  checking to the backend's `422` response (`"Invalid phone number"`).

## 12.3 OTP

- Exactly **6 digits**, numeric only (`OTP_LENGTH=6` backend default — if this were ever reconfigured,
  it would need a corresponding frontend change; do not hardcode without checking
  [Chapter 3](03-environment-setup.md) for how this is surfaced).
- Use a segmented 6-box input (see [Chapter 17](17-reusable-components.md#otp-input)), auto-advance
  focus per digit, auto-submit on the 6th digit filled.
- Disable the resend action for 60 seconds after each send/resend (`OTP_RESEND_COOLDOWN_SECONDS`), with
  a live countdown.
- Cap visible "attempts remaining" messaging: the backend allows 5 wrong attempts before discarding the
  code entirely (`OTP_MAX_ATTEMPTS`) — after a `429`, force a resend rather than continuing to show the
  same 6 boxes.

## 12.4 Password

Mirror the backend's exact policy (`sendlo_shared/validators/password.py`) — nothing more, nothing
less:
- Minimum **8** characters
- At least **1 letter**
- At least **1 digit**
- **No** special-character requirement, **no** uppercase/lowercase mix requirement — don't add a
  stricter client-only rule; it will reject passwords the backend would accept.

```ts
function validatePasswordClientSide(password: string): string[] {
  const errors: string[] = [];
  if (password.length < 8) errors.push("Must be at least 8 characters");
  if (!/[a-zA-Z]/.test(password)) errors.push("Must contain at least one letter");
  if (!/[0-9]/.test(password)) errors.push("Must contain at least one digit");
  return errors;
}
```

Show all three rules as a live checklist (✓/✗ per rule) as the user types, matching exactly what the
server will check — this is the one password policy in the whole app, used identically at
registration, reset, and change.

## 12.5 Automation form

| Field | Client validation | Notes |
|---|---|---|
| `instagram_account_id` | required, must be one of the values from `useInstagramAccounts()` | No server-side ownership check beyond UUID shape — **never** offer an account id the user doesn't own in the picker |
| `keyword` | required for every `match_type` **except `ANY_COMMENT`**, 1–100 chars, trimmed | Server rejects empty/oversized with `422`; duplicate (post-normalization) with `409` — normalization is case/diacritic-insensitive, so don't try to pre-check uniqueness by comparing raw strings against the fetched list. For `ANY_COMMENT`, hide/disable this field — it's optional and never affects matching (see below) |
| `match_type` | one of the 6 enum values, default `CONTAINS` | See [Chapter 9](09-typescript-models.md) for the type |
| `message_template` | required, 1–4000 chars | Provide inline help text for the four supported placeholders: `{{username}}`, `{{comment}}`, `{{keyword}}`, `{{link}}`, and a live preview substituting sample values |
| `link` | optional, ≤2048 chars, valid URL format if present | |
| `priority` | integer, any value (no bound enforced server-side) | Default 0; explain "higher runs first" in a tooltip. Since only the single highest-priority match ever fires (not all matches), warn the user when saving an `ANY_COMMENT` automation alongside keyword automations that it must have a **lower** priority than any keyword rule to avoid always winning |
| `cooldown_seconds` | integer ≥ 0 | Default 0 = no cooldown |
| `max_triggers_per_user` | integer ≥ 1, or left blank for unlimited | Sending `null` explicitly on update clears it back to unlimited — distinct from omitting the field |
| `dry_run` | boolean toggle | Label clearly: "Test mode — matches will be logged but no DM will be sent" |

**REGEX-specific validation**: when `match_type === "REGEX"`, attempt `new RegExp(keyword)` client-side
before submit and show the JS engine's error inline if it throws — this won't catch every case the
backend's Python `re.compile` would (regex dialects differ subtly), but it catches the obvious ones
before a round trip. The backend's own `422` error message for an invalid pattern includes Python's
compiler error text — display it verbatim, it's specific and actionable.

**ANY_COMMENT-specific validation**: when `match_type === "ANY_COMMENT"`, there is no keyword to
validate — hide/disable the `keyword` field and show the effective label (the server's default,
`"Any comment"`, or a custom one if the user typed one) as read-only/placeholder text instead. When the
user changes `match_type` **away from** `ANY_COMMENT` to any keyword type, require them to type a real
keyword before allowing submit — otherwise the PATCH would silently reuse the old `ANY_COMMENT` label as
the new keyword (see [Chapter 5](05-api-integration-guide.md#patch-automationautomation_id)).

## 12.6 Instagram — no form to validate

The Instagram connect flow has no form fields at all (`POST /oauth/connect` takes no body) — the entire
"form" is a single button. There is nothing to client-validate.

## 12.7 General form conventions

- Disable the submit button while a mutation is `isPending` (see
  [Chapter 11 §11.4](11-loading-states.md#114-button-loading)).
- Map server-side `422` field errors back onto the exact form field via `errors[].field`'s trailing
  path segment (see [Chapter 10 §10.3](10-error-handling.md#103-a-single-error-mapping-utility)).
- Never clear a form's non-erroring fields after a failed submit — only the OTP code field should be
  cleared/refocused after a wrong-code error.
