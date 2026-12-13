"""Execution engine.

The engine is the only component that may talk to a broker.  It enforces the
full safety chain for every order:

1. the signal must be actionable,
2. the order is sized by the risk manager,
3. the order passes the pre-trade guards (kill switch, duplicates, price band,
   size bounds),
4. the portfolio-level risk limits are re-checked immediately before sending,
5. the order is submitted with a stable idempotency key and retried on
   transient failures only,
6. the resulting fills are applied to the portfolio,
7. consecutive failures trip the kill switch.

Every rejection is reported as an :class:`ExecutionResult` with the rule that
blocked it - nothing is silently swallowed.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from ..config import Settings
from ..errors import ApiError, AuthError, GrokBotError, RiskViolation, TransportError
from ..logging_setup import get_logger
from ..models import Fill, Order, OrderBook, OrderStatus, Side
from ..monitoring import ErrorMonitor
from ..risk.guards import GuardSet
from ..risk.manager import RiskManager
from ..strategy.base import Action, Signal
from .broker import Broker, OrderAck

logger = get_logger("execution")


@dataclass
class ExecutionResult:
    """Outcome of one execution attempt."""

    ok: bool = False
    reason: str = ""
    rule: str = ""
    order: Order | None = None
    ack: OrderAck | None = None
    fills: list[Fill] = field(default_factory=list)
    attempts: int = 0
    context: dict[str, Any] = field(default_factory=dict)

    @property
    def filled_size(self) -> Decimal:
        return sum((f.size for f in self.fills), Decimal(0))


class ExecutionEngine:
    """Turns signals into orders, safely."""

    def __init__(
        self,
        broker: Broker,
        risk_manager: RiskManager,
        guards: GuardSet,
        monitor: ErrorMonitor,
        settings: Settings,
        *,
        sleep=time.sleep,
        wait_for_fills: bool = True,
    ) -> None:
        self.broker = broker
        self.risk = risk_manager
        self.guards = guards
        self.monitor = monitor
        self.settings = settings
        self._sleep = sleep
        #: When ``True`` an accepted order that does not fill immediately
        #: stays open and its fills are collected asynchronously by
        #: :meth:`poll_open_fills`.  When ``False`` the order is pulled right
        #: away (the venue has no queue to wait for).  The engine never
        #: blocks the trading loop in either mode.
        self.wait_for_fills = wait_for_fills
        self.consecutive_failures = 0
        self.stats = {"submitted": 0, "filled": 0, "rejected": 0, "failed": 0, "blocked": 0}
        #: Fills already applied per order (keeps the accounting idempotent
        #: when an order is polled several times).
        self._applied: dict[str, Decimal] = {}
        #: Wall-clock time at which an order was accepted but not filled.
        self._resting_since: dict[str, float] = {}

    # -- public API --------------------------------------------------------
    def execute(
        self,
        signal: Signal,
        *,
        book: OrderBook | None = None,
        reference_price: Decimal | None = None,
    ) -> ExecutionResult:
        """Execute a signal. Never raises for expected failures."""
        if signal.action is Action.ADJUST_SL_TP:
            # An adjustment re-prices the protective levels of an open
            # position.  It is handled by the trading loop and never becomes
            # an order, so it must not reach the exchange at all.
            return ExecutionResult(
                ok=False,
                reason="ADJUST_SL_TP is an internal adjustment, not an order",
                rule="not_an_order",
            )
        if not signal.is_actionable:
            return ExecutionResult(ok=False, reason=signal.reason or "signal is not actionable", rule="no_action")

        try:
            order = self._build_order(signal, book=book, reference_price=reference_price)
        except RiskViolation as exc:
            self.stats["blocked"] += 1
            return ExecutionResult(ok=False, reason=str(exc), rule=exc.rule)

        reference = reference_price
        if reference is None and book is not None:
            reference = book.mid

        # Mark the position to the current mid before any risk evaluation, so
        # that equity (and therefore the loss/drawdown limits) reflects reality.
        if book is not None and book.mid is not None:
            self.risk.portfolio.position(signal.token_id).last_mark = book.mid

        # Guards (kill switch, duplicates, price band, size).
        # A sell that shrinks an existing long (or a buy that covers a short)
        # is a de-risking trade.  The opening-policy floors (configured
        # minimum size / notional, per-order size cap) must not stop it,
        # otherwise a small position could never be flattened by its
        # protective exit.  The venue's own limits still apply.
        position = self.risk.portfolio.positions.get(order.token_id)
        position_size = position.size if position is not None else Decimal(0)
        reducing = (order.side is Side.SELL and position_size > 0) or (
            order.side is Side.BUY and position_size < 0
        )
        try:
            self.guards.validate(order, reference_price=reference, reducing=reducing)
        except RiskViolation as exc:
            self.stats["blocked"] += 1
            logger.warning("order blocked by guard [%s]: %s", exc.rule, exc)
            return ExecutionResult(ok=False, reason=str(exc), rule=exc.rule, order=order)

        # Portfolio-level limits, evaluated right before sending.
        decision = self.risk.evaluate(
            side=order.side,
            price=order.price,
            token_id=order.token_id,
            size=order.size,
            weight=signal.size_weight,
        )
        if not decision.approved:
            self.stats["blocked"] += 1
            return ExecutionResult(
                ok=False, reason=decision.reason, rule=decision.rule, order=order, context=decision.context
            )

        self.risk.register_order()
        self.guards.mark_sent(order)
        self.guards.register_open(order)
        self.stats["submitted"] += 1

        ack, attempts, error = self._submit_with_retries(order)
        result = ExecutionResult(order=order, ack=ack, attempts=attempts)
        if ack is None:
            self.stats["failed"] += 1
            self.consecutive_failures += 1
            self.monitor.record_error("order_submission", error or "unknown error", token_id=order.token_id)
            if self.consecutive_failures >= self.settings.network.circuit_failure_threshold:
                self.guards.engage_kill_switch(
                    f"{self.consecutive_failures} consecutive order failures"
                )
            self.guards.resolve_open(order.client_order_id)
            result.ok = False
            result.reason = error or "order submission failed"
            result.rule = "order_submission_failed"
            return result

        if not ack.accepted:
            self.stats["rejected"] += 1
            self.monitor.record_error("order_rejected", ack.error, token_id=order.token_id)
            self.guards.resolve_open(order.client_order_id)
            result.ok = False
            result.reason = ack.error or "order rejected"
            result.rule = "order_rejected"
            return result

        self.consecutive_failures = 0
        fills = self._collect_fills(order, ack)
        new_fills = self._apply_new_fills(order.client_order_id, fills)
        result.fills = new_fills
        filled_size = sum((f.size for f in fills), Decimal(0))
        result.ok = filled_size > 0 and filled_size >= order.size
        if result.ok:
            result.reason = ""
            self.stats["filled"] += 1
            self.guards.resolve_open(order.client_order_id)
            self._forget(order.client_order_id)
        elif filled_size > 0:
            result.reason = "partially filled"
            result.rule = "partially_filled"
            self.stats["filled"] += 1
            self._resting_since[order.client_order_id] = time.monotonic()
        else:
            # Accepted but still resting: the fills are collected later by
            # ``poll_open_fills``.  The trading loop is never blocked.
            result.reason = "order accepted, awaiting fills"
            result.rule = "order_resting"
            self._resting_since[order.client_order_id] = time.monotonic()

        if ack.status is OrderStatus.LIVE and not self.wait_for_fills:
            # There is no queue to wait for in the synchronous mode, so the
            # order is pulled right away instead of blocking the loop.
            if self.settings.execution.cancel_on_timeout:
                self.broker.cancel_order(order.client_order_id)
            self.guards.resolve_open(order.client_order_id)
            self._forget(order.client_order_id)
        return result

    def poll_open_fills(self) -> list[Fill]:
        """Collect the fills of orders that are still resting.

        The broker is asked once per open order; whatever has been filled
        since the last call is applied to the portfolio.  Orders that have
        been resting for longer than ``execution.order_timeout_s`` are
        cancelled.  The method never blocks.
        """
        collected: list[Fill] = []
        for client_order_id in list(self.guards.open_orders):
            state = self.broker.get_state(client_order_id)
            if state is None:
                continue
            new_fills = self._apply_new_fills(client_order_id, list(state.fills))
            if new_fills:
                collected.extend(new_fills)
                self.stats["filled"] += 1
                logger.info(
                    "collected %d fill(s) for %s", len(new_fills), client_order_id
                )
            if state.status in (OrderStatus.MATCHED, OrderStatus.CANCELED, OrderStatus.REJECTED):
                self.guards.resolve_open(client_order_id)
                self._forget(client_order_id)
                continue
            since = self._resting_since.get(client_order_id)
            timeout = self.settings.execution.order_timeout_s
            if since is not None and (time.monotonic() - since) >= timeout:
                if self.settings.execution.cancel_on_timeout:
                    try:
                        self.broker.cancel_order(client_order_id)
                    except Exception:  # noqa: BLE001 - best effort
                        logger.exception("failed to cancel resting order %s", client_order_id)
                logger.warning(
                    "cancelling resting order %s after %.0fs", client_order_id, timeout
                )
                self.guards.resolve_open(client_order_id)
                self._forget(client_order_id)
        return collected

    def cancel_all_open(self) -> int:
        """Cancel every open order (used on shutdown / kill switch)."""
        cancelled = 0
        for client_order_id in self.guards.open_orders:
            try:
                if self.broker.cancel_order(client_order_id):
                    cancelled += 1
            except Exception:  # noqa: BLE001 - best effort
                logger.exception("failed to cancel order %s", client_order_id)
            finally:
                self.guards.resolve_open(client_order_id)
                self._forget(client_order_id)
        return cancelled

    # -- internals ---------------------------------------------------------
    def _forget(self, client_order_id: str) -> None:
        """Drop the bookkeeping of a finished order."""
        self._applied.pop(client_order_id, None)
        self._resting_since.pop(client_order_id, None)

    def _apply_new_fills(self, client_order_id: str, fills: list[Fill]) -> list[Fill]:
        """Apply the fills that have not been applied yet (idempotent)."""
        if not fills:
            return []
        skip = self._applied.get(client_order_id, Decimal(0))
        new_fills: list[Fill] = []
        for fill in fills:
            if skip >= fill.size:
                skip -= fill.size
                continue
            take = fill.size - skip
            skip = Decimal(0)
            partial = replace(fill, size=take)
            self.risk.apply_fill(partial)
            new_fills.append(partial)
        self._applied[client_order_id] = self._applied.get(client_order_id, Decimal(0)) + sum(
            (f.size for f in new_fills), Decimal(0)
        )
        return new_fills
    def _build_order(
        self, signal: Signal, *, book: OrderBook | None, reference_price: Decimal | None
    ) -> Order:
        price = signal.price
        if price is None and book is not None:
            price = book.best_ask if signal.action is Action.BUY else book.best_bid
        if price is None:
            raise RiskViolation("no_price", "signal has no price and no book is available")

        price = self.guards.round_price(price, signal.token_id)

        if signal.action is Action.CLOSE:
            position = self.risk.portfolio.positions.get(signal.token_id)
            size = abs(position.size) if position else Decimal(0)
            side = Side.SELL if (position and position.size > 0) else Side.BUY
            if size <= 0:
                raise RiskViolation(
                    "no_position_to_close",
                    f"cannot close {signal.token_id}: there is no open position",
                )
        else:
            side = Side.BUY if signal.action is Action.BUY else Side.SELL
            if side is Side.SELL:
                # Spot trading cannot go short: a sell must reduce a long
                # position that actually exists.
                position = self.risk.portfolio.positions.get(signal.token_id)
                if position is None or position.size <= 0:
                    raise RiskViolation(
                        "no_position_to_sell",
                        f"cannot sell {signal.token_id}: there is no long position to reduce",
                    )
            size = self.risk.size_order(
                side=side,
                price=price,
                token_id=signal.token_id,
                weight=signal.size_weight,
                depth=_visible_depth(book, side),
            )

        # The size precision is defined by the exchange filters (falling back
        # to ``risk.size_quantum``) alone.  Rounding to two decimals here would
        # turn a valid BTC size of 0.003 into 0.00 and make the order
        # unsendable, and re-quantizing with a *different* grid than the risk
        # layer used would drop the size a second time.
        quantum = self.risk.step_size_for(signal.token_id)
        if quantum > 0:
            size = (size / quantum).to_integral_value(rounding="ROUND_DOWN") * quantum
        order = Order(
            token_id=signal.token_id,
            side=side,
            price=price,
            size=size,
            market_id=signal.market_id,
        )
        self.guards.new_client_order_id(order)
        return order

    def _submit_with_retries(self, order: Order) -> tuple[OrderAck | None, int, str]:
        attempts = 0
        last_error = ""
        max_attempts = max(1, self.settings.execution.max_attempts)
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            try:
                ack = self.broker.place_order(order)
                return ack, attempts, ""
            except (TransportError, ApiError) as exc:
                last_error = str(exc)
                logger.warning(
                    "order submission attempt %d/%d failed: %s", attempt, max_attempts, exc
                )
                self.monitor.record_error("order_submission_retry", last_error)
                if attempt < max_attempts:
                    self._sleep(self.settings.execution.retry_backoff_s * attempt)
            except AuthError as exc:
                # Authentication problems are not transient - fail fast.
                return None, attempts, f"authentication error: {exc}"
            except GrokBotError as exc:
                return None, attempts, str(exc)
        return None, attempts, last_error or "order submission failed"

    def _collect_fills(self, order: Order, ack: OrderAck) -> list[Fill]:
        """Read the fills the broker already knows about (never blocks).

        Waiting for a fill inside the trading loop would stall the market-data
        refresh and the stop-loss checks for the whole timeout window, so the
        engine never waits here.  Resting orders are collected later by
        :meth:`poll_open_fills`.
        """
        state = self.broker.get_state(order.client_order_id)
        fills = list(state.fills) if state is not None else []
        if not fills and ack.filled_size > 0:
            fills = [
                Fill(
                    order_client_id=order.client_order_id,
                    token_id=order.token_id,
                    side=order.side,
                    price=ack.avg_price or order.price,
                    size=ack.filled_size,
                    venue="live",
                )
            ]
        return fills


__all__ = ["ExecutionEngine", "ExecutionResult"]


def _visible_depth(book: OrderBook | None, side: Side, levels: int = 3) -> Decimal | None:
    """Resting size we can see on the side we want to trade.

    Only the top levels are counted: deeper liquidity is not reliably
    reachable within a reasonable slippage, so it must not inflate the size.
    """
    if book is None:
        return None
    visible = book.asks[:levels] if side is Side.BUY else book.bids[:levels]
    if not visible:
        return None
    return sum((lvl.size for lvl in visible), Decimal(0))
