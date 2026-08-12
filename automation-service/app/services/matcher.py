"""The matching engine: given a comment's text, finds the highest-priority
enabled automation on an Instagram account whose keyword/pattern actually
matches.

Loading and ordering is delegated to `AutomationRepository.list_enabled_for_account`
(already filters disabled/deleted rows and orders by priority DESC) — this
class's only job is per-row match evaluation, so "first matching automation
in that ordering" is exactly "highest-priority match".
"""

import asyncio
import multiprocessing
import queue
import re

from app.models.automation import Automation
from app.models.enums import MatchType
from app.repositories.automation_repository import AutomationRepository
from sendlo_shared.logging import get_logger
from sendlo_shared.validators import normalize_keyword

logger = get_logger("automation-service.matcher")

# Catastrophic backtracking runs entirely inside CPython's C-level `re`
# engine, which does NOT release the GIL while matching — a thread-based
# timeout (the first version of this code) cannot actually bound it: the
# polling loop checking the deadline needs the GIL too, and gets starved for
# the exact same duration as the runaway match, confirmed empirically (a
# catastrophic pattern froze the whole process, not just one thread). A
# separate OS *process* has its own GIL, so the event loop stays responsive,
# and — critically — a stuck process can actually be killed, unlike a
# thread. `InvalidRegex` validation at create/update time (see
# `AutomationService`) is the first line of defense; this is the second,
# and the only one that can enforce a hard wall-clock bound.
# Generous enough to absorb `multiprocessing`'s process-spawn overhead
# (Windows' "spawn" start method re-imports the interpreter per call and can
# easily take several hundred ms under load; Linux/Docker production uses
# "fork", comfortably under this with room to spare) while still bounding a
# catastrophic pattern to low single-digit seconds instead of indefinitely.
REGEX_MATCH_TIMEOUT_SECONDS = 1.5
_POLL_INTERVAL_SECONDS = 0.01


def _regex_worker(pattern_str: str, flags: int, text: str, result_queue: multiprocessing.Queue) -> None:
    try:
        result_queue.put(re.search(pattern_str, text, flags) is not None)
    except Exception:  # pragma: no cover - defensive; re.search on a pattern that already compiled shouldn't raise
        result_queue.put(False)


async def _safe_regex_search(pattern: re.Pattern, text: str) -> bool:
    result_queue: multiprocessing.Queue = multiprocessing.Queue()
    process = multiprocessing.Process(
        target=_regex_worker,
        args=(pattern.pattern, pattern.flags, text, result_queue),
        daemon=True,
    )
    process.start()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + REGEX_MATCH_TIMEOUT_SECONDS
    try:
        while process.is_alive():
            if loop.time() >= deadline:
                logger.warning(
                    "automation.regex_match_timeout",
                    extra={"pattern": pattern.pattern, "timeout_seconds": REGEX_MATCH_TIMEOUT_SECONDS},
                )
                process.terminate()
                process.join(timeout=1.0)
                if process.is_alive():
                    process.kill()
                    process.join()
                return False
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    finally:
        process.join(timeout=0)

    try:
        return result_queue.get_nowait()
    except queue.Empty:
        return False


async def _matches(automation: Automation, comment_text: str) -> bool:
    # Matches every valid comment unconditionally - deliberately checked
    # first and returns before any text is inspected at all (no
    # normalize_keyword, no casefolding, no regex, no tokenization). This is
    # the entire contract of ANY_COMMENT: existence of a comment event is
    # sufficient, the text itself is never compared against `keyword`.
    if automation.match_type == MatchType.ANY_COMMENT:
        return True

    if automation.match_type == MatchType.REGEX:
        try:
            pattern = re.compile(automation.keyword, re.IGNORECASE)
        except re.error:
            # Should be unreachable — `InvalidRegex` validation at
            # create/update time rejects patterns that don't compile — but
            # fail closed (no match) rather than raise mid-consume if data
            # somehow got in bad.
            logger.error("automation.regex_uncompilable_at_match_time", extra={"automation_id": str(automation.id)})
            return False
        return await _safe_regex_search(pattern, comment_text)

    normalized_comment = normalize_keyword(comment_text)
    keyword = automation.normalized_keyword

    if automation.match_type == MatchType.EXACT:
        return normalized_comment == keyword
    if automation.match_type == MatchType.CONTAINS:
        return keyword in normalized_comment
    if automation.match_type == MatchType.STARTS_WITH:
        return normalized_comment.startswith(keyword)
    if automation.match_type == MatchType.ENDS_WITH:
        return normalized_comment.endswith(keyword)

    raise AssertionError(f"Unhandled match_type: {automation.match_type}")  # exhaustive enum guard


class AutomationMatcher:
    """Finds the single best (highest-priority, first-matching) automation for a comment."""

    def __init__(self, automation_repo: AutomationRepository) -> None:
        self._automations = automation_repo

    async def find_match(self, *, instagram_account_id, comment_text: str, media_id: str) -> Automation | None:
        candidates = await self._automations.list_enabled_for_account(instagram_account_id, media_id=media_id)
        for automation in candidates:
            if await _matches(automation, comment_text):
                return automation
        return None
