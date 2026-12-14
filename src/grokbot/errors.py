"""Exception hierarchy for the grokbot trading system.

Every error raised by the system derives from :class:`GrokBotError` so that
callers can distinguish "expected, handled" failures from genuine bugs.
"""
from __future__ import annotations


class GrokBotError(Exception):
    """Base class for all errors raised by grokbot."""


class ConfigError(GrokBotError):
    """Configuration is missing, malformed, or internally inconsistent."""


class TransportError(GrokBotError):
    """Network-level failure while talking to a remote endpoint."""


class RateLimitError(TransportError):
    """HTTP 429 - the API asked us to slow down."""


class TimeoutError_(TransportError):
    """Request exceeded its deadline."""


class ApiError(GrokBotError):
    """The API answered, but with an error payload."""

    def __init__(self, message: str, *, status_code: int | None = None, payload: object = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class CircuitOpenError(TransportError):
    """The circuit breaker is open; calls are rejected without hitting the network."""


class AuthError(GrokBotError):
    """Missing/invalid credentials or an unauthenticated call to a private endpoint."""


class OrderRejectedError(GrokBotError):
    """The exchange rejected an order."""


class OrderNotFoundError(GrokBotError):
    """The referenced order does not exist (already filled/cancelled/unknown)."""


class RiskViolation(GrokBotError):
    """A risk control blocked an action.

    Attributes:
        rule: identifier of the rule that fired, e.g. ``max_position_exposure``.
    """

    def __init__(self, rule: str, message: str, *, context: dict | None = None):
        super().__init__(f"[{rule}] {message}")
        self.rule = rule
        self.context = context or {}


class StaleDataError(RiskViolation):
    """Market data is too old to trade on."""

    def __init__(self, message: str, *, age_seconds: float | None = None):
        super().__init__("stale_market_data", message, context={"age_seconds": age_seconds})
        self.age_seconds = age_seconds


class ExecutionError(GrokBotError):
    """Order submission failed in a way the engine could not recover from."""


class AuditDatabaseBusy(GrokBotError):
    """The audit database is in use by another process."""


#: Prefix of the placeholder reason that is written when the decision layer
#: gives up waiting for the model.  It says *that* the call was abandoned,
#: not *why*: a more specific reason may always replace it.
DECISION_TIMEOUT_REASON_PREFIX = "decision timeout after "

#: Prefix of the generic reason used when an abandoned model call failed with
#: an exception.  It is vaguer than a reason that names the failure, so it
#: never replaces one.
LATE_FAILURE_REASON_PREFIX = "late model call failed: "


def decision_timeout_reason(timeout_s: float) -> str:
    """Return the placeholder reason of an abandoned model call."""
    return (
        f"{DECISION_TIMEOUT_REASON_PREFIX}{timeout_s:.0f}s"
        " (the model call kept running in the background)"
    )


def merge_reason(stored: str, new: str) -> str:
    """Return the reason that carries more information.

    The stored reason is what is already known, the new one what a later
    correction learned.  A placeholder (we stopped waiting) always yields to
    a specific reason (the call failed with X); a specific reason is never
    replaced by a vaguer one; otherwise the longer reason wins.

    Args:
        stored: The reason that is already recorded (may be empty).
        new: The reason that was learned later (may be empty).

    Returns:
        The reason to store.
    """
    stored = (stored or "").strip()
    new = (new or "").strip()
    if not new:
        return stored
    if not stored:
        return new
    stored_is_placeholder = stored.startswith(DECISION_TIMEOUT_REASON_PREFIX)
    new_is_placeholder = new.startswith(DECISION_TIMEOUT_REASON_PREFIX)
    if stored_is_placeholder and not new_is_placeholder:
        return new
    if new_is_placeholder and not stored_is_placeholder:
        return stored
    if new.startswith(LATE_FAILURE_REASON_PREFIX) and not stored_is_placeholder:
        return stored
    return new if len(new) > len(stored) else stored


__all__ = [
    "GrokBotError",
    "ConfigError",
    "TransportError",
    "RateLimitError",
    "TimeoutError_",
    "ApiError",
    "CircuitOpenError",
    "AuthError",
    "OrderRejectedError",
    "OrderNotFoundError",
    "RiskViolation",
    "StaleDataError",
    "ExecutionError",
    "AuditDatabaseBusy",
    "DECISION_TIMEOUT_REASON_PREFIX",
    "LATE_FAILURE_REASON_PREFIX",
    "decision_timeout_reason",
    "merge_reason",
]
