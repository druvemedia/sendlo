"""Sendlo V1.1.4 public account-deletion page — `GET /api/v1/auth/public/deletion`.

Google Play requires a web resource where a user who no longer has the app
can request deletion. No frontend lives in this repository and nginx serves
no static files, so auth-service serves this ONE self-contained page under
the existing public `/api/v1/auth/` location (no new hosting, no nginx
change). A branded domain path can simply proxy to it.

Security: flag-gated (404 while `ACCOUNT_DELETION_ENABLED` is off), rate
limited, a strict nonce-based Content-Security-Policy (no external
resources, same-origin fetch only, no framing, no forms submitting
anywhere), `no-store`, `no-referrer`. The page holds the deletion token in
memory only (never localStorage/cookies) and inserts server data with
`textContent` only. All explanatory wording is loaded from
`/public/deletion-request/info` (`deletion_copy`), so the page never
diverges from the emails and status views.
"""

import secrets

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from app.api.deps import require_account_deletion_enabled
from app.api.v1.account_deletion import deletion_action_rate_limit

router = APIRouter()

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Delete your Sendlo account</title>
<style nonce="__NONCE__">
:root { --fg:#1d1d1f; --muted:#5b5b66; --bg:#f6f6f8; --card:#fff; --line:#dcdce3; --accent:#4f46e5;
        --danger:#b42318; --ok:#067647; --warn:#9a6700; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#ececf1; --muted:#a7a7b3; --bg:#111114; --card:#1b1b20; --line:#33333b; --accent:#8b85ff;
          --danger:#ff8a80; --ok:#6fdc9a; --warn:#ffd27a; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
main { max-width: 640px; margin: 0 auto; padding: 24px 16px 48px; }
header { display:flex; align-items:center; gap:10px; margin-bottom:20px; }
.logo { width:32px; height:32px; border-radius:8px; background:var(--accent); color:#fff; display:grid;
        place-items:center; font-weight:700; }
h1 { font-size:1.45rem; margin:0; }
h2 { font-size:1.1rem; margin:0 0 8px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:18px; margin:14px 0; }
label { display:block; font-weight:600; margin:10px 0 6px; }
input[type=text], input[type=email], input[type=tel] { width:100%; padding:12px; font-size:1rem; border:1px solid var(--line);
        border-radius:8px; background:var(--bg); color:var(--fg); }
button { margin-top:12px; padding:12px 16px; font-size:1rem; font-weight:600; border-radius:8px; border:0;
         background:var(--accent); color:#fff; cursor:pointer; width:100%; }
button.secondary { background:transparent; color:var(--accent); border:1px solid var(--line); }
button.danger { background:var(--danger); }
button[disabled] { opacity:.55; cursor:not-allowed; }
:focus-visible { outline:3px solid var(--accent); outline-offset:2px; }
.muted { color:var(--muted); font-size:.92rem; }
.msg { margin-top:12px; padding:10px 12px; border-radius:8px; border:1px solid var(--line); }
.msg.error { border-color:var(--danger); color:var(--danger); }
.msg.ok { border-color:var(--ok); color:var(--ok); }
ul.plain { padding-left:18px; margin:6px 0; }
.cat { display:flex; justify-content:space-between; gap:12px; padding:8px 0; border-top:1px solid var(--line); }
.cat:first-child { border-top:0; }
.badge { white-space:nowrap; font-size:.8rem; font-weight:700; padding:2px 8px; border-radius:999px; border:1px solid currentColor; }
.s-deleted, .s-access_revoked { color:var(--ok); } .s-retained, .s-blocked, .s-failed { color:var(--warn); } .s-scheduled, .s-pending, .s-in_progress { color:var(--muted); }
.check { display:flex; gap:10px; align-items:flex-start; margin-top:12px; font-weight:400; }
dl { display:grid; grid-template-columns:auto 1fr; gap:6px 14px; margin:8px 0 0; }
dt { color:var(--muted); } dd { margin:0; font-weight:600; }
[hidden] { display:none !important; }
</style>
</head>
<body>
<main>
  <header><div class="logo" aria-hidden="true">S</div><h1>Delete your Sendlo account</h1></header>
  <p class="muted">Use this page if you no longer have the Sendlo app. We first confirm it is you with a one-time code.</p>

  <section class="card" id="step-identify" aria-labelledby="h-identify">
    <h2 id="h-identify">1. Confirm it's you</h2>
    <label for="identifier">Email or phone number on your Sendlo account</label>
    <input id="identifier" type="text" autocomplete="username" inputmode="email" maxlength="255" required>
    <button id="send-code" type="button">Send verification code</button>
    <div id="code-area" hidden>
      <label for="code">Verification code</label>
      <input id="code" type="text" inputmode="numeric" autocomplete="one-time-code" maxlength="12" required>
      <button id="verify" type="button">Verify</button>
    </div>
  </section>

  <section class="card" id="step-status" hidden aria-labelledby="h-status">
    <h2 id="h-status">Your deletion request</h2>
    <div id="no-request" hidden>
      <p>You have no open deletion request.</p>
      <div id="info"></div>
      <label class="check"><input id="confirm" type="checkbox">
        <span>I understand what will be deleted, what is kept, and that after 7 days this can't be undone.</span></label>
      <label for="reason">Reason (optional)</label>
      <input id="reason" type="text" maxlength="500">
      <button id="submit" class="danger" type="button" disabled>Request account deletion</button>
    </div>
    <div id="request" hidden>
      <dl>
        <dt>Status</dt><dd id="r-status"></dd>
        <dt>Requested</dt><dd id="r-requested"></dd>
        <dt>Cancel until</dt><dd id="r-cancel"></dd>
        <dt>Review by</dt><dd id="r-deadline"></dd>
      </dl>
      <p id="r-explain" class="muted"></p>
      <div id="progress"></div>
      <button id="cancel" class="secondary" type="button" hidden>Cancel my deletion request</button>
    </div>
  </section>

  <div id="message" class="msg" role="status" aria-live="polite" hidden></div>
  <p class="muted" id="tz-note"></p>
</main>
<script nonce="__NONCE__">
(() => {
  "use strict";
  const API = "/api/v1/auth/public/deletion-request";
  let token = null;            // in memory only — never stored
  let info = null;
  const $ = (id) => document.getElementById(id);
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  $("tz-note").textContent = "Times are shown in your timezone (" + tz + ").";
  const fmt = (iso) => new Date(iso).toLocaleString(undefined, { dateStyle: "full", timeStyle: "short" });

  function say(text, kind) {
    const m = $("message"); m.hidden = false; m.className = "msg " + (kind || ""); m.textContent = text;
  }
  async function call(method, path, body) {
    const headers = { "Accept": "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (token) headers["X-Deletion-Token"] = token;
    const res = await fetch(API + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body),
                                          credentials: "omit", cache: "no-store" });
    let json = null; try { json = await res.json(); } catch (e) { json = null; }
    return { status: res.status, json };
  }
  function explainError(r) {
    if (r.status === 429) return "Too many attempts. Please wait a few minutes and try again.";
    if (r.status === 401) { token = null; return "That code is wrong or has expired, or your session ended. Please start again."; }
    if (r.status === 409) {
      const current = r.json && r.json.errors && r.json.errors[0] ? r.json.errors[0].message : "changed";
      return "This could not be done because the request is now " + current.toLowerCase() + ". The page has been refreshed.";
    }
    if (r.status === 422) return "Please check what you entered.";
    return "Something went wrong. Please try again later.";
  }
  const STATUS_TEXT = {
    PENDING: "Received — awaiting review", APPROVED: "Approved — deletion will start after your cancellation period",
    DELETING: "Deletion in progress — can no longer be cancelled", COMPLETED: "Account deleted — access removed",
    CANCELLED: "Cancelled — nothing was deleted", REJECTED: "Declined — nothing was deleted" };
  const STATE_TEXT = { scheduled: "Scheduled", pending: "Waiting", in_progress: "In progress", deleted: "Deleted",
                       retained: "Kept (historical record)", access_revoked: "Access removed", blocked: "On hold",
                       failed: "Delayed — our team is on it" };
  const OUTCOME_TEXT = { deleted: "Will be deleted", retained: "Kept (historical record)",
                         access_revoked: "Access will be removed", blocked: "On hold" };

  function renderCategories(target, rows, useOutcome) {
    target.textContent = "";
    for (const row of rows) {
      const div = document.createElement("div"); div.className = "cat";
      const left = document.createElement("div");
      const name = document.createElement("div"); name.textContent = row.label; left.appendChild(name);
      if (row.note) { const n = document.createElement("div"); n.className = "muted"; n.textContent = row.note; left.appendChild(n); }
      const state = useOutcome ? (OUTCOME_TEXT[row.outcome] ? row.outcome : "pending") : row.state;
      const badge = document.createElement("span"); badge.className = "badge s-" + state;
      badge.textContent = useOutcome ? (OUTCOME_TEXT[state] || "") : (STATE_TEXT[state] || state);
      div.appendChild(left); div.appendChild(badge); target.appendChild(div);
    }
  }
  function renderInfo() {
    const box = $("info"); box.textContent = "";
    const p = document.createElement("p"); p.textContent = info.summary; box.appendChild(p);
    const ul = document.createElement("ul"); ul.className = "plain";
    for (const line of info.timeline) { const li = document.createElement("li"); li.textContent = line; ul.appendChild(li); }
    box.appendChild(ul);
    const billing = document.createElement("p"); billing.textContent = info.billing; box.appendChild(billing);
    const cats = document.createElement("div"); renderCategories(cats, info.categories, true); box.appendChild(cats);
    const ret = document.createElement("p"); ret.className = "muted"; ret.textContent = info.retention_notice; box.appendChild(ret);
  }
  function renderRequest(r) {
    $("no-request").hidden = true; $("request").hidden = false;
    $("r-status").textContent = STATUS_TEXT[r.status] || r.status;
    $("r-requested").textContent = fmt(r.requested_at);
    $("r-cancel").textContent = fmt(r.cancel_until);
    $("r-deadline").textContent = fmt(r.deadline_at);
    let explain = "";
    if (r.can_cancel) explain = "You can cancel until " + fmt(r.cancel_until) + ". Approval does not shorten this.";
    else if (r.status === "DELETING") explain = "Deletion has started and can no longer be cancelled. It is only complete when every item below is done. Items marked as kept are historical records that stay on our servers without access by anyone through this account.";
    else if (r.status === "COMPLETED") explain = "Your account has been deleted and your access removed. Historical records marked as kept were not erased; they are not accessible to you or to any new account.";
    $("r-explain").textContent = explain;
    renderCategories($("progress"), r.progress || [], false);
    $("cancel").hidden = !r.can_cancel;
  }
  async function refresh() {
    const r = await call("GET", "");
    if (r.status !== 200) { say(explainError(r), "error"); return; }
    $("step-status").hidden = false;
    const request = r.json.data.request;
    const open = request && ["PENDING", "APPROVED", "DELETING", "COMPLETED"].includes(request.status);
    if (open) { renderRequest(request); return; }
    if (!info) { const i = await call("GET", "/info"); if (i.status === 200) info = i.json.data; }
    $("request").hidden = true; $("no-request").hidden = false; if (info) renderInfo();
    if (request) say("Your previous request is " + (STATUS_TEXT[request.status] || request.status).toLowerCase() + ".", "");
  }

  $("send-code").addEventListener("click", async () => {
    const identifier = $("identifier").value.trim();
    if (!identifier) { say("Enter your email or phone number.", "error"); return; }
    const r = await call("POST", "/otp", { identifier });
    if (r.status === 202) { $("code-area").hidden = false; $("code").focus();
      say("If an account exists for that email or phone, a code has been sent.", ""); }
    else say(explainError(r), "error");
  });
  $("verify").addEventListener("click", async () => {
    const r = await call("POST", "/verify", { identifier: $("identifier").value.trim(), code: $("code").value.trim() });
    if (r.status !== 200) { say(explainError(r), "error"); return; }
    token = r.json.data.deletion_token; $("step-identify").hidden = true; $("message").hidden = true; await refresh();
  });
  $("confirm").addEventListener("change", () => { $("submit").disabled = !$("confirm").checked; });
  $("submit").addEventListener("click", async () => {
    const reason = $("reason").value.trim();
    const r = await call("POST", "", reason ? { reason } : {});
    if (r.status === 202 || r.status === 200) { say("Your request was received. Check your email for the details.", "ok"); renderRequest(r.json.data); }
    else say(explainError(r), "error");
  });
  $("cancel").addEventListener("click", async () => {
    const r = await call("POST", "/cancel");
    if (r.status === 200) { say("Your deletion request was cancelled. Nothing was deleted.", "ok"); await refresh(); }
    else { say(explainError(r), "error"); if (r.status === 409) await refresh(); }
  });
})();
</script>
</body>
</html>
"""

_SECURITY_HEADERS = {
    "Cache-Control": "no-store",

    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


@router.get(
    "/public/deletion",
    response_class=HTMLResponse,
    include_in_schema=False,
    dependencies=[Depends(require_account_deletion_enabled), Depends(deletion_action_rate_limit)],
)
async def public_deletion_page() -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; img-src 'none'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
    )
    return HTMLResponse(_PAGE.replace("__NONCE__", nonce), headers={**_SECURITY_HEADERS, "Content-Security-Policy": csp})
