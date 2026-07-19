"""Shared enums used across service configuration and domain logic."""

from enum import StrEnum


class Environment(StrEnum):
    """Deployment environment. Used by `BaseServiceSettings.environment`."""

    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"
    TEST = "test"
