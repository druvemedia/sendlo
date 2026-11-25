"""GMB-AUTOFIX P3.2: the services read-modify-write — full-list fingerprint, merge, and the pre-write check.

Google's `locations.patch` with `updateMask=serviceItems` is treated as REPLACING THE WHOLE LIST (Google's reference
does not say otherwise). So the only safe body is: the complete current list exactly as Google returned it, plus the
owner-approved change — and only when that current list is the very one the owner reviewed. This module is pure
(no I/O except `read_and_prepare`, which only READS) and is the single place the write body is built.

Owner decisions (2026-11-25) this enforces:
- add services only; fill a description only where an existing service has none;
- never delete, rename, reprice, reorder or overwrite anything already on Google — every existing item is sent back
  byte-for-byte equivalent (prices, descriptions, categories, fields Sendlo doesn't know);
- custom (free-form) service names come only from the owner, filed under one of the location's own categories;
- at most `MAX_NEW_SERVICES` additions per fix, enforced here (server-side);
- malformed input is rejected, never silently repaired or dropped; an empty result is never produced.

Fingerprint: SHA-256 over a versioned prefix + canonical JSON of the COMPLETE list (list order kept, object keys
sorted, no whitespace, non-ASCII kept, NaN/Infinity refused). Every field of every item is included, so two lists
that would produce different replacement payloads always differ, and a reorder changes it too.

Pre-write check (`prepare_write`), in order, refusing with a `WriteRefused` that never leads to a Google write:
  1. the fresh read can't be interpreted          -> UNREADABLE          (retry later; no attempt consumed)
  2. `canModifyServiceList` is not reported true  -> EDITABILITY_UNKNOWN (retry later; no attempt consumed)
                                                     or NOT_EDITABLE     (terminal)
  3. the fresh list's fingerprint differs from the one the owner approved
                                                  -> LIST_CHANGED        (terminal: a fresh proposal is required;
                                                                          the stale approval is never merged)
  4. the change can't be merged cleanly           -> MERGE_REJECTED      (terminal)
How each refusal maps onto fix statuses is wired in P3.6 (the worker); nothing here changes the worker.
"""

from __future__ import annotations

import copy
import enum
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.services.fix.kinds import MalformedRead
from app.services.fix.service_items import Editability, ServicesReadState, read_state

#: Owner decision 3: at most this many NEW services in one fix.
MAX_NEW_SERVICES = 10

_FINGERPRINT_PREFIX = b"sendlo-gmb-service-items:v1:"
_STRUCTURED, _FREE_FORM = "structuredServiceItem", "freeFormServiceItem"


# =========================================================================================== fingerprint
def services_fingerprint(items) -> str:
    """Deterministic SHA-256 (64 hex chars) of the complete services list. Raises `MalformedRead` for a value that
    is not a list of JSON objects or that has no exact JSON form (NaN, Infinity, non-JSON types)."""
    if not isinstance(items, (list, tuple)) or not all(isinstance(i, dict) for i in items):
        raise MalformedRead
    try:
        canonical = json.dumps(list(items), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                               allow_nan=False)
    except (TypeError, ValueError):
        raise MalformedRead from None
    return hashlib.sha256(_FINGERPRINT_PREFIX + canonical.encode("utf-8")).hexdigest()


# =========================================================================================== the change
@dataclass(frozen=True)
class NewCatalogueService:
    """A structured service from Google's catalogue for the location's categories, confirmed by the owner."""

    service_type_id: str
    description: str | None = None


@dataclass(frozen=True)
class NewCustomService:
    """A free-form service the OWNER named, filed under a category the owner selected (one of the location's)."""

    category: str
    display_name: str
    description: str | None = None
    language_code: str | None = None


@dataclass(frozen=True)
class DescriptionFill:
    """A description for the existing service at `index` (position in the fingerprinted list), which has none."""

    index: int
    description: str


@dataclass(frozen=True)
class ServicesChange:
    additions: tuple[NewCatalogueService | NewCustomService, ...] = ()
    fills: tuple[DescriptionFill, ...] = ()


class MergeRejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# =========================================================================================== merge
def _text(value: Any, code: str) -> str:
    """A non-empty string kept exactly as given: surrounding whitespace is rejected, never trimmed silently."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise MergeRejected(code)
    return value


def _description_of(item: dict) -> tuple[str, Any] | None:
    """(kind, current description) for a recognised item; None for an item Sendlo can't interpret (kept as is)."""
    structured, free_form = item.get(_STRUCTURED), item.get(_FREE_FORM)
    if isinstance(structured, dict) and free_form is None:
        return _STRUCTURED, structured.get("description")
    if isinstance(free_form, dict) and structured is None:
        label = free_form.get("label")
        return _FREE_FORM, label.get("description") if isinstance(label, dict) else None
    return None


