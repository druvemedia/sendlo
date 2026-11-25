"""GMB-AUTOFIX P3.1: interpreting Google's services read (`GoogleBusinessProfileClient.get_location_services`).

Read side only. The read-modify-write merge, the list fingerprint and the validator are P3.2 / P3.3.

Guarantees this module gives the rest of P3:

- `items` is Google's `serviceItems` exactly as returned: same order, every field kept (prices, descriptions and
  any field Sendlo does not know), deep-copied so later code cannot mutate the raw answer. Nothing is normalised
  here — preserving existing services means sending back precisely what Google sent.
- An absent `serviceItems` key is an empty list (Google omits empty repeated fields); anything that is present but
  not a list of objects is a malformed read, and nothing may be written on it.
- Editability comes only from `metadata.canModifyServiceList`. True -> EDITABLE; False -> NOT_EDITABLE (Google
  says this listing's services can't be changed: no proposal, no write); missing or not a boolean -> UNKNOWN,
  which callers must treat as "do not write" (fail closed), never as editable.
"""

from __future__ import annotations

import copy
import enum
from dataclasses import dataclass
from typing import Any

from app.services.fix.kinds import MalformedRead


class Editability(enum.Enum):
    EDITABLE = "EDITABLE"
    NOT_EDITABLE = "NOT_EDITABLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ServicesReadState:
    items: tuple[dict, ...]
    editability: Editability
    pending: bool  # metadata.hasPendingEdits
    language_code: str | None
    primary_category: str | None  # stable id, e.g. "categories/gcid:plumber"
    additional_categories: tuple[str, ...]

    @property
    def category_names(self) -> tuple[str, ...]:
        """Primary first, then additional — the categories a free-form item may be filed under."""
        return ((self.primary_category,) if self.primary_category else ()) + self.additional_categories


def _category_name(value: Any) -> str | None:
    if isinstance(value, dict) and isinstance(value.get("name"), str) and value["name"]:
        return value["name"]
    return None


def read_state(raw: Any) -> ServicesReadState:
    """Interprets one `get_location_services` answer. Raises `MalformedRead` for anything that is not a
    recognisable location with a well-formed (or absent) services list."""
    if not isinstance(raw, dict) or not raw.get("name"):
        raise MalformedRead
    items_raw = raw.get("serviceItems", [])
    if items_raw is None:
        items_raw = []
    if not isinstance(items_raw, list) or not all(isinstance(i, dict) for i in items_raw):
        raise MalformedRead

    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise MalformedRead
    flag = metadata.get("canModifyServiceList")
    editability = (Editability.EDITABLE if flag is True
                   else Editability.NOT_EDITABLE if flag is False
                   else Editability.UNKNOWN)

    categories = raw.get("categories") or {}
    if not isinstance(categories, dict):
        raise MalformedRead
    additional = categories.get("additionalCategories") or []
    if not isinstance(additional, list):
        raise MalformedRead

    language = raw.get("languageCode")
    return ServicesReadState(
        items=tuple(copy.deepcopy(items_raw)),
        editability=editability,
        pending=bool(metadata.get("hasPendingEdits")),
        language_code=language if isinstance(language, str) and language else None,
        primary_category=_category_name(categories.get("primaryCategory")),
        additional_categories=tuple(n for n in (_category_name(c) for c in additional) if n),
    )
