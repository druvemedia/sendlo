"""GMB-AUTOFIX P3.6: the complete fix-kind registry the executor runs with.

`kinds.FIX_KINDS` defines DESCRIPTION; this module adds SERVICE_ITEMS to that same dict (so tests that patch
`kinds.FIX_KINDS` patch the executor's registry too). It lives apart from `kinds` because the services modules
import `kinds`, and `kinds` must not import them back.

SERVICE_ITEMS executes only with BOTH `GMB_FIX_ENABLED` and `GMB_SERVICES_FIX_ENABLED` on (`ServiceItemsFixKind
.enabled`); a kind whose flags are off is never claimed, reconciled or scheduled.
"""

from app.models.gmb_audit_fix import FIX_KIND_SERVICE_ITEMS
from app.services.fix.kinds import FIX_KINDS
from app.services.fix.service_kind import ServiceItemsFixKind

FIX_KINDS.setdefault(FIX_KIND_SERVICE_ITEMS, ServiceItemsFixKind())

__all__ = ["FIX_KINDS"]
