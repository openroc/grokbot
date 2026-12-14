"""The local web dashboard (standard library only).

The dashboard is a small HTTP server that serves one page and a handful of
JSON endpoints.  It is deliberately dependency-free: the project ships no web
framework, and adding one for a local viewer would be overkill.

The server binds to the loopback interface by default.  It exposes the audit
data of the bot (decisions, conversations, fills), which is sensitive enough
to stay on the machine.
"""
from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..errors import GrokBotError
from ..logging_setup import get_logger
from .state import DashboardState, markers_in_range, markers_in_window

logger = get_logger("web")

#: The page of the dashboard.
INDEX_FILE = Path(__file__).resolve().parent / "static" / "index.html"

#: Hosts that keep the dashboard on the machine.
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

#: The candle intervals the exchange supports.
CANDLE_INTERVALS = (
    "1m", "3m", "5m", "15m", "30m",
    "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w", "1M",
)

#: A symbol is a short upper-case alphanumeric name (e.g. ``BTCUSDT``).
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9]{1,20}$")


class _Handler(BaseHTTPRequestHandler):
    """Serves the page and the JSON endpoints."""

    server_version = "grokbot-dashboard"
    protocol_version = "HTTP/1.1"

    # -- plumbing ----------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Send the access log to the application log instead of stderr."""
        logger.debug("web %s - %s", self.address_string(), format % args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status=status)

    # -- routes ------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - the name is fixed by the base class
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        params = parse_qs(parsed.query)
        state: DashboardState = self.server.state  # type: ignore[attr-defined]
        try:
            if route == "/":
                self._send(200, self._index(), "text/html; charset=utf-8")
            elif route == "/api/status":
                self._json(state.status())
            elif route == "/api/candles":
                symbol = self._symbol(params)
                if not symbol:
                    self._error(400, "the 'symbol' parameter is required")
                    return
                interval = self._interval(params, self.server.interval)  # type: ignore[attr-defined]
                limit = self._limit(params, "limit", self.server.candle_limit)  # type: ignore[attr-defined]
                candles = state.candles(symbol, interval, limit)
                self._json({"symbol": symbol, "interval": interval, "candles": candles})
            elif route == "/api/markers":
                symbol = self._symbol(params)
                if not symbol:
                    self._error(400, "the 'symbol' parameter is required")
                    return
                limit = self._limit(params, "limit", 500)
                markers = state.markers(symbol, limit)
                # The window of the chart decides which fills can be drawn:
                # a fill outside of it has no candle to sit on.  The page sends
                # the window it actually shows, so both always agree - the
                # candle window moves every few minutes.
                window = self._window(params)
                if window is None:
                    interval = self._interval(params, self.server.interval)  # type: ignore[attr-defined]
                    candle_limit = self._limit(params, "candle_limit", self.server.candle_limit)  # type: ignore[attr-defined]
                    candles = state.candles(symbol, interval, candle_limit)
                    kept, outside = markers_in_window(markers, candles)
                else:
                    kept, outside = markers_in_range(markers, window[0], window[1])
                self._json(
                    {
                        "symbol": symbol,
                        "markers": kept,
                        "total": len(markers),
                        "outside": outside,
                    }
                )
            elif route == "/api/conversations":
                symbol = self._symbol(params) or None
                limit = self._limit(params, "limit", self.server.max_decisions)  # type: ignore[attr-defined]
                # The token totals are summed over *every* recorded decision of
                # the scope, not over the rows the panel shows: the list is
                # limited, the token usage is a running total.
                self._json(
                    {
                        "decisions": state.conversations(symbol, limit),
                        "token_totals": state.token_totals(symbol),
                    }
                )
            elif route == "/api/events":
                limit = self._limit(params, "limit", 50)
                self._json({"events": state.events(limit)})
            elif route == "/api/config":
                self._json(
                    {
                        "refresh_interval_s": self.server.refresh_interval_s,  # type: ignore[attr-defined]
                        "candle_interval": self.server.interval,  # type: ignore[attr-defined]
                        "candle_limit": self.server.candle_limit,  # type: ignore[attr-defined]
                        "max_decisions": self.server.max_decisions,  # type: ignore[attr-defined]
                    }
                )
            else:
                self._error(404, f"unknown route: {route}")
        except ValueError as exc:
            self._error(400, str(exc))
        except Exception as exc:  # noqa: BLE001 - a broken request must not kill the server
            logger.exception("web request failed")
            self._error(500, str(exc))

    def do_POST(self) -> None:  # noqa: N802 - the name is fixed by the base class
        self._error(405, "the dashboard is read-only")

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _param(params: dict[str, list[str]], name: str) -> str:
        values = params.get(name) or []
        return values[0].strip() if values else ""

    @staticmethod
    def _symbol(params: dict[str, list[str]]) -> str:
        """Read and check the ``symbol`` parameter (empty string when absent)."""
        raw = _Handler._param(params, "symbol").upper()
        if not raw:
            return ""
        if not SYMBOL_PATTERN.match(raw):
            raise ValueError(f"the 'symbol' parameter is not a valid symbol: {raw!r}")
        return raw

    @staticmethod
    def _interval(params: dict[str, list[str]], fallback: str) -> str:
        """Read and check the ``interval`` parameter (the default when absent)."""
        raw = _Handler._param(params, "interval").lower() or str(fallback).lower()
        if raw not in CANDLE_INTERVALS:
            raise ValueError(f"unknown candle interval: {raw!r}")
        return raw

    @staticmethod
    def _window(params: dict[str, list[str]]) -> tuple[float, float] | None:
        """Read the candle window the page shows (in milliseconds).

        The page sends the window it actually renders, so the fills it gets
        back always match the candles it draws.  Without the parameters the
        window is taken from the candles of the server.
        """
        names = ("window_start", "window_end")
        present = [name for name in names if params.get(name)]
        if not present:
            return None
        if len(present) != len(names):
            raise ValueError(
                "the 'window_start' and 'window_end' parameters must be sent together"
            )
        values: list[float] = []
        for name in names:
            raw = _Handler._param(params, name)
            try:
                value = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"the '{name}' parameter must be a number: {raw!r}"
                ) from exc
            if value < 0:
                raise ValueError(f"the '{name}' parameter must not be negative: {value}")
            values.append(value)
        if values[0] > values[1]:
            raise ValueError("the 'window_start' parameter must not be after 'window_end'")
        return values[0], values[1]

    @staticmethod
    def _limit(params: dict[str, list[str]], name: str, fallback: int) -> int:
        """Read a positive integer parameter.

        A missing parameter falls back to the configured default; a parameter
        that is present but not a number is an error the caller has to report
        (silently ignoring it would hide a broken bookmark or script).
        """
        values = params.get(name) or []
        if not values:
            return int(fallback)
        raw = str(values[0]).strip()
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"the '{name}' parameter must be an integer: {raw!r}") from exc
        if value <= 0:
            raise ValueError(f"the '{name}' parameter must be greater than zero: {value}")
        return min(2000, value)

    @staticmethod
    def _index() -> bytes:
        try:
            return INDEX_FILE.read_bytes()
        except OSError as exc:  # pragma: no cover - the file ships with the package
            return f"<!doctype html><p>dashboard page missing: {exc}</p>".encode("utf-8")


