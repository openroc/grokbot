"""The data behind the local dashboard.

The dashboard never talks to the exchange or to the model itself: it reads
what the trading loop already knows.  Two providers exist:

* :class:`AppDashboardState` - the dashboard runs *inside* the trading loop
  and therefore sees the real positions of the portfolio.
* :class:`AuditDashboardState` - a read-only viewer on the audit database.
  It works while the bot is not running, but the positions it shows are
  *derived* from the order log, not the positions of a running bot.

Both providers return the same shapes, so the page does not have to care
where the data comes from.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Mapping, Protocol

from ..audit import AuditStore
from ..logging_setup import get_logger

logger = get_logger("web.state")


class DashboardState(Protocol):
    """What the dashboard needs to know."""

    def status(self) -> dict[str, Any]:
        """Return the account status, the positions and the counters."""

    def candles(self, symbol: str, interval: str, limit: int) -> list[dict[str, Any]]:
        """Return the candles of ``symbol``."""

    def markers(self, symbol: str, limit: int = 500) -> list[dict[str, Any]]:
        """Return the fills (buy and sell points) of ``symbol``."""

    def conversations(
        self, symbol: str | None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return the decisions with their conversation with the model."""

    def token_totals(self, symbol: str | None = None) -> dict[str, Any]:
        """Return how many tokens the model used for the recorded decisions."""

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the recorded system events."""


class CandleProvider:
    """Fetches candles and keeps them for a short while.

    The dashboard polls every few seconds; without a cache every poll would
    hit the exchange again.  The cache is short-lived so the chart still
    follows the market.
    """

    def __init__(self, client: Any, *, ttl_s: float = 5.0) -> None:
        self._client = client
        self._ttl = max(0.0, float(ttl_s))
        self._lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._cache: dict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = {}

    def candles(self, symbol: str, interval: str, limit: int) -> list[dict[str, Any]]:
        """Return the candles of ``symbol`` (empty list on failure).

        The fetch happens under a lock, so two requests for the same candles
        (the page asks for the chart *and* for the markers at the same time)
        only reach the exchange once.
        """
        symbol = symbol.upper()
        interval = interval or "15m"
        limit = max(1, int(limit))
        key = (symbol, interval, limit)
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None and (time.monotonic() - cached[0]) < self._ttl:
            return cached[1]
        with self._fetch_lock:
            with self._lock:
                cached = self._cache.get(key)
            if cached is not None and (time.monotonic() - cached[0]) < self._ttl:
                return cached[1]
            try:
                rows = self._client.get_klines(symbol, interval=interval, limit=limit)
            except Exception as exc:  # noqa: BLE001 - the chart must survive a fetch error
                logger.warning("could not fetch candles for %s: %s", symbol, exc)
                return cached[1] if cached is not None else []
            candles = [
                {
                    "t": int(row.get("open_time") or 0),
                    "te": int(row.get("close_time") or 0),
                    "o": _number(row.get("open")),
                    "h": _number(row.get("high")),
                    "l": _number(row.get("low")),
                    "c": _number(row.get("close")),
                    "v": _number(row.get("volume")),
                }
                for row in rows or []
            ]
            with self._lock:
                self._cache[key] = (time.monotonic(), candles)
        return candles


def _number(value: Any) -> float:
    """Convert a price or volume into a float (``0.0`` when unusable)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _json_object(raw: Any) -> dict[str, Any]:
    """Parse a JSON object out of a text field (empty dict when impossible)."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {"_raw": str(raw)[:4000]}
    return payload if isinstance(payload, dict) else {"_raw": payload}


def markers_from_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn recorded orders into the buy and sell points of the chart.

    Only orders that actually filled become a marker: a submitted, rejected
    or completely unfilled order never moved a position, so it must not show
    up as a trade on the chart.
    """
    markers: list[dict[str, Any]] = []
    for order in orders:
        filled = _number(order.get("filled_qty"))
        if filled <= 0:
            continue
        side = str(order.get("side") or "").upper()
        if side not in ("BUY", "SELL"):
            continue
        price = _number(order.get("avg_fill_price")) or _number(order.get("price"))
        markers.append(
            {
                "t": float(order.get("timestamp") or 0.0),
                "side": side,
                "price": price,
                "qty": _number(order.get("qty")),
                "filled_qty": filled,
                "status": str(order.get("status") or ""),
                "client_order_id": str(order.get("client_order_id") or ""),
                "symbol": str(order.get("symbol") or ""),
                "decision_id": str(order.get("decision_id") or ""),
                # Which strategy placed the order (``grok``, ``protective``,
                # ``risk_stop``) and why - so the chart can tell a model entry
                # from a stop loss.
                "strategy": str(order.get("strategy") or ""),
                "reason": str(order.get("reason") or ""),
            }
        )
    markers.sort(key=lambda item: item["t"])
    return markers


