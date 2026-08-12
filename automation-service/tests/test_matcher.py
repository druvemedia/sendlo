"""Tests for `AutomationMatcher` against the real (migrated) `automation`
schema — matching logic reads real `Automation` rows via the real repository,
not hand-built in-memory objects, so the priority ordering (delegated to
`AutomationRepository.list_enabled_for_account`) is exercised for real.
"""

import time
import uuid

import pytest

from app.models.enums import MatchType, MediaScope
from app.repositories.automation_repository import AutomationRepository
from app.services.matcher import REGEX_MATCH_TIMEOUT_SECONDS, AutomationMatcher
from sendlo_shared.validators import normalize_keyword

pytestmark = pytest.mark.asyncio

# Every existing test predates media-scoping and doesn't care which media a
# comment landed on; ALL_MEDIA automations match regardless, so any fixed
# placeholder media_id exercises the same "unscoped" behavior as before.
_ANY_MEDIA_ID = "media-unrelated"


async def _create(
    repo, *, instagram_account_id, keyword, match_type, priority=0, instagram_media_id=None
):
    media_scope = MediaScope.SPECIFIC_MEDIA if instagram_media_id else MediaScope.ALL_MEDIA
    return await repo.create(
        user_id=uuid.uuid4(),
        instagram_account_id=instagram_account_id,
        keyword=keyword,
        normalized_keyword=normalize_keyword(keyword) if match_type != MatchType.REGEX else keyword.lower(),
        message_template="hi",
        match_type=match_type,
        priority=priority,
        instagram_media_id=instagram_media_id,
        media_scope=media_scope,
    )


async def test_exact_match(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="link", match_type=MatchType.EXACT)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="link")) is not None
    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="link please")) is None


async def test_contains_match(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="link", match_type=MatchType.CONTAINS)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="send me the LINK pls")) is not None
    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="nice post")) is None


async def test_starts_with_match(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="guide", match_type=MatchType.STARTS_WITH)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="guide please!")) is not None
    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="send guide")) is None


async def test_ends_with_match(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="please", match_type=MatchType.ENDS_WITH)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="send it please")) is not None
    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="please send it")) is None


async def test_regex_match(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword=r"^\d{3}-\d{3}$", match_type=MatchType.REGEX)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="123-456")) is not None
    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="abc-def")) is None


async def test_regex_case_insensitive(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword=r"HELLO", match_type=MatchType.REGEX)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="hello world")) is not None


async def test_highest_priority_wins(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    # Both could match "gui" is a substring of "guide" -- but only the
    # higher-priority one should actually be returned.
    await _create(repo, instagram_account_id=account_id, keyword="gui", match_type=MatchType.CONTAINS, priority=20)
    high_priority = await _create(
        repo, instagram_account_id=account_id, keyword="guide", match_type=MatchType.CONTAINS, priority=100
    )
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="send me the guide")
    assert result.id == high_priority.id


async def test_disabled_automation_is_never_matched(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    automation = await _create(repo, instagram_account_id=account_id, keyword="link", match_type=MatchType.CONTAINS)
    automation.enabled = False
    await db_session.flush()
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="link")) is None


async def test_soft_deleted_automation_is_never_matched(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    automation = await _create(repo, instagram_account_id=account_id, keyword="link", match_type=MatchType.CONTAINS)
    await repo.soft_delete(automation)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="link")) is None


async def test_catastrophic_regex_does_not_hang(db_session):
    """A classically catastrophic-backtracking pattern must time out quickly
    rather than block the matcher indefinitely.
    """
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    # (a+)+$ against a long run of 'a's with no trailing match is the
    # textbook ReDoS example for backtracking engines.
    await _create(repo, instagram_account_id=account_id, keyword=r"(a+)+$", match_type=MatchType.REGEX)
    matcher = AutomationMatcher(repo)

    evil_input = "a" * 35 + "!"
    start = time.perf_counter()
    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text=evil_input)
    elapsed = time.perf_counter() - start

    assert result is None  # timed out -> treated as no match
    assert elapsed < REGEX_MATCH_TIMEOUT_SECONDS + 1.0  # bounded, not hung


async def test_specific_media_automation_only_matches_its_own_media(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(
        repo,
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        instagram_media_id="media-A",
    )
    matcher = AutomationMatcher(repo)

    assert (
        await matcher.find_match(instagram_account_id=account_id, media_id="media-A", comment_text="send guide")
    ) is not None
    # Same keyword, different media -- the SPECIFIC_MEDIA row must not fire.
    assert (
        await matcher.find_match(instagram_account_id=account_id, media_id="media-B", comment_text="send guide")
    ) is None


async def test_all_media_automation_matches_every_media(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="guide", match_type=MatchType.CONTAINS)
    matcher = AutomationMatcher(repo)

    assert (
        await matcher.find_match(instagram_account_id=account_id, media_id="media-A", comment_text="send guide")
    ) is not None
    assert (
        await matcher.find_match(instagram_account_id=account_id, media_id="media-B", comment_text="send guide")
    ) is not None


async def test_specific_media_wins_by_priority_over_all_media(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="guide", match_type=MatchType.CONTAINS, priority=0)
    specific = await _create(
        repo,
        instagram_account_id=account_id,
        keyword="guide",
        match_type=MatchType.CONTAINS,
        instagram_media_id="media-A",
        priority=100,
    )
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id="media-A", comment_text="send guide")
    assert result.id == specific.id


