"""An exception that carries an OpenAI-style error response.

Route code and dependencies (authentication, budgets) raise GatewayError when
a request must be turned away; the handler registered in main.py turns it into
the same `{"error": {...}}` body every other gateway error uses. Raising
instead of returning lets a FastAPI dependency stop a request before the route
function runs at all, which is how an unauthenticated request is rejected
before its body is even looked at.

Messages are always written by the gateway, never copied from a request,
Redis or the upstream: the project rule is that prompt text and API keys never
appear in error messages, logs or telemetry.
"""

from collections.abc import Mapping


class GatewayError(Exception):
    """A request the gateway refuses, with the status and body to send back.

    status_code: the HTTP status (401, 429, 503, ...).
    message: human-readable, written by the gateway.
    error_type / code: OpenAI's `type` and `code` fields. OpenAI client
        libraries map the status to an exception class (429 becomes
        RateLimitError) and expose these fields on it.
    headers: extra response headers, e.g. Retry-After on a 429.
    """

    def __init__(
        self,
        status_code: int,
        message: str,
        error_type: str,
        code: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.error_type = error_type
        self.code = code
        self.headers = dict(headers or {})