class _Server(ThreadingHTTPServer):
    """The HTTP server with the dashboard state attached to it."""

    daemon_threads = True
    allow_reuse_address = True

    state: DashboardState
    refresh_interval_s: float
    interval: str
    candle_limit: int
    max_decisions: int


class WebDashboard:
    """The local dashboard.

    Args:
        state: The provider of the dashboard data.
        host: Interface to bind (the loopback interface by default).
        port: TCP port; ``0`` picks a free port.
        refresh_interval_s: How often the page refreshes itself.
        candle_interval: Default candle interval of the chart.
        candle_limit: Default number of candles.
        max_decisions: Default number of decisions in the conversation panel.
    """

    def __init__(
        self,
        state: DashboardState,
        host: str = "127.0.0.1",
        port: int = 8787,
        *,
        refresh_interval_s: float = 3.0,
        candle_interval: str = "15m",
        candle_limit: int = 200,
        max_decisions: int = 50,
    ) -> None:
        self.state = state
        self.host = host
        self.port = int(port)
        self.refresh_interval_s = float(refresh_interval_s)
        self.interval = candle_interval
        self.candle_limit = int(candle_limit)
        self.max_decisions = int(max_decisions)
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> int:
        """Start the server and return the port it listens on.

        Raises:
            GrokBotError: when the port cannot be bound.
        """
        if self._server is not None:
            return self.port
        if self.host not in LOOPBACK_HOSTS:
            logger.warning(
                "the dashboard binds to %s: the audit data is reachable from the network",
                self.host,
            )
        try:
            server = _Server((self.host, self.port), _Handler)
        except OSError as exc:
            raise GrokBotError(
                f"could not start the web dashboard on {self.host}:{self.port}: {exc}"
            ) from exc
        server.state = self.state
        server.refresh_interval_s = self.refresh_interval_s
        server.interval = self.interval
        server.candle_limit = self.candle_limit
        server.max_decisions = self.max_decisions
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(
            target=server.serve_forever, name="web-dashboard", daemon=True
        )
        self._thread.start()
        logger.info("web dashboard listening on %s", self.url)
        return self.port

    def stop(self) -> None:
        """Stop the server (never raises)."""
        server, self._server = self._server, None
        thread, self._thread = self._thread, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                logger.exception("error while stopping the web dashboard")
        if thread is not None:
            thread.join(timeout=5.0)

    @property
    def url(self) -> str:
        """The URL of the dashboard."""
        host = self.host if self.host not in ("0.0.0.0", "::") else "127.0.0.1"
        return f"http://{host}:{self.port}/"

    @property
    def running(self) -> bool:
        """Whether the server is running."""
        return self._server is not None

    def wait(self, timeout_s: float | None = None) -> None:
        """Block until the dashboard is stopped."""
        if self._thread is None:
            return
        self._thread.join(timeout=timeout_s if timeout_s is not None else time.time() + 1)


__all__ = ["WebDashboard", "INDEX_FILE"]
