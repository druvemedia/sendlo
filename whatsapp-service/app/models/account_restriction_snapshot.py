"""Sendlo V1.1 (final audit §5.7.8): this service's durable copy of the
authoritative restricted-user snapshot read from auth-service. Owned by
`sendlo_shared.account_restrictions`; one row (`id = 1`). Never edit by hand.
"""

from app.models.base import Base
from sendlo_shared.account_restrictions import restriction_snapshot_table

account_restriction_snapshot = restriction_snapshot_table(Base.metadata)
