"""Strategy adapters for the Grok decision layer.

The trading loop in :mod:`grokbot.app` drives the decision engine directly.
The backtest/replay machinery, however, works with the :class:`Strategy`
interface (``on_book(context) -> Signal``).  This module bridges the two:

``GrokStrategy``
    Wraps a live decision provider (:class:`~grokbot.strategy.provider.DecisionProvider`)
    behind the strategy interface, so the model can also be evaluated inside
    a simulation.  The provider is injected by the composition root; this
    module never imports the decision runtime itself.

``RecordedDecisionStrategy``
    Replays decisions that were recorded earlier (from the audit store or a
    JSON file) through *exactly* the same deterministic screening rules, so a
    replay reproduces what the bot did without spending a single token.

Both adapters only ever produce a :class:`~grokbot.strategy.base.Signal`; they
never place orders and never size positions.
"""
from __future__ import annotations

import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..config import RiskConfig
from ..llm.schema import DecisionError, TradingDecision
from ..llm.schema import LEGACY_POSITION_KEY as LEGACY_POSITION_KEY
from ..llm.schema import MAX_POSITION_PERCENT as MAX_POSITION_PERCENT
from ..llm.schema import legacy_position_to_percent
from ..logging_setup import get_logger
from ..marketdata.snapshot import SnapshotBuilder
from ..models import MarketSnapshot, OrderBook, Portfolio
from ..screening import screen_decision
from .base import Action, Signal, Strategy, StrategyContext
from .provider import DecisionProvider, SnapshotFactory

logger = get_logger("strategy.grok")


def _risk_of(engine: DecisionProvider | None) -> RiskConfig:
    """Return the risk configuration of the decision provider.

    A provider that does not expose one is a programming error, not a reason
    to silently fall back to the default limits: the caller can pass
    ``risk=...`` explicitly.
    """
    if engine is None:
        return RiskConfig()
    risk = getattr(engine, "risk", None)
    if risk is None:
        raise TypeError(
            "the decision provider does not expose a 'risk' configuration; "
            "pass risk=... to GrokStrategy explicitly"
        )
    return risk


def snapshot_from_book(
    book: OrderBook,
    portfolio: Portfolio | None = None,
    *,
    candles: Sequence[Mapping[str, Any]] = (),
    indicators: Mapping[str, float] | None = None,
) -> MarketSnapshot:
    """Build a minimal :class:`MarketSnapshot` from an order book."""
    snapshot = MarketSnapshot(symbol=book.token_id, timestamp=book.timestamp)
    snapshot.bid = book.best_bid
    snapshot.ask = book.best_ask
    snapshot.price = book.mid or book.best_bid or book.best_ask
    snapshot.candles = [dict(candle) for candle in candles[-20:]]
    snapshot.indicators = dict(indicators or {})
    if portfolio is not None:
        position = portfolio.positions.get(book.token_id)
        if position is not None:
            snapshot.position = {
                "size": float(position.size),
                "avg_price": float(position.avg_price),
                "last_mark": float(position.last_mark) if position.last_mark else None,
                "unrealized_pnl": float(position.unrealized_pnl),
            }
    return snapshot


class GrokStrategy(Strategy):
    """Runs the Grok decision engine behind the :class:`Strategy` interface."""

    name = "grok"

    def __init__(
        self,
        *,
        engine: DecisionProvider | None = None,
        builder: SnapshotFactory | None = None,
        risk: RiskConfig | None = None,
        **_ignored: object,
    ) -> None:
        super().__init__()
        self.engine = engine
        self.builder: SnapshotFactory = builder or SnapshotBuilder()
        self.risk = risk or _risk_of(engine)
        self.last_outcome: Any = None

    def on_book(self, context: StrategyContext) -> Signal:
        """Ask the model for a proposal and screen it."""
        symbol = context.book.token_id
        if self.engine is None:
            return Signal(
                action=Action.HOLD,
                token_id=symbol,
                reason="no decision engine configured",
                strategy=self.name,
            )
        snapshot = self.builder.build(symbol, context.book, context.portfolio)
        outcome = self.engine.decide(symbol, snapshot, context.portfolio)
        self.last_outcome = outcome
        if outcome.signal is None:
            return Signal(
                action=Action.HOLD,
                token_id=symbol,
                reason=outcome.error or "decision unavailable",
                strategy=self.name,
            )
        return outcome.signal


