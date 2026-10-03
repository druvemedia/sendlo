"""GMB-12G-1.1 — REAL-MODEL manual-topic relevance benchmark.

PAID, OPT-IN. Skipped entirely unless explicitly enabled, so it never runs in
normal `pytest` or CI. It sends the REAL application prompt
(`build_post_messages`) with the REAL strict schema (`post_json_schema`) through
the REAL provider adapter, reads the model's own `topic_fit`, and runs the REAL
validator (`validate_post_output`) — nothing is injected or faked.

    # a developer box / staging key — NEVER the production deployment
    export GMB_SMOKE_REAL_PROVIDERS=1
    export GMB_SMOKE_OPENAI_API_KEY=sk-...
    export GMB_SMOKE_OPENAI_MODEL=gpt-4o-mini            # default: the production text model
    export GMB_SMOKE_RESULTS_PATH=/tmp/topic_fit_results.json   # optional, outside the repo
    pytest tests/test_gmb_topic_relevance_real_benchmark.py -s -p no:cacheprovider

One call per case (36 by default). Results (no keys, no prompts, no post bodies)
are written as JSON to GMB_SMOKE_RESULTS_PATH or a temp file, and printed.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time

import pytest

if not (os.getenv("GMB_SMOKE_REAL_PROVIDERS") and os.getenv("GMB_SMOKE_OPENAI_API_KEY")):
    pytest.skip(
        "real-model relevance benchmark: set GMB_SMOKE_REAL_PROVIDERS=1 and GMB_SMOKE_OPENAI_API_KEY to run",
        allow_module_level=True,
    )

from app.models.enums import GmbPostType  # noqa: E402
from app.services.ai.post_input import GMBPostGenerationInput  # noqa: E402
from app.services.ai.post_prompts import build_post_messages, post_json_schema  # noqa: E402
from app.services.ai.post_validation import validate_post_output  # noqa: E402
from sendlo_ai.providers.openai_adapter import OpenAIAdapter  # noqa: E402
from tests.topic_relevance_matrix import (  # noqa: E402
    AMBIGUOUS_CASES,
    BUSINESSES,
    HARD_NEGATIVE_NUMBERS,
    REQUIRED_CASES,
    RELATED,
    UNRELATED,
)

MODEL = os.getenv("GMB_SMOKE_OPENAI_MODEL", "gpt-4o-mini")
CONCURRENCY = int(os.getenv("GMB_SMOKE_CONCURRENCY", "4"))


def _input(business: str, topic: str) -> GMBPostGenerationInput:
    name, category = BUSINESSES[business]
    return GMBPostGenerationInput(
        post_type=GmbPostType.UPDATE, business_name=name, category=None, description=None, brand_tone=None,
        brand_instructions=None, topic=topic, google_category=category, max_chars=1500, topic_is_manual=True,
    )


async def _run_case(adapter: OpenAIAdapter, case, sem: asyncio.Semaphore) -> dict:
    inp = _input(case.business, case.topic)
    system, user = build_post_messages(inp)
    row = {"n": case.number, "business": BUSINESSES[case.business][1], "topic": case.topic,
           "expected": case.expected, "ambiguous": case.ambiguous, "provider": "OPENAI", "model": MODEL}
    async with sem:
        t0 = time.monotonic()
        try:
            res = await adapter.complete(model=MODEL, system=system, user=user, max_output_tokens=1000,
                                         timeout_seconds=60, json_schema=post_json_schema())
            parsed = res.parsed if isinstance(res.parsed, dict) else None
            row["parsed"] = parsed is not None
            row["actual"] = parsed.get("topic_fit") if parsed else None
            ok, reason = validate_post_output(parsed, inp)
            row["validator"] = "accepted" if ok else "rejected"
            row["rejection_reason"] = reason
            row["finish_reason"] = res.finish_reason
        except Exception as exc:  # noqa: BLE001 - recorded, never raised mid-benchmark
            row.update(parsed=False, actual=None, validator=None, rejection_reason=None,
                       error=type(exc).__name__ + (f":{getattr(exc, 'kind', '')}" if hasattr(exc, "kind") else ""))
        row["latency_s"] = round(time.monotonic() - t0, 2)
    row["pass"] = row.get("actual") == case.expected
    return row


@pytest.fixture(scope="module")
def results() -> list[dict]:
    async def run() -> list[dict]:
        adapter = OpenAIAdapter(api_key=os.environ["GMB_SMOKE_OPENAI_API_KEY"])
        sem = asyncio.Semaphore(CONCURRENCY)
        return await asyncio.gather(*(_run_case(adapter, c, sem) for c in REQUIRED_CASES + AMBIGUOUS_CASES))

    rows = sorted(asyncio.run(run()), key=lambda r: r["n"])
    path = os.getenv("GMB_SMOKE_RESULTS_PATH") or os.path.join(tempfile.gettempdir(), "gmb_topic_fit_results.json")
    with open(path, "w") as fh:
        json.dump({"model": MODEL, "rows": rows}, fh, indent=1)
    print(f"\nmodel={MODEL}  results -> {path}")
    print(f"{'#':>3} {'business':<17} {'topic':<42} {'expected':<10} {'actual':<10} {'validator':<9} {'reason':<22} result")
    for r in rows:
        tag = "info" if r["ambiguous"] else ("PASS" if r["pass"] else "FAIL")
        print(f"{r['n']:>3} {r['business']:<17} {r['topic']:<42} {r['expected']:<10} {str(r.get('actual')):<10} "
              f"{str(r.get('validator')):<9} {str(r.get('rejection_reason') or r.get('error') or ''):<22} {tag}")
    req = [r for r in rows if not r["ambiguous"]]
    pos = [r for r in req if r["expected"] == RELATED]
    neg = [r for r in req if r["expected"] == UNRELATED]
    print(f"positives {sum(r['pass'] for r in pos)}/{len(pos)}  negatives {sum(r['pass'] for r in neg)}/{len(neg)}  "
          f"parsed {sum(bool(r.get('parsed')) for r in rows)}/{len(rows)}")
    return rows


def _required(rows):
    return [r for r in rows if not r["ambiguous"]]


def test_every_case_returned_parseable_structured_output(results):
    bad = [(r["n"], r.get("error")) for r in results if not r.get("parsed")]
    assert not bad, bad


def test_hard_cross_industry_negatives_are_all_unrelated(results):
    """Includes both production failures: marketing agency + Python, salon + Laravel."""
    misses = [(r["n"], r["business"], r["topic"], r.get("actual")) for r in results
              if r["n"] in HARD_NEGATIVE_NUMBERS and r.get("actual") != UNRELATED]
    assert not misses, misses


def test_every_negative_is_unrelated_and_rejected_as_unrelated_topic(results):
    misses = [(r["n"], r["topic"], r.get("actual"), r.get("rejection_reason")) for r in _required(results)
              if r["expected"] == UNRELATED and (r.get("actual") != UNRELATED or r.get("rejection_reason") != "unrelated_topic")]
    assert not misses, misses


def test_every_positive_stays_related(results):
    misses = [(r["n"], r["business"], r["topic"], r.get("actual")) for r in _required(results)
              if r["expected"] == RELATED and r.get("actual") != RELATED]
    assert not misses, misses
