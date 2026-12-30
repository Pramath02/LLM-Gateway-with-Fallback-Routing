"""Errors, split by who sees them: the gateway's client, or the router."""

from dataclasses import dataclass, field
from enum import StrEnum


@dataclass
class GatewayError(Exception):
    """An error to return to the client, in OpenAI's error format."""

    status: int
    code: str
    message: str
    type: str = "invalid_request_error"
    headers: dict[str, str] = field(default_factory=dict[str, str])

    def __str__(self) -> str:
        return f"{self.status} {self.code}: {self.message}"

    def body(self) -> dict[str, object]:
        return {
            "error": {
                "message": self.message,
                "type": self.type,
                "param": None,
                "code": self.code,
            }
        }


class Failure(StrEnum):
    """Why an attempt failed. Routing depends on this, not on status codes."""

    UNAVAILABLE = "unavailable"
    OVERLOADED = "overloaded"
    TIMEOUT = "timeout"
    SATURATED = "saturated"
    RATE_LIMITED = "rate_limited"
    QUOTA = "quota"
    MISCONFIGURED = "misconfigured"
    UNSUPPORTED = "unsupported"
    CONTEXT_LENGTH = "context_length"
    INVALID_REQUEST = "invalid_request"

    @property
    def is_unhealthy(self) -> bool:
        """The provider itself is in trouble, so the breaker should know."""
        return self in {Failure.UNAVAILABLE, Failure.OVERLOADED, Failure.TIMEOUT}

    @property
    def allows_failover(self) -> bool:
        """Another target could plausibly succeed where this one did not."""
        return self is not Failure.INVALID_REQUEST

    @property
    def needs_operator(self) -> bool:
        return self in {Failure.QUOTA, Failure.MISCONFIGURED}


@dataclass
class ProviderError(Exception):
    failure: Failure
    message: str
    status: int | None = None
    retry_after_s: float | None = None

    def __str__(self) -> str:
        return f"{self.failure}: {self.message}"