# ----------------------------------------------------------------------
# ANY_COMMENT — matches every valid comment unconditionally, never
# inspects keyword/comment_text at all (see matcher.py::_matches).
# ----------------------------------------------------------------------


async def test_any_comment_matches_plain_text(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT)
    matcher = AutomationMatcher(repo)

    for text in ("hello", "price?", "interested", "send me the link", "asdfgh"):
        result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text=text)
        assert result is not None, f"expected a match for {text!r}"


async def test_any_comment_matches_emoji_only(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT)
    matcher = AutomationMatcher(repo)

    for text in ("🔥", "😍😍", "😂", "👍", "❤️"):
        result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text=text)
        assert result is not None, f"expected a match for {text!r}"


async def test_any_comment_matches_mixed_text_and_emoji(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT)
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="hello 🔥")
    assert result is not None


async def test_any_comment_matches_punctuation_only(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT)
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="!!!")
    assert result is not None


async def test_any_comment_matches_empty_string(db_session):
    """Existence of a valid comment event is sufficient - ANY_COMMENT never
    inspects the text, so even an empty string (Meta shouldn't realistically
    send this, but the pipeline defensively falls back to "" for a missing
    field) matches."""
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT)
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="")
    assert result is not None


async def test_any_comment_respects_all_media_scope(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT)
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id="media-A", comment_text="🔥")) is not None
    assert (await matcher.find_match(instagram_account_id=account_id, media_id="media-B", comment_text="🔥")) is not None


async def test_any_comment_respects_specific_media_scope(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(
        repo,
        instagram_account_id=account_id,
        keyword="Any comment",
        match_type=MatchType.ANY_COMMENT,
        instagram_media_id="media-A",
    )
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id="media-A", comment_text="🔥")) is not None
    # Scoped to media-A only - a comment on a different media must not match.
    assert (await matcher.find_match(instagram_account_id=account_id, media_id="media-B", comment_text="🔥")) is None


async def test_any_comment_respects_priority_ordering_keyword_wins(db_session):
    """Automation A: keyword="price", priority=10. Automation B: ANY_COMMENT,
    priority=0. Comment "price" -> A wins (higher priority evaluated first)."""
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    keyword_automation = await _create(
        repo, instagram_account_id=account_id, keyword="price", match_type=MatchType.CONTAINS, priority=10
    )
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT, priority=0)
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="price")
    assert result.id == keyword_automation.id


async def test_any_comment_respects_priority_ordering_any_comment_wins(db_session):
    """Automation A: keyword="price", priority=0. Automation B: ANY_COMMENT,
    priority=10. Comment "price" -> B wins (evaluated first, matches everything)."""
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    await _create(repo, instagram_account_id=account_id, keyword="price", match_type=MatchType.CONTAINS, priority=0)
    any_comment_automation = await _create(
        repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT, priority=10
    )
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="price")
    assert result.id == any_comment_automation.id


async def test_disabled_any_comment_automation_is_never_matched(db_session):
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    automation = await _create(
        repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT
    )
    automation.enabled = False
    await db_session.flush()
    matcher = AutomationMatcher(repo)

    assert (await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="hello")) is None


async def test_any_comment_does_not_affect_existing_five_match_types(db_session):
    """Regression: an ANY_COMMENT automation coexisting on the same account
    must not change how the other five match types evaluate when the
    keyword automation is the higher-priority (winning) candidate."""
    repo = AutomationRepository(db_session)
    account_id = uuid.uuid4()
    exact = await _create(repo, instagram_account_id=account_id, keyword="link", match_type=MatchType.EXACT, priority=10)
    await _create(repo, instagram_account_id=account_id, keyword="Any comment", match_type=MatchType.ANY_COMMENT, priority=0)
    matcher = AutomationMatcher(repo)

    result = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="link")
    assert result.id == exact.id
    # A non-matching-for-EXACT comment still falls through to ANY_COMMENT,
    # not treated as "no match" — proves EXACT's own evaluation is untouched.
    fallback = await matcher.find_match(instagram_account_id=account_id, media_id=_ANY_MEDIA_ID, comment_text="link please")
    assert fallback is not None
    assert fallback.match_type == MatchType.ANY_COMMENT
