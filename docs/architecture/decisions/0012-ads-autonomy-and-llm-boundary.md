# ADR 0012 — LLMs Propose, Deterministic Code Decides; Autonomy Is Granted, Bounded and Revocable

**Status**: Proposed (2026-10-18) — awaiting owner approval. Not implemented.

## Context

The AI Ads Manager is meant to feel like delegating to an expert. LLMs are
good at turning a short brief into a campaign structure, ad copy and
explanations. They are not reliable as the authority for spending,
authorization, tenant access, policy clearance or publishing. Sendlo's GMB
work already uses this split: LLM output is validated by deterministic
checks (`gmb-service/app/services/ai/post_validation.py`), automation
needs an explicit, auditable per-location consent
(`gmb.gmb_reply_automation_consents`), and `ai-lib` stops immediately on a
safety refusal.

## Decision

1. AI components are **single-call, JSON-schema-constrained generators**
   (brief structurer, planner, creative writer, decision explainer), run by
   a job worker with bounded attempts (at most one repair attempt per job,
   hard per-campaign regeneration caps). They hold no tools that write to
   platforms, the ledger or credentials.
2. Every AI output passes deterministic validation (schema, platform
   specs, grounded-claims check, special-category detection, budget
   bounds) before it can be stored as a proposal. An LLM may *flag* a
   policy risk; it can never *clear* one.
3. Three authority modes per campaign: `DRAFT`, `APPROVAL`, `AUTOPILOT`.
   Autopilot needs an append-only `autopilot_grants` row naming the exact
   actions allowed and their bounds, plus the consent wording version.
   Revoking it is immediate and is never deleted from history.
4. Some actions always need explicit approval in every mode (raising
   budget, billing/account caps, special ad categories, new objective/
   platform/geo, ungrounded claims, new creative concepts, resuming after
   an emergency stop).
5. Optimization is a versioned deterministic policy with minimum evidence,
   cooldowns, bounded steps and rollback criteria. An LLM writes the
   plain-language explanation only.
6. Approvals bind to a hash of the exact content approved.

## Consequences

- Hallucinated prices, offers or guarantees can't reach a live ad without
  a deterministic check failing or an owner approving that exact text.
- Autopilot is slower to "learn" than an unconstrained agent. That is
  intentional for the first release; guardrail values are proposals to
  tune with real data.

## Alternatives considered

- **Tool-using multi-agent system with platform write tools.** Rejected:
  independent agents could spend money or publish, which is explicitly
  disallowed.
- **Rules only, no LLM.** Rejected for planning/copy (that's the product
  value), kept for budget, compliance and optimization.
