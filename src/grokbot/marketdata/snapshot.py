"""Market snapshot construction (infrastructure layer).

The snapshot is the *context* the model reasons about: order book, candles,
technical indicators, news digest, sentiment and the current position.

Building it is an infrastructure job - it reads candles and news and never
calls the model - so it lives here rather than in the decision runtime.  That
keeps the strategy layer (which only needs "something that can build a
snapshot") free of a dependency on the decision engine.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from ..features.indicators import compute_indicators
from ..logging_setup import get_logger
from ..models import MarketSnapshot, OrderBook, Portfolio

logger = get_logger("marketdata.snapshot")


class SnapshotBuilder:
    """Builds a :class:`MarketSnapshot` for one symbol.

    The builder is deliberately tolerant: a missing indicator set, an empty
    news digest or an absent position produce an empty section instead of an
    error, because a partial snapshot is still worth reasoning about.
    """

    def __init__(
        self,
        *,
        candles_provider: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        news_provider: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        sentiment_provider: Callable[[str], Mapping[str, Any]] | None = None,
        candle_limit: int = 100,
    ) -> None:
        self.candles_provider = candles_provider
        self.news_provider = news_provider
        self.sentiment_provider = sentiment_provider
        self.candle_limit = candle_limit

    def build(
        self,
        symbol: str,
        book: OrderBook | None = None,
        portfolio: Portfolio | None = None,
    ) -> MarketSnapshot:
        """Assemble the snapshot of ``symbol``."""
        snapshot = MarketSnapshot(symbol=symbol)
        if book is not None:
            snapshot.timestamp = book.timestamp
            snapshot.bid = book.best_bid
            snapshot.ask = book.best_ask
            snapshot.price = book.mid or book.best_bid or book.best_ask

        candles = self._candles(symbol)
        snapshot.candles = list(candles[-20:])
        snapshot.indicators = compute_indicators(candles) if candles else {}

        if self.news_provider is not None:
            try:
                snapshot.news = [dict(item) for item in self.news_provider(symbol)]
            except Exception as exc:  # noqa: BLE001 - news must never break the cycle
                logger.warning("news lookup failed for %s: %s", symbol, exc)
        if self.sentiment_provider is not None:
            try:
                snapshot.sentiment = dict(self.sentiment_provider(symbol))
            except Exception as exc:  # noqa: BLE001 - sentiment must never break the cycle
                logger.warning("sentiment lookup failed for %s: %s", symbol, exc)

        if portfolio is not None:
            position = portfolio.positions.get(symbol)
            if position is not None:
                snapshot.position = {
                    "size": float(position.size),
                    "avg_price": float(position.avg_price),
                    "last_mark": float(position.last_mark) if position.last_mark else None,
                    "unrealized_pnl": float(position.unrealized_pnl),
                }
        return snapshot

    def _candles(self, symbol: str) -> list[Mapping[str, Any]]:
        """Fetch the candles of ``symbol`` (empty list on failure)."""
        if self.candles_provider is None:
            return []
        try:
            candles = list(self.candles_provider(symbol))
        except Exception as exc:  # noqa: BLE001 - a failed fetch is not fatal
            logger.warning("candle lookup failed for %s: %s", symbol, exc)
            return []
        return candles[-self.candle_limit :]


__all__ = ["SnapshotBuilder"]
