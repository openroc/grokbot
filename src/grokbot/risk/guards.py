"""Pre-trade guards (order hygiene).

These checks run on *every* order, immediately before it reaches a broker:

* **kill switch** - a global stop that blocks all new orders,
* **duplicate suppression** - the same order (token/side/price/size) cannot be
  sent twice inside ``duplicate_window_s``,
* **price bounds** - ``0 < price < 1`` and the price must sit within
  ``max_price_deviation`` of the reference price,
* **tick rounding** - prices are rounded to the market tick size,
* **size bounds** - minimum and maximum order size,
* **idempotency** - every order gets a stable ``client_order_id`` that is
  reused across retries so a retry can never create a second order.
"""
from __future__ import annotations

import hashlib
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from ..errors import RiskViolation
from ..logging_setup import get_logger
from ..models import Order

logger = get_logger("guards")


def _fingerprint(token_id: str, side: str, price: Decimal, size: Decimal) -> str:
    raw = f"{token_id}|{side}|{price:.6f}|{size:.4f}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class GuardConfig:
    """Tunables for the guard set."""

    tick_size: Decimal = Decimal("0.01")
    min_size: Decimal = Decimal("0.001")
    max_size: Decimal = Decimal("5")
    max_price_deviation: Decimal = Decimal("0.05")
    duplicate_window_s: float = 60.0
    max_open_orders: int = 8
    # Absolute price bounds.  Crypto/equity venues trade far above 1.0, so the
    # bounds are configurable instead of the old probability range.
    min_price: Decimal = Decimal("0.00000001")
    max_price: Decimal = Decimal("1000000")
    # Per-symbol tick sizes as reported by the exchange.
    tick_sizes: dict[str, Decimal] = field(default_factory=dict)
    # Per-symbol minimum order size (base asset) reported by the exchange.
    min_qtys: dict[str, Decimal] = field(default_factory=dict)
    # Per-symbol minimum order notional (quote asset) reported by the
    # exchange.
    min_notionals: dict[str, Decimal] = field(default_factory=dict)
    # Optional configured floor for the order notional (quote asset).  Zero
    # disables the check; the exchange floor is always enforced.
    min_notional: Decimal = Decimal("0")


