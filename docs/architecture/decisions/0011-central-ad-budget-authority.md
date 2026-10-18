# ADR 0011 — One Central Budget Authority With a Durable Postgres Ledger

**Status**: Proposed (2026-10-18) — awaiting owner approval. Not implemented.

## Context

An owner authorizes one total budget for a campaign that may run on Google
Ads and Meta Ads at once. Several actors can want to change how that money
is split: plan approval, owner edits, the optimizer, reconciliation and
emergency stop. Workers run concurrently. Platforms deliver and report
spend with delays, may overdeliver within documented limits (Google up to
2× average daily budget per day and 30.4× per month), and restate figures
later. Sendlo cannot read or cap the platform's billing in real time.

Sendlo's existing Redis usage gate (`sendlo_shared.usage.gate`) is for plan
quotas: it is fast and atomic but not durable, and it has no ledger. It is
not suitable as the source of truth for money.

## Decision

1. A single in-process component, the **Budget Authority** in
   `ads-service`, is the only code that writes budget pools, allocations
   or ledger entries. No agent, worker or adapter writes them directly.
2. Every change runs in one Postgres transaction that takes
   `SELECT … FOR UPDATE` on the campaign's `budget_pools` row, recomputes
   worst-case exposure across all platforms, and rejects the change if
   `Σ exposure > authorized_total − reserve` or the pool is `FROZEN`.
3. Every change appends to `budget_ledger_entries` (append-only, signed
   minor-unit amounts, `UNIQUE(idempotency_key)`), so retries are no-ops
   and history is reconstructable.
4. Platform budget settings are pushed only through the
   `platform_operations` outbox. When money moves between platforms, the
   decrease must be confirmed before the increase is sent.
5. Worst-case exposure, not nominal budget, is what's counted. Use platform
   cumulative caps (Google campaign total budget, Meta lifetime budget +
   campaign `spend_cap`) wherever the campaign type allows.
6. Raising the authorized total needs an owner approval record. The
   optimizer has no code path to do it.
7. A reconciliation worker compares reported spend, estimated spend and
   allocations every sync and can reduce, pause or freeze — again through
   the Authority.

## Consequences

- Concurrent workers can't overspend Sendlo's authorization: the row lock
  serializes them and the exposure check runs inside the lock.
- Sendlo still cannot promise exact billing caps. Residual risk (platform
  overdelivery within its rules, reporting lag, owner edits made directly
  in the platform UI, failed pause during an outage) is documented and
  reduced by cumulative caps, a reserve, drift detection and auto-pause.
- Budget changes take a little longer (database round trip plus outbox)
  than a direct API call. That is acceptable for money.

## Alternatives considered

- **Each platform agent manages its own budget.** Rejected — the explicit
  requirement and the core risk this ADR exists to prevent.
- **Redis counters / Lua like the usage gate.** Rejected as the source of
  truth: not durable, no audit history. Redis may still be used as a
  short-lived per-campaign lock to avoid duplicate optimizer runs.
- **Platform-level shared budgets only.** Not possible across Google and
  Meta, and Google campaign total budgets can't be shared.
