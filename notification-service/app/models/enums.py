"""Native Postgres enums for notification-service, following the exact
`values_callable=lambda enum: [e.value for e in enum]` pattern payment-service's
`app/models/enums.py` already established — the enum's Python member names
and DB values are kept identical (all-caps), no separate value string.
"""

from enum import Enum


class Channel(str, Enum):
    EMAIL = "EMAIL"
    PUSH = "PUSH"
    IN_APP = "IN_APP"
    SMS = "SMS"


class TemplateCategory(str, Enum):
    AUTHENTICATION = "AUTHENTICATION"
    ONBOARDING = "ONBOARDING"
    AUTOMATION = "AUTOMATION"
    BILLING = "BILLING"
    PRODUCT = "PRODUCT"
    SECURITY = "SECURITY"
    SYSTEM = "SYSTEM"


class PreferenceTier(str, Enum):
    MANDATORY = "MANDATORY"
    OPTIONAL = "OPTIONAL"
    MARKETING = "MARKETING"


class TemplateVersionStatus(str, Enum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"


class TriggerType(str, Enum):
    EVENT = "EVENT"
    SCHEDULED_CHECK = "SCHEDULED_CHECK"


class DeliveryStatus(str, Enum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    BOUNCED = "BOUNCED"
    SUPPRESSED = "SUPPRESSED"


class CampaignStatus(str, Enum):
    DRAFT = "DRAFT"
    SCHEDULED = "SCHEDULED"
    SENDING = "SENDING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class Platform(str, Enum):
    IOS = "IOS"
    ANDROID = "ANDROID"
    WEB = "WEB"