class GuardSet:
    """Order-hygiene guards."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        client_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock
        self._client_id_factory = client_id_factory or (lambda: uuid.uuid4().hex)
        self._recent: deque[tuple[float, str, str]] = deque()
        self._kill_switch = False
        self._open_orders: dict[str, Order] = {}
        self.rejected: list[dict[str, Any]] = []

    # -- kill switch --------------------------------------------------------
    @property
    def kill_switch(self) -> bool:
        return self._kill_switch

    def engage_kill_switch(self, reason: str = "") -> None:
        """Stop all new orders (existing orders are cancelled by the engine)."""
        self._kill_switch = True
        logger.error("KILL SWITCH engaged: %s", reason or "no reason given")

    def release_kill_switch(self) -> None:
        """Re-enable trading (explicit operator action only)."""
        self._kill_switch = False
        logger.warning("kill switch released")

    # -- open order tracking ------------------------------------------------
    def register_open(self, order: Order) -> None:
        self._open_orders[order.client_order_id] = order

    def resolve_open(self, client_order_id: str) -> None:
        self._open_orders.pop(client_order_id, None)

    @property
    def open_orders(self) -> dict[str, Order]:
        return dict(self._open_orders)

    def cancel_all_open(self) -> list[str]:
        """Return the ids of all open orders and clear the registry."""
        ids = list(self._open_orders)
        self._open_orders.clear()
        return ids

    # -- checks -------------------------------------------------------------
    def check_kill_switch(self) -> None:
        if self._kill_switch:
            raise RiskViolation("kill_switch", "trading halted by the kill switch")

    def check_duplicate(self, order: Order, *, reducing: bool = False) -> None:
        """Reject an order identical to a recent one inside the duplicate window.

        A *reducing* order is only a duplicate while the earlier identical
        order is still live.  An exit that was already filled or cancelled
        must not be suppressed for the rest of the window, otherwise the
        position stays open and unprotected until the next evaluation.
        """
        self._prune()
        fingerprint = _fingerprint(order.token_id, order.side.value, order.price, order.size)
        for _ts, fp, client_order_id in self._recent:
            if fp != fingerprint:
                continue
            if reducing and client_order_id not in self._open_orders:
                continue
            raise RiskViolation(
                "duplicate_order",
                f"duplicate of a recent order ({order.side.value} {order.token_id} "
                f"@ {order.price} x {order.size})",
            )

    def check_price_bounds(self, order: Order, reference_price: Decimal | None = None) -> None:
        if order.price < self.config.min_price or order.price > self.config.max_price:
            raise RiskViolation(
                "price_out_of_range",
                f"price {order.price} outside [{self.config.min_price}, {self.config.max_price}]",
            )
        tick = self.tick_size_for(order.token_id)
        if tick > 0 and (order.price % tick) != 0:
            raise RiskViolation(
                "price_tick",
                f"price {order.price} is not a multiple of the tick size {tick}",
            )
        if reference_price is not None and reference_price > 0:
            deviation = abs(order.price - reference_price) / reference_price
            if deviation > self.config.max_price_deviation:
                raise RiskViolation(
                    "max_price_deviation",
                    f"price {order.price} deviates {deviation:.2%} from reference "
                    f"{reference_price} (limit {self.config.max_price_deviation:.2%})",
                )

    def check_size(self, order: Order, *, reducing: bool = False) -> None:
        """Check the order size against the configured and exchange limits.

        ``reducing`` marks an order that shrinks an existing position (a
        protective exit or a partial close).  The *opening* policy floors --
        the configured minimum size, the configured minimum notional and the
        per-order size cap -- do not apply to such an order: a position that
        is already open must always be closable, even when its remaining
        notional is far below the opening threshold.  The exchange minimum
        quantity and the exchange minimum notional still apply, because the
        venue enforces them and no local rule can waive them.
        """
        if reducing:
            self._check_reducing_size(order)
            return

        # The minimum size is the stricter of the configured floor and the
        # minimum the exchange accepts for this symbol.  The reason is part of
        # the message so that a blocked order can be traced to the rule that
        # actually stopped it.
        min_qty = self.config.min_size
        exchange_min = self.config.min_qtys.get(order.token_id)
        from_exchange = exchange_min is not None and exchange_min > min_qty
        if from_exchange:
            min_qty = exchange_min  # type: ignore[assignment]
        if order.size < min_qty:
            source = "the exchange minimum" if from_exchange else "the configured minimum"
            raise RiskViolation(
                "min_order_size",
                f"size {order.size} below {source} {min_qty}",
                context={"size": float(order.size), "minimum": float(min_qty)},
            )
        floor = self.config.min_notional
        exchange_floor = self.config.min_notionals.get(order.token_id)
        if exchange_floor is not None and exchange_floor > floor:
            floor = exchange_floor
        if floor > 0:
            notional = order.size * order.price
            if notional < floor:
                raise RiskViolation(
                    "min_order_notional",
                    f"notional {notional} below the minimum {floor}",
                    context={"notional": float(notional), "minimum": float(floor)},
                )
        if order.size > self.config.max_size:
            raise RiskViolation("max_order_size", f"size {order.size} above {self.config.max_size}")

    def _check_reducing_size(self, order: Order) -> None:
        """Size checks for an order that reduces an existing position.

        Only the exchange-reported limits are enforced here.  The local
        opening floors are skipped on purpose: they exist to keep dust
        *entries* out of the book, and applying them to an exit would leave
        the position open and unprotected.
        """
        if order.size <= 0:
            raise RiskViolation(
                "non_positive_size",
                "order size must be positive",
                context={"size": float(order.size)},
            )
        exchange_min = self.config.min_qtys.get(order.token_id)
        if exchange_min is not None and order.size < exchange_min:
            raise RiskViolation(
                "min_order_size",
                f"size {order.size} below the exchange minimum {exchange_min}",
                context={"size": float(order.size), "minimum": float(exchange_min)},
            )
        exchange_floor = self.config.min_notionals.get(order.token_id)
        if exchange_floor is not None and exchange_floor > 0:
            notional = order.size * order.price
            if notional < exchange_floor:
                raise RiskViolation(
                    "min_order_notional",
                    f"notional {notional} below the exchange minimum {exchange_floor}",
                    context={"notional": float(notional), "minimum": float(exchange_floor)},
                )

    def check_open_orders(self, *, reducing: bool = False) -> None:
        # The cap on simultaneous orders protects against order flooding by
        # *entries*.  A reducing order is exempt: blocking an exit because the
        # book is busy would leave the position open and unprotected.
        if reducing:
            return
        if len(self._open_orders) >= self.config.max_open_orders:
            raise RiskViolation(
                "max_open_orders",
                f"{len(self._open_orders)} open orders (limit {self.config.max_open_orders})",
            )

    def validate(
        self, order: Order, reference_price: Decimal | None = None, *, reducing: bool = False
    ) -> None:
        """Run every guard; raises :class:`RiskViolation` on the first failure."""
        try:
            self.check_kill_switch()
            self.check_open_orders(reducing=reducing)
            self.check_duplicate(order, reducing=reducing)
            self.check_price_bounds(order, reference_price)
            self.check_size(order, reducing=reducing)
        except RiskViolation as exc:
            self.rejected.append({"rule": exc.rule, "reason": str(exc), "ts": self._clock()})
            raise

    # -- helpers ------------------------------------------------------------
    def tick_size_for(self, token_id: str | None) -> Decimal:
        """Tick size of a token (falls back to the configured default)."""
        if token_id and token_id in self.config.tick_sizes:
            return self.config.tick_sizes[token_id]
        return self.config.tick_size

    def set_tick_size(self, token_id: str, tick: Decimal) -> None:
        """Remember the exchange-reported tick size of a token."""
        if tick > 0:
            self.config.tick_sizes[token_id] = tick

    def set_min_order(self, token_id: str, min_qty: Decimal, min_notional: Decimal) -> None:
        """Remember the exchange-reported minimum order size of a token.

        ``min_qty`` is expressed in the base asset, ``min_notional`` in the
        quote asset.  Zero values mean "not reported" and are ignored.
        """
        if min_qty > 0:
            self.config.min_qtys[token_id] = min_qty
        if min_notional > 0:
            self.config.min_notionals[token_id] = min_notional

    def round_price(self, price: Decimal, token_id: str | None = None) -> Decimal:
        """Round a price to the market tick size (nearest tick)."""
        tick = self.tick_size_for(token_id)
        if tick <= 0:
            return price
        return (price / tick).quantize(Decimal("1")) * tick

    def new_client_order_id(self, order: Order) -> str:
        """Generate a stable idempotency key for an order."""
        if not order.client_order_id:
            order.client_order_id = self._client_id_factory()
        return order.client_order_id

    def mark_sent(self, order: Order) -> None:
        """Record an order as sent so duplicates are suppressed."""
        fingerprint = _fingerprint(order.token_id, order.side.value, order.price, order.size)
        self._recent.append((self._clock(), fingerprint, order.client_order_id))

    def _prune(self) -> None:
        cutoff = self._clock() - self.config.duplicate_window_s
        while self._recent and self._recent[0][0] < cutoff:
            self._recent.popleft()


__all__ = ["GuardSet", "GuardConfig"]
