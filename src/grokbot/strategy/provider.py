"""Structural contracts between the strategy layer and the decision runtime.

The strategy layer must not import the decision runtime: the decision engine
is an *implementation* of "something that can turn a snapshot into a signal",
and the runtime in turn drags the whole LLM/HTTP stack along.  Expressing the
dependency as a :class:`~typing.Protocol` keeps the direction of the arrow
pointing the right way - the runtime implements the contract, the strategy
only consumes it.

The concrete implementations live elsewhere:

* :class:`grokbot.decision.DecisionEngine` implements :class:`DecisionProvider`,
* :class:`grokbot.marketdata.snapshot.SnapshotBuilder` implements
  :class:`SnapshotFactory`.

Both are injected by the composition root (``grokbot.app`` / ``grokbot.cli``).
"""
from __future__ import annotations

from typing import Protocol

from ..models import MarketSnapshot, OrderBook, Portfolio
from .base import Signal


class DecisionOutcomeProtocol(Protocol):
    """The part of a decision outcome the strategy layer reads."""

    #: The screened signal (``None`` when the decision could not be made).
    signal: Signal | None
    #: Why the decision failed (empty string on success).
    error: str


class DecisionProvider(Protocol):
    """Turns market state into a screened signal."""

    def decide(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
        portfolio: Portfolio | None = None,
    ) -> DecisionOutcomeProtocol:
        """Return the outcome of one decision cycle (never raises)."""
        ...


class SnapshotFactory(Protocol):
    """Builds the market snapshot a decision is based on."""

    def build(
        self,
        symbol: str,
        book: OrderBook | None = None,
        portfolio: Portfolio | None = None,
    ) -> MarketSnapshot:
        """Return the snapshot of ``symbol``."""
        ...


__all__ = [
    "DecisionOutcomeProtocol",
    "DecisionProvider",
    "SnapshotFactory",
]
