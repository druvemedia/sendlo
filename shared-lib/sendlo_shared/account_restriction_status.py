"""`GET /api/v1/internal/account-restrictions/status` — the read-only probe
admin-service's manual hard delete uses to prove, BEFORE it touches anything,
that a service's account-restriction gate is actually protecting deleted
accounts (H1 / H-2, 2026-11-24).

Why: `ACCOUNT_RESTRICTION_ENFORCEMENT_ENABLED` defaults to false, and a
disabled gate answers ALLOW for everyone. The self-service deletion flow only
relies on the runbook rule "enable enforcement before
`ACCOUNT_DELETION_ENABLED`"; the manual admin hard delete is not gated by that
flag at all. So the hard delete must not assume enforcement — it asks every
gated service, and refuses to run (fail closed) unless each one answers
`enabled: true, ready: true`. A missing setting reads as `enabled: false`; an
unreachable service or a service without this route is treated the same way.

`enabled` and `ready` describe the API process that answers. The service's
workers are separate containers, so `workers` lists what each of them last
reported about itself (audit AD-03); callers judge the whole answer with
`sendlo_shared.account_restriction_workers.enforcement_problem`. auth-service
asks the same question before it accepts a deletion request (audit AD-05).

The same probe, with `?user_id=`, lets the saga confirm a just-locked account
is RESTRICTED in every service before any cleanup runs.

Internal service credential only (`caller_dependency`); returns no user data
beyond the one state asked about. Mounted by each gated service under
`/internal`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from fastapi import APIRouter, Depends, Query

from sqlalchemy import Table

from sendlo_shared.account_restriction_workers import ENFORCEMENT_VERSION, SessionFactory, read_worker_statuses
from sendlo_shared.account_restrictions import RestrictionState
from sendlo_shared.responses import success_response

STATUS_PATH = "/account-restrictions/status"


def build_restriction_status_router(
    *, gate_provider: Callable[[], object], caller_dependency, service: str, worker_table: Table,
    session_factory: SessionFactory,
) -> APIRouter:
    """`gate_provider` returns the service's `AccountRestrictionGate` at call
    time (so tests that replace the module-level gate are honoured).
    `worker_table` / `session_factory`: where the service's workers record
    their own enforcement state."""
    router = APIRouter()

    @router.get(STATUS_PATH)
    async def account_restriction_status(
        user_id: uuid.UUID | None = Query(default=None),
        _caller=Depends(caller_dependency),
    ) -> dict:
        gate = gate_provider()
        enabled = bool(gate.enabled)
        ready = False
        user_state = None
        if enabled:
            members = await gate.restricted_set()  # None = UNKNOWN (fail closed)
            ready = members is not None
            if user_id is not None:
                if not ready:
                    user_state = RestrictionState.UNKNOWN.value
                elif str(user_id) in members:
                    user_state = RestrictionState.RESTRICTED.value
                else:
                    user_state = RestrictionState.ALLOW.value
        return success_response(data={
            "service": service,
            "enabled": enabled,
            "ready": ready,
            "refresh_after_seconds": float(getattr(gate, "refresh_after_seconds", 0.0)),
            "max_staleness_seconds": float(getattr(gate, "max_staleness_seconds", 0.0)),
            "user_state": user_state,
            "enforcement_version": ENFORCEMENT_VERSION,
            "workers": await read_worker_statuses(
                service=service, table=worker_table, session_factory=session_factory
            ),
        })

    return router
