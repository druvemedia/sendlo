"""Website notification groups (R1, inbox filters).

An in-app notification has no category of its own: its category is that of its notification key's IN_APP
template (`notification_templates.category`, one template per key and channel). The website shows four groups,
each a fixed set of template categories:

| Group      | Template categories          | Today, for example                                              |
|------------|------------------------------|-----------------------------------------------------------------|
| `activity` | PRODUCT, AUTOMATION          | reviews, Google Business posts and replies, automation failures |
| `billing`  | BILLING                      | payments, subscriptions, trial                                  |
| `security` | SECURITY, AUTHENTICATION     | account security alerts                                         |
| `account`  | SYSTEM, ONBOARDING           | Instagram and Google connections                                |

A notification whose template is gone (deleted by an administrator) has no group: it is listed with
`category: null` and is left out of any group filter. Every `TemplateCategory` member must be in
`TEMPLATE_CATEGORY_GROUPS` (a test checks), so a new category cannot silently fall out of the filters.
"""

from collections.abc import Iterable
from enum import Enum

from app.models.enums import TemplateCategory


class NotificationGroup(str, Enum):
    ACTIVITY = "activity"
    BILLING = "billing"
    SECURITY = "security"
    ACCOUNT = "account"


TEMPLATE_CATEGORY_GROUPS: dict[TemplateCategory, NotificationGroup] = {
    TemplateCategory.PRODUCT: NotificationGroup.ACTIVITY,
    TemplateCategory.AUTOMATION: NotificationGroup.ACTIVITY,
    TemplateCategory.BILLING: NotificationGroup.BILLING,
    TemplateCategory.SECURITY: NotificationGroup.SECURITY,
    TemplateCategory.AUTHENTICATION: NotificationGroup.SECURITY,
    TemplateCategory.SYSTEM: NotificationGroup.ACCOUNT,
    TemplateCategory.ONBOARDING: NotificationGroup.ACCOUNT,
}


def group_of(category: TemplateCategory | None) -> NotificationGroup | None:
    """The group a template category belongs to; `None` for a missing template (or an unmapped category)."""
    return TEMPLATE_CATEGORY_GROUPS.get(category) if category is not None else None


def template_categories_in(groups: Iterable[NotificationGroup]) -> frozenset[TemplateCategory]:
    """Every template category in any of `groups`."""
    wanted = set(groups)
    return frozenset(category for category, group in TEMPLATE_CATEGORY_GROUPS.items() if group in wanted)