class RecordedDecisionStrategy(Strategy):
    """Replays recorded model decisions through the deterministic screen.

    The recorded decisions are consumed in order per symbol, so a replay of a
    recorded session produces the same signals the live bot produced.
    """

    name = "grok_replay"

    def __init__(
        self,
        decisions: Mapping[str, Sequence[TradingDecision]] | None = None,
        *,
        risk: RiskConfig | None = None,
        stop_when_exhausted: bool = True,
        **_ignored: object,
    ) -> None:
        super().__init__()
        self.risk = risk or RiskConfig()
        self.stop_when_exhausted = stop_when_exhausted
        self._queues: dict[str, deque[TradingDecision]] = defaultdict(deque)
        for symbol, items in (decisions or {}).items():
            self._queues[symbol.upper()].extend(items)
        self.consumed = 0

    # -- construction -------------------------------------------------------
    @classmethod
    def from_audit_rows(
        cls,
        rows: Iterable[Mapping[str, Any]],
        *,
        risk: RiskConfig | None = None,
    ) -> "RecordedDecisionStrategy":
        """Build the strategy from audit-store rows (newest first or oldest first)."""
        grouped: dict[str, list[TradingDecision]] = defaultdict(list)
        for row in rows:
            decision = _decision_from_row(row)
            if decision is None:
                continue
            grouped[str(row.get("symbol") or decision.symbol).upper()].append(decision)
        for items in grouped.values():
            items.reverse()  # the audit store returns newest first
        return cls(grouped, risk=risk)

    @classmethod
    def from_json_file(
        cls, path: str | Path, *, risk: RiskConfig | None = None
    ) -> "RecordedDecisionStrategy":
        """Build the strategy from a JSON file of recorded decisions."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = raw.get("decisions", raw) if isinstance(raw, dict) else raw
        rows: list[Mapping[str, Any]] = []
        for entry in entries or []:
            if isinstance(entry, Mapping) and "action" in entry:
                rows.append({"symbol": entry.get("symbol", ""), "raw_response": entry})
            elif isinstance(entry, Mapping):
                rows.append(entry)
        return cls.from_audit_rows(rows, risk=risk)

    # -- strategy -----------------------------------------------------------
    def on_book(self, context: StrategyContext) -> Signal:
        """Return the next recorded decision for this symbol."""
        symbol = context.book.token_id
        queue = self._queues.get(symbol.upper())
        if not queue:
            return Signal(
                action=Action.HOLD,
                token_id=symbol,
                reason="no recorded decision for this symbol",
                strategy=self.name,
            )
        decision = queue.popleft()
        self.consumed += 1
        snapshot = snapshot_from_book(context.book, context.portfolio)
        return screen_decision(decision, snapshot, self.risk)

    @property
    def remaining(self) -> int:
        """Number of recorded decisions that were not replayed yet."""
        return sum(len(queue) for queue in self._queues.values())


def _normalize_position(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Bring a recorded payload onto the current percent contract.

    Rows written before the percent contract stored ``suggested_position_pct``
    as a *fraction* of the bankroll (the old schema capped it at ``1.0``).
    They are converted here, so replaying them reproduces the position size
    that was recorded instead of a hundred times smaller one.

    The conversion is the very same one the live parser uses
    (:func:`grokbot.llm.schema.legacy_position_to_percent`), so a payload
    cannot mean one thing when it is traded and another thing when it is
    replayed.
    """
    data = dict(payload)
    if "position_percent" in data:
        return data
    legacy = data.get(LEGACY_POSITION_KEY)
    if legacy is None:
        return data
    try:
        value = float(legacy)
    except (TypeError, ValueError):
        return data
    data.pop(LEGACY_POSITION_KEY, None)
    data["position_percent"] = legacy_position_to_percent(value)
    return data


def _decision_from_row(row: Mapping[str, Any]) -> TradingDecision | None:
    """Extract a :class:`TradingDecision` from an audit row (never raises)."""
    raw = row.get("raw_response")
    payload: Any = None
    if isinstance(raw, str) and raw.strip():
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
    elif isinstance(raw, Mapping):
        payload = dict(raw)
    if payload is None:
        payload = {key: row.get(key) for key in ("action", "symbol") if row.get(key)}
        payload.setdefault("confidence", 0.0)
        payload.setdefault("position_percent", 0.0)
        payload.setdefault("stop_loss", None)
        payload.setdefault("take_profit", None)
        payload.setdefault("rationale", "")
        payload.setdefault("time_horizon", "")
    if not isinstance(payload, Mapping):
        return None
    try:
        return TradingDecision.from_dict(_normalize_position(payload))
    except DecisionError as exc:
        logger.warning("skipping unparsable recorded decision: %s", exc)
        return None


__all__ = [
    "GrokStrategy",
    "RecordedDecisionStrategy",
    "snapshot_from_book",
]
