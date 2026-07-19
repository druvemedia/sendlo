"""Sendlo shared library: common infrastructure code reused across all backend microservices.

This package intentionally contains no business logic. It only provides
cross-cutting infrastructure primitives (config, database, cache, messaging,
security, logging, response envelopes, exceptions) so each service stays
consistent without duplicating boilerplate.
"""

__version__ = "0.1.0"
