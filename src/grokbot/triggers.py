"""Trigger control: when is the decision engine allowed to think?

The model is expensive and slow, so it must not be called on every market-data
update.  The gate combines four trigger families and then applies two
throttles:

Trigger families
----------------
``timer``      a periodic evaluation (``triggers.interval_s``),
``price``      the price moved more than ``event_price_move_pct`` relative to
               the price of roughly ``triggers.price_lookback_s`` ago,
``volatility`` the ATR spiked beyond ``event_atr_spike`` times its average,
``news``       a relevant news item arrived,
``pnl``        an open position moved by ``position_pnl_threshold_pct``.

Throttles
---------
``debounce``   no more than one evaluation per symbol and
               ``triggers.min_eval_interval_s``,
``rate limit`` no more than ``triggers.max_evaluations_per_hour`` evaluations
               in total.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import TriggerConfig
from .logging_setup import get_logger

logger = get_logger("triggers")

#: How long a recorded price stays in the per-symbol history (seconds).
PRICE_HISTORY_S = 300.0

#: How far back the price-move baseline is taken from (seconds).
PRICE_LOOKBACK_S = 60.0


@dataclass
class TriggerState:
    """Per-symbol bookkeeping of the gate."""

    last_evaluation: float = 0.0
    last_price: float | None = None
    last_atr: float | None = None
    average_atr: float | None = None
    evaluations: int = 0
    suppressed: int = 0
    #: Timestamped ``(monotonic, price)`` samples, newest last.
    price_history: deque[tuple[float, float]] = field(default_factory=deque, repr=False)


@dataclass
class TriggerVerdict:
    """Why an evaluation was (not) triggered."""

    triggered: bool
    reason: str = ""
    family: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.triggered


class TriggerGate:
    """Decides when the decision engine may run."""

    def __init__(
        self,
        config: TriggerConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._clock = clock
        self._states: dict[str, TriggerState] = {}
        self._evaluations: deque[float] = deque()
        self.total_evaluations = 0
        self.total_suppressed = 0

    # -- public API --------------------------------------------------------
    def state(self, symbol: str) -> TriggerState:
        """Return (and create) the bookkeeping state of ``symbol``."""
        if symbol not in self._states:
            self._states[symbol] = TriggerState()
        return self._states[symbol]

    def should_evaluate(
        self,
        symbol: str,
        *,
        price: float | None = None,
        atr: float | None = None,
        has_news: bool = False,
        pnl_pct: float = 0.0,
    ) -> TriggerVerdict:
        """Return whether an evaluation should happen for ``symbol`` now."""
        if not self.config.enabled:
            return TriggerVerdict(False, "triggers disabled")

        state = self.state(symbol)
        now = self._clock()

        # -- throttle: hourly budget ---------------------------------------
        cutoff = now - 3600.0
        while self._evaluations and self._evaluations[0] < cutoff:
            self._evaluations.popleft()
        if len(self._evaluations) >= self.config.max_evaluations_per_hour:
            self._suppress(state, "hourly evaluation budget exhausted")
            return TriggerVerdict(False, "hourly evaluation budget exhausted")

        # -- throttle: debounce --------------------------------------------
        since_last = now - state.last_evaluation
        if state.last_evaluation and since_last < self.config.min_eval_interval_s:
            self._suppress(state, "debounce")
            return TriggerVerdict(
                False, f"debounce: {since_last:.1f}s since the last evaluation"
            )

        # -- trigger families ------------------------------------------------
        family, reason = self._family(symbol, state, now, price, atr, has_news, pnl_pct)
        if family is None:
            self._suppress(state, "no trigger")
            return TriggerVerdict(False, "no trigger fired")

        return TriggerVerdict(True, reason, family)

    def mark_evaluated(self, symbol: str) -> None:
        """Record that an evaluation happened for ``symbol``."""
        state = self.state(symbol)
        now = self._clock()
        state.last_evaluation = now
        state.evaluations += 1
        self._evaluations.append(now)
        self.total_evaluations += 1

    def note_price(self, symbol: str, price: float | None) -> None:
        """Append the latest price of ``symbol`` to its price history.

        The history keeps roughly the last :data:`PRICE_HISTORY_S` seconds and
        is the basis of the price-move trigger, which compares the current
        price with the price of about :data:`PRICE_LOOKBACK_S` seconds ago.
        """
        if price is None:
            return
        state = self.state(symbol)
        state.last_price = price
        now = self._clock()
        history = state.price_history
        history.append((now, price))
        cutoff = now - PRICE_HISTORY_S
        while history and history[0][0] < cutoff:
            history.popleft()

    def stats(self) -> dict[str, Any]:
        """Return a summary of the gate's counters."""
        return {
            "total_evaluations": self.total_evaluations,
            "total_suppressed": self.total_suppressed,
            "symbols": {
                symbol: {
                    "evaluations": state.evaluations,
                    "suppressed": state.suppressed,
                    "last_price": state.last_price,
                }
                for symbol, state in self._states.items()
            },
        }

    # -- internals ---------------------------------------------------------
    def _price_baseline(self, state: TriggerState, now: float) -> float | None:
        """Return the price the move is measured against.

        The baseline is the price of about :data:`PRICE_LOOKBACK_S` seconds
        ago.  When the history does not reach back that far yet, the oldest
        known price is used instead.
        """
        history = state.price_history
        if not history:
            return None
        cutoff = now - PRICE_LOOKBACK_S
        baseline: float | None = None
        for timestamp, price in history:
            if timestamp <= cutoff:
                baseline = price
            else:
                break
        if baseline is None:
            baseline = history[0][1]
        return baseline

    def _family(
        self,
        symbol: str,
        state: TriggerState,
        now: float,
        price: float | None,
        atr: float | None,
        has_news: bool,
        pnl_pct: float,
    ) -> tuple[str | None, str]:
        """Return the trigger family that fired (and why)."""
        # Timer.
        if not state.last_evaluation:
            return "timer", "first evaluation"
        if now - state.last_evaluation >= self.config.interval_s:
            return "timer", "periodic interval elapsed"

        # Price move: compared against the price of ~PRICE_LOOKBACK_S ago.
        if price is not None:
            baseline = self._price_baseline(state, now)
            if baseline and baseline > 0:
                move = abs(price - baseline) / baseline
                if move >= self.config.event_price_move_pct:
                    state.last_price = price
                    return "price", f"price moved {move:.2%}"

        # Volatility spike.
        if atr is not None and atr > 0:
            average = state.average_atr
            if average and atr >= average * self.config.event_atr_spike:
                return "volatility", f"ATR spike {atr:.6g} vs average {average:.6g}"
            if average is None:
                state.average_atr = atr
            else:
                state.average_atr = average * 0.9 + atr * 0.1

        # News.
        if has_news and self.config.event_news:
            return "news", "relevant news item arrived"

        # Position P&L.
        if abs(pnl_pct) >= self.config.position_pnl_threshold_pct:
            return "pnl", f"position P&L {pnl_pct:+.2%}"

        return None, ""

    def _suppress(self, state: TriggerState, reason: str) -> None:
        """Record a suppressed evaluation."""
        state.suppressed += 1
        self.total_suppressed += 1
        logger.debug("evaluation suppressed (%s)", reason)


__all__ = ["TriggerGate", "TriggerState", "TriggerVerdict"]
