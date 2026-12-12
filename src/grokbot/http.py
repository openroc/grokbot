"""Resilient HTTP transport.

Wraps :class:`requests.Session` with the guarantees the trading system needs:

* token-bucket rate limiting,
* exponential backoff with jitter on 429/5xx and network errors,
* a circuit breaker that stops hammering a failing endpoint,
* request/response logging and error mapping onto the grokbot exception tree.
"""
from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests

from .errors import ApiError, CircuitOpenError, RateLimitError, TransportError
from .logging_setup import get_logger

logger = get_logger("http")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

#: Substrings that mark a path segment as credential-like.
_CREDENTIAL_HINTS = (
    "bot",
    "token",
    "secret",
    "webhook",
    "hook",
    "services",
    "password",
    "signature",
    "auth",
)

#: Minimum length of a path segment that is considered a credential.
_CREDENTIAL_SEGMENT_LEN = 16


def _looks_like_credential(segment: str) -> bool:
    """Return ``True`` when a URL path segment may carry a secret."""
    lowered = segment.lower()
    if len(segment) >= _CREDENTIAL_SEGMENT_LEN:
        return True
    return any(hint in lowered for hint in _CREDENTIAL_HINTS)


def redact_url(url: str) -> str:
    """Return a log-safe representation of ``url``.

    The scheme and the host are preserved, the query string and the fragment
    are dropped and every credential-like path segment is replaced by ``***``.
    The result never contains the original secret.
    """
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:  # pragma: no cover - malformed URL
        return "***"

    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]

    segments = [segment for segment in parts.path.split("/") if segment]
    if segments and any(_looks_like_credential(segment) for segment in segments):
        path = "/" + "/".join("***" for _ in segments)
    else:
        path = parts.path

    redacted = ""
    if parts.scheme:
        redacted += f"{parts.scheme}://{netloc}"
    elif netloc:
        redacted += netloc
    redacted += path
    if parts.query:
        redacted += "?***"
    return redacted


def _scrub(text: str, url: str) -> str:
    """Replace ``url`` inside ``text`` with its redacted form."""
    if not text or not url:
        return text
    return text.replace(url, redact_url(url))


class RateLimiter:
    """Simple token bucket.

    ``rate`` is the sustained requests-per-second; ``burst`` is the bucket size.
    """

    def __init__(self, rate: float, burst: float | None = None) -> None:
        self.rate = max(rate, 0.01)
        self.capacity = float(burst if burst is not None else max(rate, 1.0))
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
                self._last = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                deficit = (1.0 - self._tokens) / self.rate
            time.sleep(min(max(deficit, 0.001), 1.0))


class CircuitBreaker:
    """Circuit breaker: CLOSED -> OPEN -> HALF_OPEN -> CLOSED."""

    def __init__(self, failure_threshold: int = 5, reset_timeout_s: float = 30.0) -> None:
        self.failure_threshold = failure_threshold
        self.reset_timeout_s = reset_timeout_s
        self._failures = 0
        self._opened_at = 0.0
        self._state = "closed"
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            if self._state == "open" and time.monotonic() - self._opened_at >= self.reset_timeout_s:
                self._state = "half_open"
            return self._state

    def allow(self) -> None:
        if self.state == "open":
            raise CircuitOpenError(
                f"circuit breaker open for {self.reset_timeout_s:.0f}s after {self.failure_threshold} failures"
            )

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = "closed"

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self.failure_threshold:
                self._state = "open"
                self._opened_at = time.monotonic()

    @property
    def failures(self) -> int:
        return self._failures


@dataclass
class Response:
    """Lightweight response wrapper (keeps the raw payload)."""

    status_code: int
    url: str
    text: str
    headers: Mapping[str, str]
    elapsed_s: float

    def json(self) -> Any:
        import json

        try:
            return json.loads(self.text)
        except ValueError as exc:
            raise ApiError(f"invalid JSON from {redact_url(self.url)}: {exc}") from exc


