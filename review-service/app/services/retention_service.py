"""RC-7 / PH-1-E: Review Collector retention worker logic.

Three internal, DB-only, idempotent maintenance passes, run on a schedule
by `app/workers/retention_worker.py`:

  1. REDACT — strip customer free-text and weak session identifiers from
     sessions whose retention anchor (see `RetentionRepository`) is older
     than `REVIEW_RETENTION_REDACT_AFTER_DAYS`. Structural columns RC-6
     analytics reads (`state`, `rating`, `route`, timestamps,
     `campaign_id`, `*_char_count`, `edited_at`, version/service id
     arrays, counts) are preserved, so every RC-6 number is unchanged.
     `review_sessions.redacted_at` is set as the idempotency marker.

  2. PRUNE OUTBOX — delete `review_outbox` rows that have been PUBLISHED
     longer than `REVIEW_RETENTION_OUTBOX_PUBLISHED_AFTER_DAYS`. PENDING
     and FAILED rows are retained.

  3. PRUNE GENERATION ATTEMPTS (PH-1-E) — delete
     `questionnaire_generation_attempts` rows older than
     `REVIEW_RETENTION_GENERATION_ATTEMPTS_AFTER_DAYS`. This is an
     append-only AI-generation diagnostic log (provider / model /
     error_kind / input_hash / actor ids / token counts) with no customer
     PII, prompts, or raw output. `generated_reviews`, `review_sessions`,
     `private_feedback`, `review_handoffs` and outbox rows are untouched.

No session row is ever deleted. No event is emitted. No customer text is
logged. Review Collector does **not** promise indefinite archival of
generated or edited review content — it is operational customer content
and is redacted after the configured retention period.

Each method here performs exactly ONE batch against the injected session;
the worker owns the tick loop (one transaction per batch,
`REVIEW_RETENTION_MAX_BATCHES_PER_TICK`).
"""

from dataclasses import dataclass
from datetime import timedelta

from app.core.config import Settings
from app.repositories.retention_repository import RetentionRepository
from sendlo_shared.utils import utcnow


@dataclass
class RetentionStats:
    sessions_redacted: int = 0
    outbox_pruned: int = 0
    generation_attempts_pruned: int = 0
    redact_batches: int = 0
    outbox_batches: int = 0
    generation_attempt_batches: int = 0

    @property
    def total_processed(self) -> int:
        return (
            self.sessions_redacted
            + self.outbox_pruned
            + self.generation_attempts_pruned
        )


class RetentionService:
    def __init__(self, *, settings: Settings, repo: RetentionRepository) -> None:
        self._settings = settings
        self._repo = repo

    async def redact_batch(self) -> int:
        """Redact one batch of aged sessions. Returns how many sessions were
        redacted (0 when nothing is due)."""
        now = utcnow()
        cutoff = now - timedelta(days=self._settings.retention_redact_after_days)
        ids = await self._repo.select_redaction_candidates(
            older_than=cutoff, limit=self._settings.retention_batch_size
        )
        if not ids:
            return 0
        return await self._repo.redact_sessions(ids, now=now)

    async def prune_outbox_batch(self) -> int:
        """Delete one batch of long-PUBLISHED outbox rows. Returns how many
        rows were deleted (0 when nothing is due)."""
        cutoff = utcnow() - timedelta(
            days=self._settings.retention_outbox_published_after_days
        )
        return await self._repo.delete_published_outbox(
            older_than=cutoff, limit=self._settings.retention_batch_size
        )

    async def prune_generation_attempts_batch(self) -> int:
        """PH-1-E: delete one batch of aged `questionnaire_generation_attempts`
        rows. Returns how many were deleted (0 when nothing is due). No
        customer content is involved; the operation is idempotent."""
        cutoff = utcnow() - timedelta(
            days=self._settings.retention_generation_attempts_after_days
        )
        return await self._repo.delete_generation_attempts(
            older_than=cutoff, limit=self._settings.retention_batch_size
        )
