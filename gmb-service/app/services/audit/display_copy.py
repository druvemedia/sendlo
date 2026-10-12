"""GMB-AUDIT-UX-2.1: approved plain-English display copy for the audit report (PDF side).

Presentation only. The API, the stored audit rows and the AI input keep the catalogue text; this layer is
applied when a report is drawn, so older audits get the same wording. A check id with no entry (a newer
check, or a finding without a `check_id`) falls back to the stored text — never to invented wording.

`display_copy.json` is byte-identical with the frontend's `src/lib/gmb-audit-copy.json`; both test suites pin
its SHA-256 so the web report, phone layout and PDF can't drift apart.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache

COPY_PATH = os.path.join(os.path.dirname(__file__), "display_copy.json")
_SEE_REF = re.compile(r"\(see ([A-Z]{3}_\d{3})\)")


@lru_cache(maxsize=1)
def copy() -> dict:
    with open(COPY_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def text(key: str, **values) -> str:
    out = copy()["text"][key]
    return out.format(**values) if values else out


def check(check_id: str | None) -> dict | None:
    return copy()["checks"].get(check_id or "")


def title(finding: dict) -> str:
    c = check(finding.get("check_id"))
    return c["title"] if c else (finding.get("title") or "")


def next_step(finding: dict) -> tuple[str, str]:
    """`(text, "action" | "tip")`; unknown checks keep their stored recommendation as an action."""
    c = check(finding.get("check_id"))
    if c:
        return c["next_step"], c["next_step_kind"]
    return finding.get("recommendation") or "", "action"


def about(finding: dict) -> tuple[str, str] | None:
    """`(text, "why" | "what")` — "why" only where the catalogue text already gives a reason."""
    c = check(finding.get("check_id"))
    return (c["about"], c["about_kind"]) if c else None


def outcome_label(outcome: str | None) -> str:
    o = copy()["outcomes"].get(outcome or "")
    return o["label"] if o else (outcome or "")


def outcome_legend(outcome: str) -> str:
    return copy()["outcomes"][outcome]["legend"]


def outcome_count(outcome: str, n: int) -> str:
    """`"8 need fixing"`, `"1 needs fixing"`."""
    o = copy()["outcomes"][outcome]
    return f"{n} {o['one'] if n == 1 else o['other']}"


def priority(severity: str | None) -> str:
    return copy()["priorities"].get(severity or "", severity or "")


def band(key: str | None) -> tuple[str, str]:
    b = copy()["bands"].get(key or "")
    return (b["label"], b["meaning"]) if b else (key or "", "")


def area(key: str | None, fallback: str | None = None) -> tuple[str, str]:
    a = copy()["areas"].get(key or "")
    return (a["name"], a["description"]) if a else (fallback or key or "", "")


def source(key: str) -> str:
    return copy()["sources"].get(key, key)


def source_from_label(label: str) -> str:
    """A finding's `source` entries are the engine's English labels; map them back to plain names."""
    key = copy()["source_names"].get(label)
    return source(key) if key else label


def source_state(state: str | None) -> str:
    return copy()["source_states"].get(state or "", state or "")


def source_reason(reason: str | None) -> str:
    return copy()["source_reasons"].get(reason or "", "")


def sendlo_action(action: dict | None) -> str:
    if not action:
        return ""
    return copy()["sendlo_actions"].get(action.get("key") or "", action.get("label") or "")


def plain_refs(detail: str | None) -> str | None:
    """`(see PHO_001)` in an evidence line keeps the check id and adds that check's plain title, so the
    reference stays traceable and readable. The stored line itself is never changed."""
    if not detail:
        return detail

    def sub(m: re.Match) -> str:
        c = check(m.group(1))
        return f"(see “{c['title']}”, {m.group(1)})" if c else m.group(0)

    return _SEE_REF.sub(sub, detail)
