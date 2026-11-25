# GMB Auto-Fix P3 (services): implementation notes

Status: **in development** on `feature/gmb-autofix-p3-services`, not released. `GMB_SERVICES_FIX_ENABLED`
defaults to `false`. No live Google write has been made. Each phase needs explicit approval before it starts.
The P3.10 release gate (deploy, live run on a Sendlo-owned test profile, flag on) is separately gated.

## Approved decisions (2026-11-25)

1. **Editing scope.**
   - Add services only, and fill only missing descriptions.
   - Never delete, rename, reprice, reorder or overwrite an existing description.
   - Every existing service is preserved, including fields Sendlo doesn't understand.
   - Duplicate and over-stuffed services (SVC_006, SVC_007) stay manual guidance.
2. **Custom services.**
   - Names come only from the owner, entered in Sendlo.
   - The owner selects the category. The primary category is only a preselected suggestion, which the owner must
     confirm.
   - AI may write descriptions, never names.
3. **Quota.** One services proposal uses one unit of the monthly 20-proposal AI quota, however many descriptions it
   contains. At most 10 new services per fix, enforced server-side.
4. **Flag.** `GMB_SERVICES_FIX_ENABLED=false`, independent of `GMB_FIX_ENABLED` in both directions. P2 is unchanged.
   P3 routes and workers fail closed when the flag is off or unavailable.
5. **Consent.** P3 has its own consent version, which:
   - explains that Google may replace the whole services list on a write;
   - explains that Sendlo preserves existing services and adds only owner-approved additions;
   - requires explicit approval.

   P2 consent never authorises P3.
6. **Test profile.** No live writes and no deploy. The requirements for an eligible Sendlo-owned test profile
   belong to P3.10.

## Phase status

| Phase | Content | State |
|---|---|---|
| P3.0 | Per-kind fix interface (`app/services/fix/kinds.py`); only DESCRIPTION is registered | Done (commit `f1534d7`) |
| P3.1 | Services read and write on the Google client; `service_items.read_state` (editability, verbatim items) | Done (commit `f1534d7`) |
| P3.2 | Read-modify-write merge, full-list fingerprint, pre-write check (`app/services/fix/service_merge.py`) | Done; not wired into the worker |
| P3.3 – P3.10 | Validator, proposals, API, worker, deletion reporting, web, docs, release gate | Not started |

## The P3.2 contract P3.6 must wire into the worker

The SERVICE_ITEMS kind (registered in P3.6) builds its write body only through
`service_merge.read_and_prepare` / `prepare_write`. That means:
- a fresh read immediately before writing;
- the fingerprint the owner approved;
- the approved `ServicesChange`.

Each `WriteRefused` maps onto the existing fix status machine like this:

| Refusal | Meaning | Fix outcome (P3.6) | Execution attempt |
|---|---|---|---|
| `UNREADABLE` | Google's answer can't be interpreted | Requeue, nothing written | Not consumed |
| `EDITABILITY_UNKNOWN` | `canModifyServiceList` isn't reported as `true` | Requeue, nothing written | Not consumed |
| `NOT_EDITABLE` | Google says this listing's services can't be changed | `FAILED service_list_not_editable` | Final |
| `LIST_CHANGED` | The list no longer matches the approved fingerprint | `STALE`, a fresh proposal is required (the stale approval is never merged) | Final |
| `MERGE_REJECTED` | The approved change can't be applied cleanly | `FAILED services_merge_rejected` | Final |

The dry run (`validateOnly`) and the real write both send `PreparedWrite.items` unchanged.
`PreparedWrite.after_fingerprint` is what the P3.6 read-back compares against. Google documents that it
de-duplicates services itself, which is why the merge rejects duplicate additions.

## Known worker issue for P3.6

`app/workers/gmb_fix_worker.py` skips its **whole pass** (claiming, execution and reconciliation) when
`GMB_FIX_ENABLED=false`. P3.6 must let each fix kind run on its own flag:
- P2 must behave exactly as today;
- SERVICE_ITEMS fixes must run only when `GMB_SERVICES_FIX_ENABLED` is on;
- neither flag may ever enable the other kind;
- claiming should only pick kinds whose flag is on, so a disabled kind isn't claimed and requeued every pass.

The worker's flag behaviour is deliberately unchanged in P3.0–P3.2.

## Google API notes

- Google's `locations.patch` reference doesn't say whether `updateMask=serviceItems` replaces or merges the list.
  Sendlo treats it as replacing the whole list.
- The structured service description has a hard 300-character limit. Custom-service limits (name 140, description
  250) are recommendations only. Content limits are P3.3.
- `metadata.canModifyServiceList` isn't documented further. Sendlo writes only when it's exactly `true`.
