"""Audit store: a SQLite-backed, append-only record of everything that happened.

The store records AI decisions, risk evaluations, orders and system events.
Every write is committed immediately so that a crash cannot lose an audit
record, and the module depends on the standard library only.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .logging_setup import get_logger

logger = get_logger("audit")

#: Maximum number of characters of the stored decision context.
CONTEXT_SUMMARY_MAX_CHARS = 16000

#: Context sections that are dropped, in this order, when the summary does
#: not fit into :data:`CONTEXT_SUMMARY_MAX_CHARS`.
_CONTEXT_DROP_ORDER = ("candles", "news", "sentiment", "recent_decisions", "indicators")


def context_summary(context: Mapping[str, Any], max_chars: int = CONTEXT_SUMMARY_MAX_CHARS) -> str:
    """Serialise a decision context into a JSON string that always parses.

    The audit store keeps the context of every decision so that a run can be
    reconstructed afterwards.  A hard character cut used to truncate the JSON
    in the middle of a string, which produced records that could not be
    parsed again.  Instead the bulky sections are dropped until the payload
    fits and the result is flagged with ``"_truncated": true``.
    """
    data = dict(context or {})
    payload = json.dumps(data, default=str)
    if len(payload) <= max_chars:
        return payload
    for key in _CONTEXT_DROP_ORDER:
        if key not in data:
            continue
        data.pop(key)
        data["_truncated"] = True
        payload = json.dumps(data, default=str)
        if len(payload) <= max_chars:
            return payload
    # Last resort: keep the small scalar fields only.
    minimal = {
        key: value
        for key, value in data.items()
        if isinstance(value, (bool, int, float, str)) or value is None
    }
    minimal["_truncated"] = True
    payload = json.dumps(minimal, default=str)
    if len(payload) <= max_chars:
        return payload
    return json.dumps({"symbol": str(context.get("symbol", "")), "_truncated": True})

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    symbol TEXT NOT NULL,
    model_name TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    input_summary TEXT NOT NULL,
    raw_response TEXT NOT NULL,
    action TEXT NOT NULL,
    latency_s REAL NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    trace_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_evaluations (
    decision_id TEXT PRIMARY KEY,
    passed INTEGER NOT NULL,
    rejected_reasons TEXT NOT NULL,
    approved_qty REAL NOT NULL,
    approved_leverage REAL NOT NULL,
    timestamp REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY,
    exchange_order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty REAL NOT NULL,
    price REAL NOT NULL,
    status TEXT NOT NULL,
    filled_qty REAL NOT NULL,
    avg_fill_price REAL NOT NULL,
    pnl REAL NOT NULL,
    timestamp REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS system_events (
    event_id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    context TEXT NOT NULL
);
"""


@dataclass
class AIDecisionLog:
    """One AI (Grok) decision as proposed by the model."""

    decision_id: str
    timestamp: float
    symbol: str
    model_name: str
    prompt_version: str = "v1"
    input_summary: str = ""
    raw_response: str = ""
    action: str = ""
    latency_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    trace_id: str = ""


@dataclass
class RiskEvaluation:
    """The deterministic risk verdict for one decision."""

    decision_id: str
    passed: bool
    rejected_reasons: list[str] = field(default_factory=list)
    approved_qty: float = 0.0
    approved_leverage: float = 1.0
    timestamp: float = field(default_factory=time.time)


@dataclass
class OrderRecord:
    """An order as submitted to (and reported by) the exchange."""

    client_order_id: str
    exchange_order_id: str = ""
    symbol: str = ""
    side: str = ""
    order_type: str = ""
    qty: float = 0.0
    price: float = 0.0
    status: str = ""
    filled_qty: float = 0.0
    avg_fill_price: float = 0.0
    pnl: float = 0.0
    timestamp: float = field(default_factory=time.time)