def _has_description(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _norm_name(name: str) -> str:
    return " ".join(name.split()).casefold()


def _existing_keys(items: tuple[dict, ...]) -> tuple[set[str], set[str]]:
    type_ids, custom_names = set(), set()
    for item in items:
        structured, free_form = item.get(_STRUCTURED), item.get(_FREE_FORM)
        if isinstance(structured, dict) and isinstance(structured.get("serviceTypeId"), str):
            type_ids.add(structured["serviceTypeId"])
        if isinstance(free_form, dict) and isinstance(free_form.get("label"), dict):
            name = free_form["label"].get("displayName")
            if isinstance(name, str):
                custom_names.add(_norm_name(name))
    return type_ids, custom_names


def _build_addition(addition, state: ServicesReadState) -> dict:
    if isinstance(addition, NewCatalogueService):
        body = {"serviceTypeId": _text(addition.service_type_id, "addition_service_type_invalid")}
        if addition.description is not None:
            body["description"] = _text(addition.description, "addition_description_invalid")
        return {_STRUCTURED: body}
    if isinstance(addition, NewCustomService):
        category = _text(addition.category, "addition_category_invalid")
        if category not in state.category_names:
            raise MergeRejected("addition_category_not_on_location")
        label = {"displayName": _text(addition.display_name, "addition_name_invalid")}
        if addition.description is not None:
            label["description"] = _text(addition.description, "addition_description_invalid")
        language = addition.language_code if addition.language_code is not None else state.language_code
        if language is not None:
            label["languageCode"] = _text(language, "addition_language_invalid")
        return {_FREE_FORM: {"category": category, "label": label}}
    raise MergeRejected("addition_type_invalid")


def merge(state: ServicesReadState, change: ServicesChange) -> list[dict]:
    """The complete list to send: every existing item unchanged and in place (except a description written where
    there was none), then the additions, in the order given. Never mutates `state` or `change`."""
    if not isinstance(change, ServicesChange):
        raise MergeRejected("change_invalid")
    additions, fills = tuple(change.additions), tuple(change.fills)
    if not additions and not fills:
        raise MergeRejected("change_empty")
    if len(additions) > MAX_NEW_SERVICES:
        raise MergeRejected("too_many_additions")

    base = [copy.deepcopy(item) for item in state.items]
    result = [copy.deepcopy(item) for item in base]

    seen_indexes: set[int] = set()
    for fill in fills:
        if not isinstance(fill, DescriptionFill) or type(fill.index) is not int:
            raise MergeRejected("fill_invalid")
        if not 0 <= fill.index < len(result) or fill.index in seen_indexes:
            raise MergeRejected("fill_index_invalid")
        seen_indexes.add(fill.index)
        text = _text(fill.description, "fill_description_invalid")
        described = _description_of(result[fill.index])
        if described is None:
            raise MergeRejected("fill_target_unrecognised")
        kind, current = described
        if _has_description(current):
            raise MergeRejected("fill_target_already_described")  # never overwrite an existing description
        if kind == _STRUCTURED:
            result[fill.index][_STRUCTURED]["description"] = text
        else:
            label = result[fill.index][_FREE_FORM].get("label")
            if not isinstance(label, dict):
                raise MergeRejected("fill_target_unrecognised")  # no label: no name to describe
            label["description"] = text

    type_ids, custom_names = _existing_keys(state.items)
    for addition in additions:
        item = _build_addition(addition, state)
        if _STRUCTURED in item:
            key = item[_STRUCTURED]["serviceTypeId"]
            if key in type_ids:
                raise MergeRejected("addition_duplicate")  # Google would de-duplicate it away
            type_ids.add(key)
        else:
            key = _norm_name(item[_FREE_FORM]["label"]["displayName"])
            if key in custom_names:
                raise MergeRejected("addition_duplicate")
            custom_names.add(key)
        result.append(item)

    _verify(base, result, fills, len(additions))
    return result


def _verify(base: list[dict], result: list[dict], fills: tuple[DescriptionFill, ...], added: int) -> None:
    """Independent re-check of the merge's own output: nothing existing removed, reordered or altered beyond the
    approved description fills; exactly the approved number appended; never empty."""
    if not result or len(result) != len(base) + added:
        raise MergeRejected("merge_invariant")
    filled = {f.index: f.description for f in fills}
    for i, original in enumerate(base):
        expected = copy.deepcopy(original)
        if i in filled:
            if _STRUCTURED in expected:
                expected[_STRUCTURED]["description"] = filled[i]
            else:
                expected[_FREE_FORM]["label"]["description"] = filled[i]
        if services_fingerprint([result[i]]) != services_fingerprint([expected]):
            raise MergeRejected("merge_invariant")


# =========================================================================================== pre-write check
class Refusal(enum.Enum):
    UNREADABLE = "services_unreadable"
    EDITABILITY_UNKNOWN = "service_list_editability_unknown"
    NOT_EDITABLE = "service_list_not_editable"
    LIST_CHANGED = "service_list_changed"
    MERGE_REJECTED = "services_merge_rejected"


#: Refusals that are final for this fix. LIST_CHANGED additionally means "the owner must review a fresh proposal".
TERMINAL_REFUSALS = frozenset({Refusal.NOT_EDITABLE, Refusal.LIST_CHANGED, Refusal.MERGE_REJECTED})


class WriteRefused(Exception):
    """The services write must not happen. No refusal ever consumes an execution attempt: either the fix is
    finished (terminal) or it is retried later because nothing could be established (UNREADABLE / UNKNOWN)."""

    def __init__(self, reason: Refusal, detail: str | None = None) -> None:
        super().__init__(reason.value if detail is None else f"{reason.value}:{detail}")
        self.reason, self.detail = reason, detail
        self.terminal = reason in TERMINAL_REFUSALS
        self.needs_new_proposal = reason is Refusal.LIST_CHANGED
        self.consume_attempt = False


@dataclass(frozen=True)
class ServicesBaseline:
    """An interpreted, editable services list and its fingerprint — what a proposal is built on and approved
    against."""

    state: ServicesReadState
    fingerprint: str


@dataclass(frozen=True)
class PreparedWrite:
    items: list[dict]  # the complete body for `patch_location_service_items`
    before_fingerprint: str  # == the fingerprint the owner approved
    after_fingerprint: str  # what a successful write should read back as (P3.6 read-back)


def baseline(raw: Any) -> ServicesBaseline:
    """Interprets a services read for proposing or writing. Refuses an unreadable or non-editable list."""
    try:
        state = read_state(raw)
        fingerprint = services_fingerprint(state.items)
    except MalformedRead:
        raise WriteRefused(Refusal.UNREADABLE) from None
    if state.editability is Editability.NOT_EDITABLE:
        raise WriteRefused(Refusal.NOT_EDITABLE)
    if state.editability is not Editability.EDITABLE:
        raise WriteRefused(Refusal.EDITABILITY_UNKNOWN)
    return ServicesBaseline(state=state, fingerprint=fingerprint)


def prepare_write(raw: Any, *, expected_fingerprint: str, change: ServicesChange) -> PreparedWrite:
    """From a FRESH read taken immediately before writing: the complete list to send, or `WriteRefused`."""
    current = baseline(raw)
    if not isinstance(expected_fingerprint, str) or current.fingerprint != expected_fingerprint:
        # Google's list is no longer the one the owner approved (an edit on Google, another tool, Google itself):
        # never merge an approval into a list the owner hasn't seen.
        raise WriteRefused(Refusal.LIST_CHANGED)
    try:
        items = merge(current.state, change)
    except MergeRejected as rejected:
        raise WriteRefused(Refusal.MERGE_REJECTED, rejected.code) from None
    return PreparedWrite(items=items, before_fingerprint=current.fingerprint,
                         after_fingerprint=services_fingerprint(items))


class Readback(enum.Enum):
    VERIFIED = "verified"  # Google shows exactly: every original item unchanged and in place + the approved change
    UNCHANGED = "unchanged"  # Google shows exactly the original list (nothing applied, or not yet)
    MISMATCH = "mismatch"  # anything else — never reported as success


def verify_readback(before_items, change: ServicesChange, readback: ServicesReadState) -> Readback:
    """P3.6 read-back policy (owner decision C: false failure acceptable, false success never).

    STRICT: the read-back is VERIFIED only if its full-list fingerprint equals that of the expected list — the
    original items (exactly as Google sent them, in their order, every field including prices, descriptions and
    unknown fields) with the approved description fills and the approved additions appended, built by `merge`.
    There is deliberately NO normalisation tolerance: if Google re-orders, de-duplicates, rewrites, adds or drops
    anything — including its documented automatic removal of duplicated service items — the outcome is MISMATCH.
    UNCHANGED means byte-equivalent to the original list. `readback` supplies the categories and language needed
    to rebuild the expected list (a custom addition whose category Google no longer lists cannot be verified)."""
    try:
        observed = services_fingerprint(readback.items)
        if observed == services_fingerprint(list(before_items)):
            return Readback.UNCHANGED
        expected = merge(ServicesReadState(items=tuple(copy.deepcopy(list(before_items))),
                                           editability=Editability.EDITABLE, pending=False,
                                           language_code=readback.language_code,
                                           primary_category=readback.primary_category,
                                           additional_categories=readback.additional_categories), change)
    except (MalformedRead, MergeRejected):
        return Readback.MISMATCH
    return Readback.VERIFIED if observed == services_fingerprint(expected) else Readback.MISMATCH


async def read_and_prepare(google, *, access_token: str, location_resource: str, expected_fingerprint: str,
                           change: ServicesChange) -> PreparedWrite:
    """The fresh read + `prepare_write`. READS only: writing (dry run, then real) is the caller's next step and
    happens only with the returned `PreparedWrite`. Google errors on the read propagate unchanged for the caller's
    existing classification."""
    raw = await google.get_location_services(access_token=access_token, location_resource=location_resource)
    return prepare_write(raw, expected_fingerprint=expected_fingerprint, change=change)
