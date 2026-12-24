"""One-off operational script (docs/MRR_ARR_CALCULATION_AUDIT.md) — recomputes
every existing `daily_platform_metrics` row for the six currency-denominated
metrics (`mrr`, `arr`, `arpu`, `new_mrr`, `churned_mrr`, `net_new_mrr`) using
the corrected `_monthly_amount()` (paise -> rupees, `aggregation_worker.py`).

Safe and deterministic: `_aggregate_mrr` is a pure function of `raw_events`
(an immutable, append-only log — see `RawEvent`'s module docstring) as of
each date's cutoff. This script does not invent any date or value; it only
re-runs the exact same, already-corrected aggregation logic the live worker
uses, scoped to the dates that already have a persisted row for one of these
six metrics (i.e. dates that were genuinely aggregated before — never a
date that was never computed in the first place). Idempotent: re-running is
a no-op on unchanged data (recompute-and-upsert, same as the worker itself).

    python -m app.scripts.backfill_mrr_arr_currency_fix [--dry-run]
"""

import argparse
import asyncio

from app.db.session import database
from app.repositories.daily_metrics_repository import DailyMetricsRepository
from app.repositories.raw_event_repository import RawEventRepository
from app.workers.aggregation_worker import _aggregate_mrr
from sendlo_shared.logging import configure_logging, get_logger

logger = get_logger("analytics-service.backfill_mrr_arr_currency_fix")

_CURRENCY_METRICS = ["mrr", "arr", "arpu", "new_mrr", "churned_mrr", "net_new_mrr"]


async def _affected_dates(session) -> list:
    from sqlalchemy import select

    from app.models.daily_platform_metric import DailyPlatformMetric

    stmt = (
        select(DailyPlatformMetric.metric_date)
        .where(DailyPlatformMetric.metric_name.in_(_CURRENCY_METRICS))
        .distinct()
        .order_by(DailyPlatformMetric.metric_date)
    )
    result = await session.execute(stmt)
    return [row[0] for row in result.all()]


async def run(*, dry_run: bool) -> None:
    async with database.session_scope() as session:
        dates = await _affected_dates(session)

    logger.info("backfill.scope", extra={"dates": len(dates), "dry_run": dry_run})
    print(f"{len(dates)} distinct date(s) have an existing mrr/arr/arpu/new_mrr/churned_mrr/net_new_mrr row.")

    if dry_run:
        print("--dry-run: not writing anything. Dates:", [d.isoformat() for d in dates])
        return

    for day in dates:
        async with database.session_scope() as session:
            raw_repo = RawEventRepository(session)
            metrics_repo = DailyMetricsRepository(session)
            await _aggregate_mrr(day, raw_repo=raw_repo, metrics_repo=metrics_repo)
        logger.info("backfill.day_recomputed", extra={"date": day.isoformat()})

    print(f"Recomputed mrr/arr/arpu/new_mrr/churned_mrr/net_new_mrr for {len(dates)} date(s).")


async def _main(*, dry_run: bool) -> None:
    await run(dry_run=dry_run)
    await database.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    configure_logging("analytics-service.backfill_mrr_arr_currency_fix", "INFO", protect_credentials=True)
    asyncio.run(_main(dry_run=args.dry_run))