class ResilientSession:
    """HTTP client with retries, rate limiting and a circuit breaker."""
    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        max_retries: int = 3,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 8.0,
        rate_limit_per_s: float = 8.0,
        circuit_failure_threshold: int = 5,
        circuit_reset_s: float = 30.0,
        proxy: str | None = None,
        user_agent: str = "grokbot/1.0",
        default_accept: str = "application/json",
        session: requests.Session | None = None,
        sleep=time.sleep,
    ) -> None:
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.limiter = RateLimiter(rate_limit_per_s)
        self.circuit_failure_threshold = circuit_failure_threshold
        self.circuit_reset_s = circuit_reset_s
        self._breakers: dict[str, CircuitBreaker] = {}
        self._breaker_lock = threading.Lock()
        self._last_breaker: CircuitBreaker | None = None
        self.proxy = proxy
        self.user_agent = user_agent
        self._sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": default_accept})
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        self.stats = {"requests": 0, "retries": 0, "failures": 0}

    # -- public API --------------------------------------------------------
    def get(self, url: str, params: Mapping[str, Any] | None = None, **kwargs: Any) -> Response:
        return self.request("GET", url, params=params, **kwargs)

    def post(self, url: str, json: Any = None, **kwargs: Any) -> Response:
        return self.request("POST", url, json=json, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> Response:
        return self.request("DELETE", url, **kwargs)

    def request(
        self,
        method: str,
        url: str,
        *,
        params=None,
        json=None,
        headers=None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Response:
        """Perform an HTTP request with retries; raises on unrecoverable errors.

        ``timeout`` overrides :attr:`timeout_s` for this single call only; the
        session default is left untouched.
        """
        breaker = self.breaker_for(url)
        breaker.allow()
        effective_timeout = self.timeout_s if timeout is None else timeout
        safe_url = redact_url(url)
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self.limiter.acquire()
            started = time.monotonic()
            try:
                raw = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json,
                    headers=headers,
                    timeout=effective_timeout,
                    **kwargs,
                )
            except requests.exceptions.Timeout as exc:
                last_error = TransportError(
                    f"timeout after {effective_timeout}s calling {method} {safe_url}: {_scrub(str(exc), url)}"
                )
                logger.warning(
                    "HTTP timeout (attempt %d/%d) %s %s", attempt + 1, self.max_retries + 1, method, safe_url
                )
            except requests.exceptions.RequestException as exc:
                last_error = TransportError(
                    f"network error calling {method} {safe_url}: {_scrub(str(exc), url)}"
                )
                logger.warning(
                    "HTTP network error (attempt %d/%d) %s %s: %s",
                    attempt + 1, self.max_retries + 1, method, safe_url, _scrub(str(exc), url),
                )
            else:
                elapsed = time.monotonic() - started
                response = Response(
                    status_code=raw.status_code,
                    url=url,
                    text=raw.text,
                    headers=dict(raw.headers),
                    elapsed_s=elapsed,
                )
                self.stats["requests"] += 1
                if raw.status_code < 400:
                    breaker.record_success()
                    return response
                if raw.status_code in RETRYABLE_STATUS and attempt < self.max_retries:
                    self.stats["retries"] += 1
                    delay = self._backoff(attempt, raw.headers.get("Retry-After"))
                    logger.warning(
                        "HTTP %s from %s %s - retrying in %.2fs (attempt %d/%d)",
                        raw.status_code, method, safe_url, delay, attempt + 1, self.max_retries,
                    )
                    self._sleep(delay)
                    continue
                # Non-retryable or retries exhausted -> decide how to surface it.
                if raw.status_code == 429:
                    breaker.record_failure()
                    raise RateLimitError(
                        f"rate limited by {safe_url} (HTTP 429) after {attempt + 1} attempt(s)"
                    )
                if raw.status_code >= 500:
                    breaker.record_failure()
                    raise TransportError(f"server error {raw.status_code} from {safe_url}")
                breaker.record_success()
                raise ApiError(
                    f"API error {raw.status_code} from {method} {safe_url}: {raw.text[:400]}",
                    status_code=raw.status_code,
                    payload=raw.text,
                )

            if attempt < self.max_retries:
                self.stats["retries"] += 1
                self._sleep(self._backoff(attempt))

        self.stats["failures"] += 1
        breaker.record_failure()
        raise last_error or TransportError(f"request failed: {method} {safe_url}")

    # -- circuit breakers --------------------------------------------------
    def breaker_for(self, url: str) -> CircuitBreaker:
        """Return the circuit breaker that guards ``url``.

        Every host (netloc) gets its own breaker so a failing endpoint never
        blocks requests to a different host.
        """
        host = urlsplit(url).netloc.lower() or "__default__"
        with self._breaker_lock:
            breaker = self._breakers.get(host)
            if breaker is None:
                breaker = CircuitBreaker(self.circuit_failure_threshold, self.circuit_reset_s)
                self._breakers[host] = breaker
            self._last_breaker = breaker
            return breaker

    @property
    def breaker(self) -> CircuitBreaker:
        """The most recently used circuit breaker (backwards compatibility)."""
        with self._breaker_lock:
            if self._last_breaker is None:
                self._last_breaker = CircuitBreaker(self.circuit_failure_threshold, self.circuit_reset_s)
                self._breakers.setdefault("__default__", self._last_breaker)
            return self._last_breaker

    @property
    def breakers(self) -> dict[str, CircuitBreaker]:
        """The per-host circuit breakers, keyed by netloc."""
        with self._breaker_lock:
            return dict(self._breakers)

    # -- helpers -----------------------------------------------------------
    def _backoff(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), self.backoff_max_s)
            except ValueError:
                pass
        delay = min(self.backoff_base_s * (2**attempt), self.backoff_max_s)
        return delay * (0.5 + random.random() / 2)  # full-ish jitter

    def close(self) -> None:
        self.session.close()


def build_session(settings: "Any", *, proxy: str | None = None) -> ResilientSession:
    """Create a :class:`ResilientSession` from the network settings.

    Args:
        settings: A :class:`grokbot.config.Settings` instance.
        proxy: Proxy override.  ``None`` inherits ``settings.network.proxy``;
            an empty string explicitly disables the proxy.

    Returns:
        A configured session.
    """
    from .config import resolve_proxy

    network = settings.network
    resolved = resolve_proxy(network.proxy if proxy is None else proxy)
    return ResilientSession(
        timeout_s=network.request_timeout_s,
        max_retries=network.max_retries,
        backoff_base_s=network.backoff_base_s,
        backoff_max_s=network.backoff_max_s,
        rate_limit_per_s=network.rate_limit_per_s,
        circuit_failure_threshold=network.circuit_failure_threshold,
        circuit_reset_s=network.circuit_reset_s,
        proxy=resolved,
        user_agent=network.user_agent,
    )


__all__ = [
    "ResilientSession",
    "Response",
    "RateLimiter",
    "CircuitBreaker",
    "RETRYABLE_STATUS",
    "redact_url",
    "build_session",
]
