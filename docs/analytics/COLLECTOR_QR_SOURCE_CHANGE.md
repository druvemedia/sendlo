# Collector website: pass the QR marker on

**For:** whoever maintains the review collector website (`https://sendlo.one/r/{token}`). Its code is not in the backend,
website or mobile repository.

**Goal:** let business owners see how many customers scanned their QR code and how many opened a link.

## What changes

New QR codes contain the same address as before plus a marker: `https://sendlo.one/r/{token}?s=qr`. When the page starts a
session, send the value of `s` along:

```http
POST /api/v1/r/{token}/session
Content-Type: application/json

{ "source": "qr" }
```

- Add `source` to whatever the page already sends in this request.
- No `s` in the address: send `"source": "link"`.
- Pass the value on as it is (at most 64 characters). The server ignores values it doesn't know.
- Read `s` when the page loads, before any redirect or change of address removes it.
- Don't show the marker or change the page because of it.

```ts
const marker = new URLSearchParams(window.location.search).get("s");
const source = (marker ?? "link").slice(0, 64);
```

## Order

**Release this only after the new review-service is live.** The current one refuses unknown fields with `422`, so customers
could not start a review.

Until this change is live nothing breaks: scans are counted as "not recorded".

## Check before release

1. An address with `?s=qr` opens the page and the whole review flow works.
2. An address without it works as before.
3. A strange value (`?s=abc`) works too.
4. In Analytics → QR campaigns, a test scan appears under "QR code" and a test link under "Link".

Checked on 2026-12-21: `https://sendlo.one/r/…` answers `200` with and without `?s=qr`. The full flow with the marker has not
been tried on the live site.
