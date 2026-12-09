"""Live broker: submits orders to a real exchange.

The broker is intentionally thin - it translates a :class:`~grokbot.models.Order`
into an exchange request and maps the exchange answer back onto the internal
:class:`~grokbot.execution.broker.OrderAck`.  All risk control happens *before*
the broker is reached (see :mod:`grokbot.execution.engine`), so this module
never resizes or rejects an order on its own: it only reports what the venue
said.
"""
from __future__ import annotations

from decimal import Decimal

from ..clients.binance import BinanceClient
from ..errors import ApiError, AuthError, GrokBotError
from ..logging_setup import get_logger
from ..models import Fill, Order, OrderStatus, Side
from .broker import Broker, OrderAck, OrderState

logger = get_logger("live")

#: Mapping of Binance order statuses onto the internal status enum.
STATUS_MAP = {
    "NEW": OrderStatus.LIVE,
    "PARTIALLY_FILLED": OrderStatus.LIVE,
    "FILLED": OrderStatus.MATCHED,
    "CANCELED": OrderStatus.CANCELED,
    "PENDING_CANCEL": OrderStatus.LIVE,
    "REJECTED": OrderStatus.REJECTED,
    "EXPIRED": OrderStatus.CANCELED,
}


class LiveBroker(Broker):
    """Submits orders to Binance."""

    name = "live"

    def __init__(self, client: BinanceClient) -> None:
        self.client = client
        # Binance needs the symbol to query or cancel an order; the engine
        # only passes the client order id, so the mapping is kept here.
        self._symbols: dict[str, str] = {}

    # -- Broker API ---------------------------------------------------------
    def place_order(self, order: Order) -> OrderAck:
        """Submit a limit order.

        Raises:
            AuthError: when the API credentials are missing.
            ApiError: when the exchange rejects the order.
        """
        self._symbols[order.client_order_id] = order.symbol
        try:
            payload = self.client.place_order(
                symbol=order.symbol,
                side=order.side.value,
                quantity=order.size,
                price=order.price,
                client_order_id=order.client_order_id,
                order_type=order.order_type.value,
                reduce_only=order.reduce_only,
            )
        except AuthError:
            raise
        except ApiError as exc:
            logger.error("exchange rejected order %s: %s", order.client_order_id, exc)
            raise
        except GrokBotError:
            raise
        except Exception as exc:  # noqa: BLE001 - never let an unexpected shape kill the loop
            logger.exception("failed to submit order %s", order.client_order_id)
            raise GrokBotError(f"order submission failed: {exc}") from exc

        status = STATUS_MAP.get(str(payload.get("status", "")).upper(), OrderStatus.UNKNOWN)
        filled = Decimal(str(payload.get("executedQty") or 0))
        avg_price = Decimal(str(payload.get("cummulativeQuoteQty") or 0))
        if filled > 0 and avg_price > 0:
            avg_price = avg_price / filled
        ack = OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id=str(payload.get("orderId") or ""),
            status=status,
            filled_size=filled,
            avg_price=avg_price,
            accepted=status is not OrderStatus.REJECTED,
            error="" if status is not OrderStatus.REJECTED else str(payload.get("msg") or "rejected"),
            raw=dict(payload),
        )
        logger.info(
            "live order %s %s %s @ %s -> %s (filled %s)",
            order.side.value,
            order.symbol,
            order.size,
            order.price,
            status.value,
            filled,
        )
        return ack

    def cancel_order(self, client_order_id: str) -> bool:
        """Cancel an open order. Returns ``True`` when the venue accepted it."""
        symbol = self._symbol_for(client_order_id)
        if not symbol:
            logger.warning("cannot cancel order %s: unknown symbol", client_order_id)
            return False
        try:
            self.client.cancel_order(symbol, client_order_id)
        except GrokBotError as exc:
            logger.warning("could not cancel order %s: %s", client_order_id, exc)
            return False
        self._symbols.pop(client_order_id, None)
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        """Return the current state of an order, or ``None`` when unknown."""
        symbol = self._symbol_for(client_order_id)
        if not symbol:
            return None
        try:
            payload = self.client.get_order(symbol, client_order_id)
        except GrokBotError as exc:
            logger.debug("could not read order %s: %s", client_order_id, exc)
            return None
        if not payload:
            return None
        status = STATUS_MAP.get(str(payload.get("status", "")).upper(), OrderStatus.UNKNOWN)
        filled = Decimal(str(payload.get("executedQty") or 0))
        avg_price = Decimal(str(payload.get("cummulativeQuoteQty") or 0))
        if filled > 0 and avg_price > 0:
            avg_price = avg_price / filled
        fills: list[Fill] = []
        if filled > 0:
            fills.append(
                Fill(
                    order_client_id=client_order_id,
                    token_id=str(payload.get("symbol") or symbol),
                    side=_side(payload.get("side")),
                    price=avg_price,
                    size=filled,
                    venue="live",
                )
            )
        return OrderState(
            client_order_id=client_order_id,
            status=status,
            filled_size=filled,
            avg_price=avg_price,
            fills=fills,
        )

    def open_orders(self) -> list[OrderState]:
        """Return the open orders of the account."""
        states: list[OrderState] = []
        try:
            orders = self.client.get_open_orders()
        except GrokBotError as exc:
            logger.warning("could not list open orders: %s", exc)
            return states
        for payload in orders:
            client_id = str(payload.get("clientOrderId") or "")
            if not client_id:
                continue
            states.append(
                OrderState(
                    client_order_id=client_id,
                    status=OrderStatus.LIVE,
                    filled_size=Decimal(str(payload.get("executedQty") or 0)),
                )
            )
        return states

    # -- helpers ------------------------------------------------------------
    def _symbol_for(self, client_order_id: str) -> str:
        """Return the symbol of an order, or ``""`` when it is unknown."""
        return self._symbols.get(client_order_id, "")


def _side(value: Any) -> Side:
    """Convert an exchange side string into a :class:`Side`."""
    try:
        return Side.parse(str(value))
    except ValueError:
        return Side.BUY


__all__ = ["LiveBroker", "STATUS_MAP"]
