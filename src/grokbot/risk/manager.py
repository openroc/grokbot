"""Risk management.

Two layers:

``RiskManager``
    Portfolio-level controls: position sizing, per-market and total exposure
    caps, daily-loss and drawdown circuit breakers, order-rate limits.

``GuardSet``
    Order-hygiene controls applied to every order before it is sent:
    kill switch, duplicate-order suppression, tick rounding, price band
    checks and minimum/maximum size checks.

Both layers fail *closed*: when a limit is breached the action is rejected
with a :class:`~grokbot.errors.RiskViolation` instead of being silently
resized.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..config import RiskConfig
from ..errors import RiskViolation
from ..logging_setup import get_logger
from ..models import Fill, Order, OrderBook, Portfolio, Side
from ..strategy.base import Action, Signal

logger = get_logger("risk")

ZERO = Decimal(0)


@dataclass
class RiskDecision:
    """Outcome of a risk evaluation."""

    approved: bool
    size: Decimal = ZERO
    reason: str = ""
    rule: str = ""
    context: dict[str, Any] = field(default_factory=dict)

    def reject(self, rule: str, reason: str, **context: Any) -> "RiskDecision":
        self.approved = False
        self.rule = rule
        self.reason = reason
        self.context.update(context)
        return self


class RiskManager:
    """Portfolio-level risk controls and position sizing."""

    def __init__(self, config: RiskConfig, portfolio: Portfolio, *, clock=time.time) -> None:
        self.config = config
        self.portfolio = portfolio
        self._clock = clock
        self._order_times: deque[float] = deque()
        #: Orders placed during the current trading day.  This counter is
        #: independent of ``_order_times`` (which only holds the last minute)
        #: and is reset exclusively by :meth:`_roll_day`.
        self._orders_today: int = 0
        self._day_start_equity: float | None = None
        self._peak_equity: float | None = None
        self._day_key: str | None = None
        self.violations: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []
        #: Quantity grid per symbol as reported by the exchange (``LOT_SIZE``).
        #: When a symbol is unknown the configured ``risk.size_quantum`` is
        #: used instead.
        self.step_sizes: dict[str, Decimal] = {}
        # Capture the opening equity of the trading day right away, so that a
        # loss that happens before the first check is still measured correctly.
        self._roll_day()

    # -- exchange filters ---------------------------------------------------
    def set_step_size(self, token_id: str, step: Decimal) -> None:
        """Remember the quantity grid of ``token_id`` reported by the exchange."""
        if step > 0:
            self.step_sizes[token_id] = step

    def step_size_for(self, token_id: str | None) -> Decimal:
        """Return the quantity grid to use for ``token_id``.

        The exchange grid wins over the configured ``risk.size_quantum``: a
        grid that is coarser than the exchange allows would round a valid
        position away (and a grid that is finer than the configured fallback
        only makes the order more precise, never invalid).
        """
        if token_id:
            step = self.step_sizes.get(token_id)
            if step is not None and step > 0:
                return step
        return Decimal(str(self.config.size_quantum))

    # -- equity tracking ----------------------------------------------------
    def _roll_day(self) -> None:
        day = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        if day != self._day_key:
            self._day_key = day
            # The per-minute window and the daily counter are reset together:
            # a new trading day starts with a clean order budget.
            self._order_times.clear()
            self._orders_today = 0
            self._day_start_equity = float(self.portfolio.equity)
            self._peak_equity = self._day_start_equity

    @property
    def peak_equity(self) -> float:
        self._roll_day()
        equity = float(self.portfolio.equity)
        if self._peak_equity is None:
            self._peak_equity = equity
        else:
            self._peak_equity = max(self._peak_equity, equity)
        return self._peak_equity

    @property
    def drawdown(self) -> float:
        """Current drawdown as a positive fraction of the peak equity."""
        peak = self.peak_equity
        if peak <= 0:
            return 0.0
        return max(0.0, (peak - float(self.portfolio.equity)) / peak)

    @property
    def daily_pnl(self) -> float:
        """Realised + unrealised P&L since the start of the trading day."""
        self._roll_day()
        start = self._day_start_equity or float(self.portfolio.equity)
        return float(self.portfolio.equity) - start

    @property
    def daily_loss_fraction(self) -> float:
        start = self._day_start_equity or float(self.portfolio.equity)
        if start <= 0:
            return 0.0
        return max(0.0, -self.daily_pnl / start)

    @property
    def total_exposure(self) -> float:
        """Gross market value of open positions, as a fraction of equity.

        The exposure is *gross*: long and short positions are added up
        instead of netted out.  A hedged book still carries risk, so the
        total-exposure limit must see the full notional.
        """
        equity = float(self.portfolio.equity)
        if equity <= 0:
            return 1.0
        return float(self._gross_market_value()) / equity

    def market_exposure(self, token_id: str) -> float:
        equity = float(self.portfolio.equity)
        if equity <= 0:
            return 1.0
        position = self.portfolio.positions.get(token_id)
        if position is None or position.size == 0:
            return 0.0
        mark = position.last_mark or position.avg_price
        if mark is None or mark <= 0:
            return 0.0
        return float(abs(position.size) * mark) / equity

    def _gross_market_value(self) -> Decimal:
        """Total notional of all open positions (absolute size * mark)."""
        total = ZERO
        for position in self.portfolio.positions.values():
            if position.size == 0:
                continue
            mark = position.last_mark or position.avg_price
            if mark is None or mark <= 0:
                continue
            total += abs(position.size) * mark
        return total

    # -- order-rate limits --------------------------------------------------
    def register_order(self) -> None:
        self._roll_day()
        self._order_times.append(self._clock())
        self._orders_today += 1

    @property
    def orders_today(self) -> int:
        """Number of orders placed during the current trading day."""
        self._roll_day()
        return self._orders_today

    @property
    def orders_last_minute(self) -> int:
        self._roll_day()
        cutoff = self._clock() - 60.0
        while self._order_times and self._order_times[0] < cutoff:
            self._order_times.popleft()
        return len(self._order_times)

    # -- portfolio updates --------------------------------------------------
    def apply_fill(self, fill: Fill) -> None:
        """Update cash and position state after a fill (avg-cost accounting).

        The average price of a position is only changed when the position is
        *opened*, *increased* or *flipped*.  A partial reduction leaves the
        average price untouched - mixing the exit price into the average of
        the remaining size would shift every later stop-loss calculation.
        """
        position = self.portfolio.position(fill.token_id)
        size = fill.size
        price = fill.price

        if fill.side is Side.BUY:
            if position.size >= 0:
                total_cost = position.avg_price * position.size + price * size
                position.size += size
                position.avg_price = (total_cost / position.size) if position.size else price
            else:
                cover = min(size, -position.size)
                realized = (position.avg_price - price) * cover
                position.realized_pnl += realized
                self.portfolio.realized_pnl += realized
                position.size += size
                if position.size == 0:
                    position.avg_price = ZERO
                elif position.size > 0:
                    # The position flipped from short to long: the residual
                    # opens a new long at the fill price.
                    position.avg_price = price
            self.portfolio.cash -= size * price + fill.fee
        else:
            if position.size <= 0:
                total_cost = position.avg_price * abs(position.size) + price * size
                position.size -= size
                position.avg_price = (total_cost / abs(position.size)) if position.size else price
            else:
                close = min(size, position.size)
                realized = (price - position.avg_price) * close
                position.realized_pnl += realized
                self.portfolio.realized_pnl += realized
                position.size -= size
                if position.size == 0:
                    position.avg_price = ZERO
                elif position.size < 0:
                    # The position flipped from long to short: the residual
                    # opens a new short at the fill price.
                    position.avg_price = price
            self.portfolio.cash += size * price - fill.fee

        self.portfolio.fees_paid += fill.fee

    # -- sizing -------------------------------------------------------------
    def market_headroom(self, *, side: Side, price: Decimal, token_id: str) -> Decimal:
        """Largest position size (in shares) the per-market limit still allows.

        The limit is expressed as a *market value* (fraction of equity).  A
        trade that increases the position may only use the headroom that is
        left.

        This bot trades spot: a sell can only *reduce* an existing long
        position, it can never open a short.  The headroom of a sell is
        therefore the size of the long position that may be closed - zero
        when there is nothing to sell.
        """
        equity = self.portfolio.equity
        if equity <= 0 or price <= 0:
            return ZERO
        position = self.portfolio.positions.get(token_id)
        if side is Side.SELL:
            if position is None or position.size <= 0:
                return ZERO
            return position.size
        cap_value = equity * Decimal(str(self.config.max_position_per_market))
        cap_shares = cap_value / price
        current = abs(position.size) if position is not None else ZERO
        return max(ZERO, cap_shares - current)

    def size_order(
        self,
        *,
        side: Side,
        price: Decimal,
        token_id: str,
        weight: float = 1.0,
        depth: Decimal | None = None,
    ) -> Decimal:
        """Compute the number of shares for a trade.

        For a **buy** the requested size comes from two independent limits:

        * the *target notional* - ``weight`` is the fraction of the bankroll
          the model asked for, so the target notional is
          ``equity * weight``;
        * the *risk budget* - the capital that may be lost on the trade is
          ``equity * risk_per_trade``; with a stop at ``max_price_deviation``
          away from the entry that supports
          ``equity * risk_per_trade / stop_distance`` shares.

        The smaller of the two wins.  The result is then capped by

        * the per-market exposure limit,
        * the visible liquidity (``depth``) times ``max_book_participation`` -
          an order that swallows the book pays far more than the touch price,
        * the per-order size limit,
        * the available cash (buys only).

        For a **sell** the order reduces an existing long position: the
        de-risking trade is sized by the position itself and the risk budget
        does not apply (a sell cannot add risk).
        """
        equity = self.portfolio.equity
        if equity <= 0 or price <= 0:
            return ZERO

        weight = max(0.0, min(1.0, float(weight)))
        stop_distance = max(Decimal(str(self.config.max_price_deviation)) * price, Decimal("0.01"))

        if side is Side.SELL:
            position = self.portfolio.positions.get(token_id)
            if position is None or position.size <= 0:
                return ZERO
            shares = position.size
        else:
            risk_amount = equity * Decimal(str(self.config.risk_per_trade))
            risk_shares = risk_amount / stop_distance
            target_shares = equity * Decimal(str(weight)) / price
            shares = min(target_shares, risk_shares)

        # Cap by per-market exposure limit.
        shares = min(shares, self.market_headroom(side=side, price=price, token_id=token_id))

        # Cap by the visible liquidity: never take more than
        # ``max_book_participation`` of the resting size we can see.
        if depth is not None and depth > 0:
            shares = min(
                shares,
                depth * Decimal(str(self.config.max_book_participation)),
            )

        # Cap by order size limits.
        shares = min(shares, Decimal(str(self.config.max_order_size)))
        shares = max(ZERO, shares)

        if side is Side.BUY:
            reserve = self.portfolio.cash * Decimal(str(self.config.min_cash_reserve))
            spendable = max(ZERO, self.portfolio.cash - reserve)
            shares = min(shares, spendable / price)

        return _quantize_size(shares, self.step_size_for(token_id))

    # -- limit checks -------------------------------------------------------
    def check_limits(self, *, reducing: bool = False) -> None:
        """Raise if a portfolio-level limit is breached.

        Args:
            reducing: ``True`` when the order *reduces* the risk of the
                account (closing a long, covering a short).  De-risking
                orders are always allowed: a circuit breaker must never lock
                the bot into the position that triggered it.
        """
        self._roll_day()
        if not reducing:
            if self.daily_loss_fraction > self.config.max_daily_loss:
                raise RiskViolation(
                    "max_daily_loss",
                    f"daily loss {self.daily_loss_fraction:.2%} exceeds limit {self.config.max_daily_loss:.2%}",
                    context={"daily_pnl": self.daily_pnl},
                )
            if self.drawdown > self.config.max_drawdown:
                raise RiskViolation(
                    "max_drawdown",
                    f"drawdown {self.drawdown:.2%} exceeds limit {self.config.max_drawdown:.2%}",
                    context={"drawdown": self.drawdown},
                )
            if self.total_exposure > self.config.max_total_exposure:
                raise RiskViolation(
                    "max_total_exposure",
                    f"total exposure {self.total_exposure:.2%} exceeds limit {self.config.max_total_exposure:.2%}",
                    context={"exposure": self.total_exposure},
                )
        # The daily budget is checked *before* the per-minute budget: the
        # per-minute window slides, so a burst of orders would otherwise trip
        # the minute limit long before the daily limit can ever be reached.
        if self.orders_today >= self.config.max_orders_per_day:
            raise RiskViolation(
                "max_orders_per_day",
                f"{self.orders_today} orders today (limit {self.config.max_orders_per_day})",
            )
        if self.orders_last_minute >= self.config.max_orders_per_minute:
            raise RiskViolation(
                "max_orders_per_minute",
                f"{self.orders_last_minute} orders in the last minute (limit {self.config.max_orders_per_minute})",
            )

    def evaluate(
        self,
        *,
        side: Side,
        price: Decimal,
        token_id: str,
        size: Decimal,
        weight: float = 1.0,
    ) -> RiskDecision:
        """Run every portfolio-level check for a proposed order."""
        decision = RiskDecision(approved=True, size=size)
        position = self.portfolio.positions.get(token_id)
        position_size = position.size if position is not None else ZERO

        # A sell reduces an existing long position; a buy covers an existing
        # short.  Both are de-risking trades and stay allowed while the
        # portfolio-level circuit breakers are tripped.
        reducing = (side is Side.SELL and position_size > 0) or (
            side is Side.BUY and position_size < 0
        )

        try:
            self.check_limits(reducing=reducing)
        except RiskViolation as exc:
            decision.reject(exc.rule, str(exc), **exc.context)
            self._record_block(decision)
            return decision

        if size <= 0:
            decision.reject("non_positive_size", "order size must be positive")
            self._record_block(decision)
            return decision

        equity = self.portfolio.equity
        if equity <= 0:
            decision.reject("no_equity", "portfolio equity is not positive")
            self._record_block(decision)
            return decision

        if side is Side.SELL:
            # Spot trading cannot go short: a sell must reduce a long
            # position that actually exists.
            if position_size <= 0:
                decision.reject(
                    "no_position_to_sell",
                    f"cannot sell {token_id}: there is no long position to reduce",
                    position_size=float(position_size),
                )
                self._record_block(decision)
                return decision
            if size > position_size:
                decision.reject(
                    "sell_exceeds_position",
                    f"sell size {size} exceeds the long position of {position_size}",
                    position_size=float(position_size),
                )
                self._record_block(decision)
                return decision

        if side is Side.BUY:
            reserve = self.portfolio.cash * Decimal(str(self.config.min_cash_reserve))
            spendable = self.portfolio.cash - reserve
            if size * price > spendable:
                decision.reject(
                    "min_cash_reserve",
                    f"order cost {size * price:.2f} exceeds spendable cash {spendable:.2f}",
                )
                self._record_block(decision)
                return decision

        # Per-market exposure limit, checked symmetrically for both sides: a
        # short position occupies the same budget as a long one.
        headroom = self.market_headroom(side=side, price=price, token_id=token_id)
        if size > headroom:
            limit = equity * Decimal(str(self.config.max_position_per_market))
            decision.reject(
                "max_position_per_market",
                f"order size {size} exceeds the per-market headroom {headroom:.2f} "
                f"(limit {limit:.2f})",
                headroom=headroom,
                limit=limit,
            )
            self._record_block(decision)
            return decision

        if not reducing:
            gross = self._gross_market_value()
            if side is Side.BUY:
                projected_exposure_value = gross + size * price
            else:
                projected_exposure_value = max(ZERO, gross - size * price)
            exposure_limit = equity * Decimal(str(self.config.max_total_exposure))
            if projected_exposure_value > exposure_limit:
                decision.reject(
                    "max_total_exposure",
                    f"exposure {projected_exposure_value:.2f} would exceed {exposure_limit:.2f}",
                )
                self._record_block(decision)
                return decision

            # ``max_leverage`` caps the gross notional of the account
            # relative to the equity (1.0 == spot, no leverage).
            leverage_limit = equity * Decimal(str(self.config.max_leverage))
            if projected_exposure_value > leverage_limit:
                decision.reject(
                    "max_leverage",
                    f"gross exposure {projected_exposure_value:.2f} would exceed "
                    f"{leverage_limit:.2f} (max_leverage {self.config.max_leverage})",
                )
                self._record_block(decision)
                return decision

        return decision

    def _record_block(self, decision: RiskDecision) -> None:
        record = {"rule": decision.rule, "reason": decision.reason, "ts": self._clock()}
        self.blocks.append(record)
        logger.warning("risk block [%s] %s", decision.rule, decision.reason)

    # -- defensive stops ----------------------------------------------------
    def stop_loss_signals(self, prices: dict[str, Decimal]) -> list[Signal]:
        """Close positions whose unrealised loss exceeds the stop threshold.

        The fixed-fractional sizing assumes the position is closed at the
        planned stop distance.  Nothing on the exchange enforces that, so the risk
        manager checks every open position on every update and asks the
        execution engine to flatten it when the loss grows beyond
        ``risk.stop_loss_pct`` of the portfolio equity.
        """
        equity = float(self.portfolio.equity)
        if equity <= 0:
            return []
        threshold = equity * float(self.config.stop_loss_pct)
        signals: list[Signal] = []
        for token_id, position in self.portfolio.positions.items():
            if position.size == 0:
                continue
            mark = prices.get(token_id) or position.last_mark
            if mark is None or mark <= 0:
                continue
            pnl = (mark - position.avg_price) * position.size
            if pnl < 0 and abs(pnl) >= threshold:
                signals.append(
                    Signal(
                        action=Action.CLOSE,
                        token_id=token_id,
                        price=mark,
                        market_id=position.market_id,
                        reason=f"stop loss: unrealised P&L {pnl:.2f} exceeds {threshold:.2f}",
                        strategy="risk_stop",
                        metadata={"unrealised_pnl": float(pnl), "threshold": threshold},
                    )
                )
        return signals


def _quantize_size(shares: Decimal, quantum: Decimal | float = 0.01) -> Decimal:
    """Round a size down to the given quantum (never rounds up)."""
    if shares <= 0:
        return ZERO
    step = Decimal(str(quantum))
    if step <= 0:
        return shares
    return (shares / step).to_integral_value(rounding="ROUND_DOWN") * step


__all__ = ["RiskManager", "RiskDecision"]
