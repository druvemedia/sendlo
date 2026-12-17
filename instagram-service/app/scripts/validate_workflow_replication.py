"""One-off operational audit: checks that every distinct `workflow_id`
referenced by a `WorkflowExecution` has a corresponding materialized
`WorkflowVersion` replica row.

This is the single-service form of "missing replicated workflow" —
automation-service can't check this itself (no cross-schema access to
instagram-service's tables, ever); this script checks the half of the
concern instagram-service actually owns.

Expected to always pass under normal operation: `automation_matched_consumer`
already refuses to create a `WorkflowExecution` unless the referenced
`WorkflowVersion` exists at that moment (see `WorkflowVersionNotReplicated`),
and `workflow_versions` rows are insert-only/immutable, never deleted — so
an execution's `workflow_id` should never later become unreplicated. A
finding here would mean either direct DB tampering or a bug in that
consumer's own logic, not something reachable through normal traffic —
still worth having as a periodic safety net, same reasoning as
automation-service's defensive "dangling workflow_id" check.

    python -m app.scripts.validate_workflow_replication
"""

import asyncio
import sys
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import database
from app.models.workflow_execution import WorkflowExecution
from app.models.workflow_version import WorkflowVersion
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("instagram-service.validate_workflow_replication")


@dataclass
class ReplicationIssue:
    workflow_id: str
    message: str


async def validate_workflow_replication(session: AsyncSession) -> list[ReplicationIssue]:
    referenced_workflow_ids = set(await session.scalars(select(WorkflowExecution.workflow_id).distinct()))
    replicated_workflow_ids = set(await session.scalars(select(WorkflowVersion.workflow_id)))

    missing = referenced_workflow_ids - replicated_workflow_ids
    return [
        ReplicationIssue(
            workflow_id=str(workflow_id),
            message="referenced by a WorkflowExecution but no WorkflowVersion replica exists",
        )
        for workflow_id in missing
    ]


async def main() -> int:
    async with database.session_scope() as session:
        issues = await validate_workflow_replication(session)
    await database.dispose()

    if not issues:
        logger.info("validate_workflow_replication.ok")
        print("All referenced workflow versions are replicated — no issues found.")
        return 0

    for issue in issues:
        logger.error(
            "validate_workflow_replication.issue",
            extra={"workflow_id": issue.workflow_id, "message": issue.message},
        )
        print(f"ISSUE workflow={issue.workflow_id}: {issue.message}")

    print(f"\n{len(issues)} issue(s) found.")
    return 1


if __name__ == "__main__":
    configure_logging("instagram-service.validate_workflow_replication", "INFO", protect_credentials=True)
    sys.exit(asyncio.run(main()))
