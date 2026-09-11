"""GAP-5: owner-facing niche/service catalog discovery response.

Distinct from `app/schemas/catalog.py` (the admin-service-proxied
bulk-*upsert* request shapes) — this is a read-only projection for the
owner console's niche picker. Only fields that exist on `Niche`/`Service`
and are safe for a business owner to see: no question-set/questionnaire
internals, no generation metadata, no other business's data (the catalog
itself has no business scoping — see module docstring on
`app/models/niche.py`).

`id`/`slug`/`name`/`description`/`position`/`is_active` are exactly the
columns `Niche` and `Service` have — nothing added, nothing renamed.
"""

import uuid

from pydantic import BaseModel


class CatalogServiceItem(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    description: str | None
    position: int
    is_active: bool


class CatalogNicheItem(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    is_active: bool
    services: list[CatalogServiceItem]


class CatalogResponse(BaseModel):
    niches: list[CatalogNicheItem]
