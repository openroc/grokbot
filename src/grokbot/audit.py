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

from .errors import merge_reason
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
    trace_id TEXT NOT NULL,
    -- Why the decision was degraded (empty for a normal decision).  Without
    -- it a degraded row only says *that* something went wrong, not *what*.
    error TEXT NOT NULL DEFAULT ''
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
    timestamp REAL NOT NULL,
    decision_id TEXT NOT NULL DEFAULT '',
    -- Which strategy produced the order: ``grok`` (a model proposal),
    -- ``protective`` (a stop loss / take profit) or ``risk_stop`` (the
    -- portfolio level stop).  It tells the audit *who* placed the order.
    strategy TEXT NOT NULL DEFAULT '',
    -- Why the order was placed (for a protective exit: which level was hit).
    reason TEXT NOT NULL DEFAULT ''
);

-- The verbatim conversation with the model: the messages that were sent and
-- the answers that came back.  ``decisions.input_summary`` only holds a
-- *summary* of the context and ``decisions.raw_response`` the parsed
-- proposal, so neither can reproduce what was actually exchanged.
CREATE TABLE IF NOT EXISTS model_messages (
    decision_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool_calls TEXT NOT NULL,
    timestamp REAL NOT NULL,
    PRIMARY KEY (decision_id, seq)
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
    #: Why the decision was degraded (empty for a normal decision).
    error: str = ""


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
    #: The decision that produced this order (empty for orders without one).
    decision_id: str = ""
    #: Which strategy placed the order: ``grok`` (model proposal),
    #: ``protective`` (stop loss / take profit) or ``risk_stop`` (the
    #: portfolio level stop).  Empty for orders of an older version.
    strategy: str = ""
    #: Why the order was placed (for a protective exit: which level was hit).
    reason: str = ""


@dataclass
class ModelMessage:
    """One message of the conversation with the model."""

    decision_id: str
    seq: int = 0
    role: str = ""
    content: str = ""
    tool_calls: str = ""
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
        read_only: open the database read-only (the file is never created and
            never written).  A missing file yields an empty in-memory store, so
            a read-only viewer can start before the bot has ever run.
    """

    TABLES = ("decisions", "risk_evaluations", "orders", "model_messages", "system_events")

    def __init__(self, path: str = "data/audit.sqlite", *, read_only: bool = False) -> None:
        self.path = Path(path)
        self.read_only = bool(read_only)
        parent = self.path.parent
        if not self.read_only and str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if self.read_only:
            self._conn = self._connect_read_only()
        else:
            self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            with self._lock:
                self._conn.executescript(SCHEMA)
                self._migrate()
        logger.debug("audit store opened at %s (read_only=%s)", self.path, self.read_only)

    # -- setup --------------------------------------------------------------
    def _connect_read_only(self) -> sqlite3.Connection:
        """Open the database read-only (or an empty in-memory store)."""
        if not self.path.exists():
            logger.warning("audit database %s does not exist yet - serving empty data", self.path)
            conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            conn.executescript(SCHEMA)
            conn.row_factory = sqlite3.Row
            return conn
        uri = "file:" + str(self.path.resolve()).replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _migrate(self) -> None:
        """Add columns that older databases do not have yet.

        ``CREATE TABLE IF NOT EXISTS`` never touches an existing table, so a
        database written by an older version keeps its old shape.  The extra
        columns are added here so the store keeps working on an existing file.
        """
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "decision_id" not in columns:
            self._conn.execute(
                "ALTER TABLE orders ADD COLUMN decision_id TEXT NOT NULL DEFAULT ''"
            )
            logger.info("migrated the audit database: added orders.decision_id")
        if "strategy" not in columns:
            self._conn.execute(
                "ALTER TABLE orders ADD COLUMN strategy TEXT NOT NULL DEFAULT ''"
            )
            logger.info("migrated the audit database: added orders.strategy")
        if "reason" not in columns:
            self._conn.execute(
                "ALTER TABLE orders ADD COLUMN reason TEXT NOT NULL DEFAULT ''"
            )
            logger.info("migrated the audit database: added orders.reason")
        decision_columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(decisions)").fetchall()
        }
        if "error" not in decision_columns:
            self._conn.execute(
                "ALTER TABLE decisions ADD COLUMN error TEXT NOT NULL DEFAULT ''"
            )
            logger.info("migrated the audit database: added decisions.error")

    # -- writes ------------------------------------------------------------
    def log_decision(self, entry: AIDecisionLog) -> None:
        """Record one AI decision."""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO decisions (decision_id, timestamp, symbol, model_name,"
                " prompt_version, input_summary, raw_response, action, latency_s, prompt_tokens,"
                " completion_tokens, trace_id, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
                    entry.error,
                ),
            )

    def update_decision_usage(
        self,
        decision_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        error: str = "",
    ) -> bool:
        """Correct the token counters (and the reason) of a recorded decision.

        A decision that hit the decision-layer timeout is written before the
        model call is over: the call itself keeps running in the background
        and may still spend tokens (and may still fail with a more precise
        reason).  This method patches the recorded row once the late result
        is known, so the token totals do not under-report the round.

        The recorded reason is only replaced when the new one carries more
        information: the "we stopped waiting" placeholder always yields to a
        reason that names the actual failure, a vaguer one does not overwrite
        a precise reason.

        Returns:
            ``True`` when a row was updated, ``False`` when there was none.
        """
        if self.read_only or not decision_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT prompt_tokens, completion_tokens, error FROM decisions"
                " WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
            if row is None:
                return False
            # The late call is the same call: its counters are authoritative,
            # but a zero must never wipe a count that was already recorded.
            prompt_tokens = max(int(row["prompt_tokens"] or 0), int(prompt_tokens or 0))
            completion_tokens = max(
                int(row["completion_tokens"] or 0), int(completion_tokens or 0)
            )
            reason = merge_reason(row["error"] or "", error)
            self._conn.execute(
                "UPDATE decisions SET prompt_tokens = ?, completion_tokens = ?, error = ?"
                " WHERE decision_id = ?",
                (prompt_tokens, completion_tokens, reason, decision_id),
            )
            return True

    def log_model_messages(
        self, decision_id: str, messages: list[dict[str, Any]], timestamp: float | None = None
    ) -> None:
        """Record the conversation with the model of one decision.

        Args:
            decision_id: The decision the messages belong to.
            messages: The chat messages, each with a ``role`` and a ``content``
                (and optionally ``tool_calls``).
            timestamp: Time of the exchange (defaults to now).
        """
        if not decision_id or not messages:
            return
        stamp = float(timestamp if timestamp is not None else time.time())
        rows = []
        for seq, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            rows.append(
                (
                    decision_id,
                    seq,
                    str(message.get("role") or ""),
                    str(message.get("content") or ""),
                    json.dumps(message.get("tool_calls") or [], ensure_ascii=False, default=str),
                    stamp,
                )
            )
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO model_messages (decision_id, seq, role, content,"
                " tool_calls, timestamp) VALUES (?,?,?,?,?,?)",
                rows,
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
                " order_type, qty, price, status, filled_qty, avg_fill_price, pnl, timestamp,"
                " decision_id, strategy, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
                    entry.decision_id,
                    entry.strategy,
                    entry.reason,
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

    def token_totals(self, symbol: str | None = None) -> dict[str, int]:
        """Return the summed token counters of the recorded decisions.

        The numbers cover *every* recorded decision, not only the rows the
        dashboard shows: the conversation panel is limited to the last few
        decisions, but the token usage is a running total.

        Args:
            symbol: Restrict the sum to one symbol (``None`` sums them all).

        Returns:
            The number of decisions and their prompt / completion tokens.
        """
        query = (
            "SELECT COUNT(*) AS decisions,"
            " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
            " COALESCE(SUM(completion_tokens), 0) AS completion_tokens"
            " FROM decisions"
        )
        params: list[Any] = []
        if symbol is not None:
            query += " WHERE symbol = ?"
            params.append(symbol.upper())
        with self._lock:
            row = self._conn.execute(query, params).fetchone()
        if row is None:  # pragma: no cover - an aggregate always returns a row
            return {"decisions": 0, "prompt_tokens": 0, "completion_tokens": 0}
        return {
            "decisions": int(row["decisions"] or 0),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
        }

    def risk_evaluations(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return risk evaluations, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM risk_evaluations ORDER BY timestamp DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    def orders(self, limit: int = 100, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return orders, newest first (optionally filtered by symbol)."""
        query = "SELECT * FROM orders"
        params: list[Any] = []
        if symbol is not None:
            query += " WHERE symbol = ?"
            params.append(symbol.upper())
        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def model_messages(self, decision_id: str) -> list[dict[str, Any]]:
        """Return the recorded conversation of one decision, oldest first."""
        if not decision_id:
            return []
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT * FROM model_messages WHERE decision_id = ? ORDER BY seq ASC",
                    (decision_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                # An audit file written before the conversations were recorded
                # does not have the table yet.
                return []
        return [dict(row) for row in rows]

    def decision_ids(self, limit: int = 100) -> list[str]:
        """Return the ids of the most recent decisions (newest first)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT decision_id FROM decisions ORDER BY timestamp DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [str(row[0]) for row in rows]

    def risk_for(self, decision_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Return the risk verdicts of the given decisions, keyed by decision id."""
        if not decision_ids:
            return {}
        placeholders = ",".join("?" for _ in decision_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM risk_evaluations WHERE decision_id IN ({placeholders})",
                list(decision_ids),
            ).fetchall()
        return {str(row["decision_id"]): dict(row) for row in rows}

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
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                except sqlite3.OperationalError:
                    result[table] = 0
                    continue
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
    "ModelMessage",
    "SystemEvent",
    "AuditStore",
    "context_summary",
]