def markers_in_range(
    markers: list[dict[str, Any]], window_start: float, window_end: float
) -> tuple[list[dict[str, Any]], int]:
    """Split the markers into the ones inside a window and the ones outside.

    Args:
        markers: The fills (each with a ``t`` in seconds).
        window_start: Start of the window in milliseconds.
        window_end: End of the window in milliseconds.

    Returns:
        The markers inside the window and how many were left out.
    """
    kept: list[dict[str, Any]] = []
    outside = 0
    for marker in markers:
        time_ms = float(marker.get("t") or 0) * 1000.0
        if window_start <= time_ms <= window_end:
            kept.append(marker)
        else:
            outside += 1
    return kept, outside


def markers_in_window(
    markers: list[dict[str, Any]], candles: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int]:
    """Split the markers into the ones inside the candle window and the rest.

    A fill that happened outside the window of the chart must not be drawn:
    there is no candle to attach it to, and pinning it to the newest candle
    would tell a wrong story about when the trade happened.

    Args:
        markers: The fills (each with a ``t`` in seconds).
        candles: The candles of the chart (with ``t``/``te`` in milliseconds).

    Returns:
        The markers inside the window and how many were left out.
    """
    if not candles:
        # Without candles there is no window to judge; keep the fills and let
        # the caller decide (the chart draws nothing without candles anyway).
        return list(markers), 0
    window_start = float(candles[0].get("t") or 0)
    last = candles[-1]
    window_end = float(last.get("te") or 0) or (float(last.get("t") or 0) + 1)
    return markers_in_range(markers, window_start, window_end)