@dataclass
class SystemEvent:
    """An operational event (start-up, shutdown, errors, state changes)."""

    event_id: str
    timestamp: float = field(default_factory=time.time)
    kind: str = ""
    message: str = ""
    context: dict[str, Any] = field(default_factory=dict)


class AuditStore:
    """SQLite-backed audit log (stdlib ``sqlite3`` only).

    Args:
        path: database file; the parent directory is created when missing.
    """

    TABLES = ("decisions", "risk_evaluations", "orders", "system_events")

    def __init__(self, path: str = "data/audit.sqlite") -> None:
        self.path = Path(path)
        parent = self.path.parent
        if str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._conn.executescript(SCHEMA)
        logger.debug("audit store opened at %s", self.path)

    # -- writes ------------------------------------------------------------
    def log_decision(self, entry: AIDecisionLog) -> None:
        """Record one AI decision."""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO decisions (decision_id, timestamp, symbol, model_name,"
                " prompt_version, input_summary, raw_response, action, latency_s, prompt_tokens,"
                " completion_tokens, trace_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entry.decision_id,
                    entry.timestamp,
                    entry.symbol,
                    entry.model_name,
                    entry.prompt_version,
                    entry.input_summary,
                    entry.raw_response,
                    entry.action,
                    entry.latency_s,
                    entry.prompt_tokens,
                    entry.completion_tokens,
                    entry.trace_id,
                ),
            )

    def log_risk(self, entry: RiskEvaluation) -> None:
        """Record one risk evaluation."""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO risk_evaluations (decision_id, passed, rejected_reasons,"
                " approved_qty, approved_leverage, timestamp) VALUES (?,?,?,?,?,?)",
                (
                    entry.decision_id,
                    1 if entry.passed else 0,
                    json.dumps(list(entry.rejected_reasons), ensure_ascii=False),
                    entry.approved_qty,
                    entry.approved_leverage,
                    entry.timestamp,
                ),
            )

    def log_order(self, entry: OrderRecord) -> None:
        """Record one order."""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO orders (client_order_id, exchange_order_id, symbol, side,"
                " order_type, qty, price, status, filled_qty, avg_fill_price, pnl, timestamp)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entry.client_order_id,
                    entry.exchange_order_id,
                    entry.symbol,
                    entry.side,
                    entry.order_type,
                    entry.qty,
                    entry.price,
                    entry.status,
                    entry.filled_qty,
                    entry.avg_fill_price,
                    entry.pnl,
                    entry.timestamp,
                ),
            )

    def log_event(self, entry: SystemEvent) -> None:
        """Record one system event."""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO system_events (event_id, timestamp, kind, message, context)"
                " VALUES (?,?,?,?,?)",
                (
                    entry.event_id,
                    entry.timestamp,
                    entry.kind,
                    entry.message,
                    json.dumps(entry.context or {}, ensure_ascii=False, default=str),
                ),
            )

    # -- reads -------------------------------------------------------------
    def decisions(self, symbol: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Return recorded decisions, newest first (optionally filtered by symbol)."""
        query = "SELECT * FROM decisions"
        params: list[Any] = []
        if symbol is not None:
            query += " WHERE symbol = ?"
            params.append(symbol)
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def risk_evaluations(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return risk evaluations, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM risk_evaluations ORDER BY timestamp DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    def orders(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return orders, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM orders ORDER BY timestamp DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return system events, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM system_events ORDER BY timestamp DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    def counts(self) -> dict[str, int]:
        """Return the number of rows in each audit table."""
        result: dict[str, int] = {}
        with self._lock:
            for table in self.TABLES:
                row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                result[table] = int(row[0]) if row else 0
        return result

    def close(self) -> None:
        """Close the underlying database connection."""
        with self._lock:
            self._conn.close()


__all__ = [
    "AIDecisionLog",
    "RiskEvaluation",
    "OrderRecord",
    "SystemEvent",
    "AuditStore",
    "context_summary",
]
