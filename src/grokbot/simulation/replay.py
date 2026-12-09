"""Replay of recorded decisions.

The replay answers the question *"what would the deterministic risk and
execution chain have done with the decisions the model actually made?"* -
without calling the model again and without spending a token.

The input is a list of recorded decisions (from the audit store) and a stream
of order books (from the market-data recorder).  The decisions are consumed in
recorded order, one per book, and are screened with exactly the same
deterministic rules the live loop uses.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from ..config import Settings
from ..logging_setup import get_logger
from ..models import OrderBook
from ..strategy.grok_strategy import RecordedDecisionStrategy
from .backtest import BacktestEngine, BacktestResult

logger = get_logger("replay")


def replay_decisions(
    settings: Settings,
    books: Iterable[OrderBook],
    decisions: Sequence[Mapping[str, Any]],
    *,
    symbol: str | None = None,
    seed: int = 7,
    start_equity: float | None = None,
) -> BacktestResult:
    """Replay recorded decisions through the deterministic trading chain.

    Args:
        settings: Configuration (risk limits, execution settings).
        books: The recorded order books to replay.
        decisions: Recorded decisions (audit rows or raw decision dicts).
        symbol: Restrict the replay to a single symbol.
        seed: Seed of the paper broker.
        start_equity: Starting equity (defaults to ``settings.risk.bankroll``).

    Returns:
        The backtest result of the replay.
    """
    rows = _normalise_rows(decisions)
    if symbol:
        wanted = symbol.upper()
        rows = [row for row in rows if str(row.get("symbol", "")).upper() == wanted]
    strategy = RecordedDecisionStrategy.from_audit_rows(rows, risk=settings.risk)
    engine = BacktestEngine(
        settings,
        strategy,
        seed=seed,
        start_equity=start_equity if start_equity is not None else settings.risk.bankroll,
    )
    result = engine.run(books)
    result.config["replayed_decisions"] = len(rows)
    result.config["consumed_decisions"] = strategy.consumed
    result.config["remaining_decisions"] = strategy.remaining
    return result


def _normalise_rows(decisions: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Accept both audit rows and bare decision dicts."""
    rows: list[Mapping[str, Any]] = []
    for entry in decisions:
        if not isinstance(entry, Mapping):
            continue
        if "action" in entry and "raw_response" not in entry:
            rows.append({"symbol": entry.get("symbol", ""), "raw_response": dict(entry)})
        else:
            rows.append(entry)
    return rows


__all__ = ["replay_decisions"]