def positions_from_orders(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive the net positions from the order log.

    This is a *reconstruction*, not the position of a running bot: it only
    knows the orders that were recorded.  The dashboard labels it as such.
    """
    totals: dict[str, dict[str, float]] = {}
    for order in orders:
        filled = _number(order.get("filled_qty"))
        if filled <= 0:
            continue
        side = str(order.get("side") or "").upper()
        if side not in ("BUY", "SELL"):
            continue
        symbol = str(order.get("symbol") or "").upper()
        if not symbol:
            continue
        price = _number(order.get("avg_fill_price")) or _number(order.get("price"))
        signed = filled if side == "BUY" else -filled
        entry = totals.setdefault(symbol, {"size": 0.0, "cost": 0.0})
        entry["size"] += signed
        entry["cost"] += price * signed
    positions: list[dict[str, Any]] = []
    for symbol, entry in totals.items():
        size = entry["size"]
        if abs(size) < 1e-12:
            continue
        positions.append(
            {
                "symbol": symbol,
                "size": size,
                "avg_price": (entry["cost"] / size) if size else 0.0,
                "mark": None,
                "unrealized_pnl": None,
                "stop_loss": None,
                "take_profit": None,
                "derived": True,
            }
        )
    positions.sort(key=lambda item: item["symbol"])
    return positions


def conversations_from_audit(
    audit: AuditStore, symbol: str | None, limit: int
) -> list[dict[str, Any]]:
    """Return the decisions with their conversation, risk verdict and orders."""
    rows = audit.decisions(symbol=symbol.upper() if symbol else None, limit=limit)
    if not rows:
        return []
    ids = [str(row.get("decision_id") or "") for row in rows]
    risks = audit.risk_for(ids)
    orders = audit.orders(limit=1000)
    by_decision: dict[str, list[dict[str, Any]]] = {}
    for order in orders:
        decision_id = str(order.get("decision_id") or "")
        if decision_id:
            by_decision.setdefault(decision_id, []).append(order)

    conversations: list[dict[str, Any]] = []
    for row in rows:
        decision_id = str(row.get("decision_id") or "")
        messages = audit.model_messages(decision_id)
        risk = risks.get(decision_id) or {}
        payload = _json_object(row.get("raw_response"))
        input_summary = _json_object(row.get("input_summary"))
        conversations.append(
            {
                "decision_id": decision_id,
                "timestamp": float(row.get("timestamp") or 0.0),
                "symbol": str(row.get("symbol") or ""),
                "model": str(row.get("model_name") or ""),
                "action": str(row.get("action") or ""),
                "error": str(row.get("error") or ""),
                "latency_s": _number(row.get("latency_s")),
                "prompt_tokens": int(row.get("prompt_tokens") or 0),
                "completion_tokens": int(row.get("completion_tokens") or 0),
                "decision": payload,
                "input_summary": input_summary,
                "messages": [
                    {
                        "role": str(message.get("role") or ""),
                        "content": str(message.get("content") or ""),
                        "tool_calls": message.get("tool_calls") or "",
                    }
                    for message in messages
                ],
                "risk": {
                    "passed": bool(risk.get("passed")),
                    "rejected_reasons": _json_list(risk.get("rejected_reasons")),
                }
                if risk
                else None,
                "orders": [
                    {
                        "side": str(order.get("side") or ""),
                        "qty": _number(order.get("qty")),
                        "filled_qty": _number(order.get("filled_qty")),
                        "price": _number(order.get("price")),
                        "avg_fill_price": _number(order.get("avg_fill_price")),
                        "status": str(order.get("status") or ""),
                        "timestamp": float(order.get("timestamp") or 0.0),
                    }
                    for order in by_decision.get(decision_id, [])
                ],
            }
        )
    return conversations


def token_totals_from_audit(
    audit: AuditStore, symbol: str | None
) -> dict[str, Any]:
    """Return the token usage of the recorded decisions.

    The sum covers *every* recorded decision of the scope, not only the rows
    the conversation panel happens to show: the panel is limited to the last
    few decisions, the token usage is a running total.

    Args:
        audit: The audit database to read.
        symbol: Restrict the sum to one symbol (``None`` sums them all).

    Returns:
        The scope, the number of decisions and the prompt / completion tokens.
    """
    wanted = symbol.upper() if symbol else None
    totals = audit.token_totals(symbol=wanted)
    prompt = int(totals.get("prompt_tokens") or 0)
    completion = int(totals.get("completion_tokens") or 0)
    return {
        "scope": "symbol" if wanted else "all",
        "symbol": wanted or "",
        "decisions": int(totals.get("decisions") or 0),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _json_list(raw: Any) -> list[Any]:
    """Parse a JSON list out of a text field (empty list when impossible)."""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return [str(raw)[:200]]
    return payload if isinstance(payload, list) else [payload]


class AppDashboardState:
    """The dashboard state of a *running* trading application."""

    def __init__(self, app: Any, *, candle_ttl_s: float = 5.0) -> None:
        self._app = app
        self._candles = CandleProvider(app.client, ttl_s=candle_ttl_s)

    def status(self) -> dict[str, Any]:
        status = self._app.status()
        protective: Mapping[str, Any] = getattr(self._app, "_protective", {}) or {}
        positions = []
        for symbol, position in self._app.portfolio.positions.items():
            levels = protective.get(symbol) or {}
            positions.append(
                {
                    "symbol": symbol,
                    "size": float(position.size),
                    "avg_price": float(position.avg_price),
                    "mark": float(position.last_mark) if position.last_mark else None,
                    "unrealized_pnl": float(position.unrealized_pnl),
                    "realized_pnl": float(position.realized_pnl),
                    "stop_loss": levels.get("stop_loss"),
                    "take_profit": levels.get("take_profit"),
                    "derived": False,
                }
            )
        positions.sort(key=lambda item: item["symbol"])
        return {
            "mode": status.mode,
            "source": "app",
            "positions_source": "live",
            "symbols": list(status.symbols),
            "equity": float(status.equity),
            "cash": float(status.cash),
            "positions": positions,
            "decisions": status.decisions,
            "degraded_decisions": status.degraded_decisions,
            "orders_submitted": status.orders_submitted,
            "orders_blocked": status.orders_blocked,
            "risk_blocks": status.risk_blocks,
            "open_orders": status.open_orders,
            "llm_tokens": status.llm_tokens,
            "kill_switch": status.kill_switch,
            "uptime_s": status.uptime_s,
            "last_error": status.last_error,
            "updated_at": time.time(),
        }

    def candles(self, symbol: str, interval: str, limit: int) -> list[dict[str, Any]]:
        return self._candles.candles(symbol, interval, limit)

    def markers(self, symbol: str, limit: int = 500) -> list[dict[str, Any]]:
        orders = self._app.audit.orders(limit=limit, symbol=symbol.upper())
        return markers_from_orders(orders)

    def conversations(
        self, symbol: str | None, limit: int = 50
    ) -> list[dict[str, Any]]:
        return conversations_from_audit(self._app.audit, symbol, limit)

    def token_totals(self, symbol: str | None = None) -> dict[str, Any]:
        return token_totals_from_audit(self._app.audit, symbol)

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        return [
            {
                "timestamp": float(row.get("timestamp") or 0.0),
                "kind": str(row.get("kind") or ""),
                "message": str(row.get("message") or ""),
                "context": _json_object(row.get("context")),
            }
            for row in self._app.audit.events(limit=limit)
        ]


class AuditDashboardState:
    """A read-only dashboard on the audit database.

    The bot does not have to run: the recorded decisions, orders and
    conversations are shown.  The positions are reconstructed from the order
    log, which is why they are marked as *derived*.
    """

    def __init__(
        self,
        audit: AuditStore,
        candle_provider: CandleProvider,
        *,
        symbols: list[str] | None = None,
        mode: str = "audit",
    ) -> None:
        self._audit = audit
        self._candles = candle_provider
        self._symbols = [symbol.upper() for symbol in (symbols or [])]
        self._mode = mode

    def status(self) -> dict[str, Any]:
        orders = self._audit.orders(limit=1000)
        positions = positions_from_orders(orders)
        return {
            "mode": self._mode,
            "source": "audit",
            "positions_source": "derived",
            "symbols": self._symbols,
            "equity": None,
            "cash": None,
            "positions": positions,
            "decisions": len(self._audit.decisions(limit=1000)),
            "degraded_decisions": sum(
                1 for row in self._audit.decisions(limit=1000) if row.get("action") == "DEGRADED"
            ),
            "orders_submitted": len(orders),
            "orders_blocked": 0,
            "risk_blocks": 0,
            "open_orders": 0,
            "llm_tokens": 0,
            "kill_switch": False,
            "uptime_s": 0.0,
            "last_error": "",
            "updated_at": time.time(),
        }

    def candles(self, symbol: str, interval: str, limit: int) -> list[dict[str, Any]]:
        return self._candles.candles(symbol, interval, limit)

    def markers(self, symbol: str, limit: int = 500) -> list[dict[str, Any]]:
        return markers_from_orders(self._audit.orders(limit=limit, symbol=symbol.upper()))

    def conversations(
        self, symbol: str | None, limit: int = 50
    ) -> list[dict[str, Any]]:
        return conversations_from_audit(self._audit, symbol, limit)

    def token_totals(self, symbol: str | None = None) -> dict[str, Any]:
        return token_totals_from_audit(self._audit, symbol)

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        return [
            {
                "timestamp": float(row.get("timestamp") or 0.0),
                "kind": str(row.get("kind") or ""),
                "message": str(row.get("message") or ""),
                "context": _json_object(row.get("context")),
            }
            for row in self._audit.events(limit=limit)
        ]


__all__ = [
    "AppDashboardState",
    "AuditDashboardState",
    "CandleProvider",
    "DashboardState",
    "conversations_from_audit",
    "markers_from_orders",
    "markers_in_range",
    "markers_in_window",
    "positions_from_orders",
    "token_totals_from_audit",
]
