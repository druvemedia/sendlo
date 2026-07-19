"""HTTP header name constants shared by middleware and internal API clients.

Centralized so the correlation id header can't drift between the value the
logging middleware reads/writes and the value the internal service clients
send.
"""

REQUEST_ID_HEADER = "X-Request-ID"
META_SIGNATURE_HEADER = "X-Hub-Signature-256"
