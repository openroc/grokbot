"""Binance REST client.

The client speaks to the Binance spot API, which is the default venue of this
project.  It offers three groups of endpoints:

* **public market data** - order book, ticker price, klines and exchange
  metadata (tick size / step size),
* **signed account data** - balances and open orders,
* **signed trading** - placing, querying and cancelling orders.

Every signed request is authenticated with an HMAC-SHA256 signature over the
query string.  The secret never leaves this module: it is read from the
environment at call time and is never logged or written to disk.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from decimal import Decimal
from typing import Any, Iterable, Mapping

from ..errors import ApiError, AuthError, GrokBotError
from ..http import ResilientSession
from ..logging_setup import get_logger
from ..models import BookLevel, OrderBook

logger = get_logger("binance")

#: Environment variables holding the Binance credentials.
API_KEY_ENV = "BINANCE_API_KEY"
API_SECRET_ENV = "BINANCE_API_SECRET"

#: Order sides understood by Binance.
BINANCE_SIDES = {"BUY": "BUY", "SELL": "SELL"}

#: Order types supported by this client.
BINANCE_ORDER_TYPES = {"GTC": "LIMIT", "FOK": "LIMIT", "FAK": "LIMIT"}


def _to_decimal(value: Any) -> Decimal:
    """Convert an exchange number into a :class:`Decimal`."""
    return Decimal(str(value))


class BinanceClient:
    """REST client for the Binance spot API."""

    def __init__(
        self,
        base_url: str = "https://api.binance.com",
        session: ResilientSession | None = None,
        *,
        api_key_env: str = API_KEY_ENV,
        api_secret_env: str = API_SECRET_ENV,
        recv_window_ms: int = 5000,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session or ResilientSession()
        self.api_key_env = api_key_env
        self.api_secret_env = api_secret_env
        self.recv_window_ms = recv_window_ms

    # -- credentials -------------------------------------------------------
    def api_key(self) -> str:
        """Return the API key from the environment.

        Raises:
            AuthError: when the environment variable is unset or empty.
        """
        key = (os.environ.get(self.api_key_env) or "").strip()
        if not key:
            raise AuthError(f"missing API key: environment variable '{self.api_key_env}' is not set")
        return key

    def api_secret(self) -> str:
        """Return the API secret from the environment.

        Raises:
            AuthError: when the environment variable is unset or empty.
        """
        secret = (os.environ.get(self.api_secret_env) or "").strip()
        if not secret:
            raise AuthError(
                f"missing API secret: environment variable '{self.api_secret_env}' is not set"
            )
        return secret

    def has_credentials(self) -> bool:
        """Return ``True`` when both credentials are present."""
        return bool(
            (os.environ.get(self.api_key_env) or "").strip()
            and (os.environ.get(self.api_secret_env) or "").strip()
        )

    # -- request plumbing --------------------------------------------------
    def _public(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """Perform an unsigned request and return the decoded JSON payload."""
        url = f"{self.base_url}{path}"
        response = self.session.get(url, params=dict(params or {}))
        return response.json()

    def _signed(self, method: str, path: str, params: Mapping[str, Any] | None = None) -> Any:
        """Perform a signed request and return the decoded JSON payload.

        Raises:
            AuthError: when the credentials are missing.
            ApiError: when the exchange rejects the request.
        """
        query = dict(params or {})
        query["timestamp"] = int(time.time() * 1000)
        query["recvWindow"] = self.recv_window_ms
        signature = self._sign(query)
        query["signature"] = signature
        url = f"{self.base_url}{path}"
        headers = {"X-MBX-APIKEY": self.api_key()}
        if method == "GET":
            response = self.session.get(url, params=query, headers=headers)
        elif method == "DELETE":
            response = self.session.delete(url, params=query, headers=headers)
        else:
            response = self.session.post(url, params=query, headers=headers)
        payload = response.json()
        if isinstance(payload, dict) and payload.get("code") not in (None, 0, 200):
            raise ApiError(
                f"binance error {payload.get('code')}: {payload.get('msg')}",
                status_code=response.status_code,
                payload=payload,
            )
        return payload

    def _sign(self, query: Mapping[str, Any]) -> str:
        """Return the HMAC-SHA256 signature of ``query``."""
        encoded = "&".join(f"{key}={value}" for key, value in query.items())
        return hmac.new(
            self.api_secret().encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    # -- public market data ------------------------------------------------
    def get_book(self, symbol: str, depth: int = 20) -> OrderBook:
        """Return the order book of ``symbol`` as an :class:`OrderBook`."""
        depth = max(1, min(int(depth), 100))
        payload = self._public("/api/v3/depth", {"symbol": symbol.upper(), "limit": depth})
        bids = [
            BookLevel(price=_to_decimal(entry[0]), size=_to_decimal(entry[1]))
            for entry in payload.get("bids", [])
        ]
        asks = [
            BookLevel(price=_to_decimal(entry[0]), size=_to_decimal(entry[1]))
            for entry in payload.get("asks", [])
        ]
        return OrderBook(
            token_id=symbol.upper(),
            bids=bids,
            asks=asks,
            timestamp=int(payload.get("closeTime") or time.time() * 1000),
        )

    def get_books(self, symbols: Iterable[str], depth: int = 20) -> dict[str, OrderBook]:
        """Return the order books of several symbols.

        A failing symbol is skipped (logged) instead of breaking the whole
        poll: partial data is still usable for the remaining symbols.
        """
        books: dict[str, OrderBook] = {}
        for symbol in symbols:
            key = symbol.upper()
            try:
                books[key] = self.get_book(key, depth=depth)
            except Exception as exc:  # noqa: BLE001 - one bad symbol must not stop the poll
                logger.warning("could not fetch book for %s: %s", key, exc)
        return books

    def get_ticker_price(self, symbol: str) -> Decimal:
        """Return the last traded price of ``symbol``."""
        payload = self._public("/api/v3/ticker/price", {"symbol": symbol.upper()})
        return _to_decimal(payload["price"])

    def get_klines(
        self, symbol: str, interval: str = "15m", limit: int = 100
    ) -> list[dict[str, Any]]:
        """Return recent OHLCV candles of ``symbol``.

        Each candle is a dict with ``open_time``, ``open``, ``high``, ``low``,
        ``close``, ``volume`` and ``close_time`` (all prices as strings).
        """
        payload = self._public(
            "/api/v3/klines",
            {"symbol": symbol.upper(), "interval": interval, "limit": max(1, int(limit))},
        )
        candles: list[dict[str, Any]] = []
        for row in payload or []:
            if not isinstance(row, (list, tuple)) or len(row) < 7:
                continue
            candles.append(
                {
                    "open_time": int(row[0]),
                    "open": str(row[1]),
                    "high": str(row[2]),
                    "low": str(row[3]),
                    "close": str(row[4]),
                    "volume": str(row[5]),
                    "close_time": int(row[6]),
                }
            )
        return candles

    def exchange_info(self, symbol: str | None = None) -> dict[str, Any]:
        """Return the exchange metadata (filters, tick size, step size)."""
        params = {"symbol": symbol.upper()} if symbol else {}
        return self._public("/api/v3/exchangeInfo", params)

    def symbol_filters(self, symbol: str) -> dict[str, Decimal]:
        """Return the trading filters of ``symbol``.

        The returned mapping contains ``tick_size`` (price grid), ``step_size``
        (quantity grid), ``min_qty``/``max_qty`` (``LOT_SIZE``) and
        ``min_notional`` (``NOTIONAL`` / ``MIN_NOTIONAL``).

        Missing filters yield ``Decimal(0)``, which the caller treats as
        "unknown" and falls back to the configured defaults.
        """
        info = self.exchange_info(symbol)
        tick = Decimal(0)
        step = Decimal(0)
        min_qty = Decimal(0)
        max_qty = Decimal(0)
        min_notional = Decimal(0)
        for entry in info.get("symbols", []) or []:
            if str(entry.get("symbol", "")).upper() != symbol.upper():
                continue
            for flt in entry.get("filters", []) or []:
                kind = flt.get("filterType")
                if kind == "PRICE_FILTER":
                    tick = _to_decimal(flt.get("tickSize") or 0)
                elif kind == "LOT_SIZE":
                    step = _to_decimal(flt.get("stepSize") or 0)
                    min_qty = _to_decimal(flt.get("minQty") or 0)
                    max_qty = _to_decimal(flt.get("maxQty") or 0)
                elif kind in ("NOTIONAL", "MIN_NOTIONAL"):
                    min_notional = _to_decimal(flt.get("minNotional") or 0)
        return {
            "tick_size": tick,
            "step_size": step,
            "min_qty": min_qty,
            "max_qty": max_qty,
            "min_notional": min_notional,
        }

    # -- signed account data ----------------------------------------------
    def get_account(self) -> dict[str, Any]:
        """Return the account information (balances, permissions)."""
        return self._signed("GET", "/api/v3/account")

    def get_balances(self) -> dict[str, Decimal]:
        """Return the non-zero balances as a ``asset -> amount`` mapping."""
        account = self.get_account()
        balances: dict[str, Decimal] = {}
        for entry in account.get("balances", []) or []:
            amount = _to_decimal(entry.get("free") or 0)
            if amount > 0:
                balances[str(entry.get("asset"))] = amount
        return balances

    def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return the open orders of the account."""
        params = {"symbol": symbol.upper()} if symbol else {}
        payload = self._signed("GET", "/api/v3/openOrders", params)
        return list(payload or [])

    # -- signed trading ----------------------------------------------------
    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: Decimal,
        price: Decimal,
        client_order_id: str = "",
        order_type: str = "GTC",
        time_in_force: str = "GTC",
    ) -> dict[str, Any]:
        """Place a limit order and return the raw exchange payload.

        Binance spot has no reduce-only flag (that is a futures concept), so
        no such parameter is sent: a closing order is a plain limit sell.
        """
        params: dict[str, str] = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": BINANCE_ORDER_TYPES.get(order_type.upper(), "LIMIT"),
            "quantity": format(quantity, "f"),
            "price": format(price, "f"),
            "timeInForce": time_in_force,
        }
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        return self._signed("POST", "/api/v3/order", params)

    def get_order(self, symbol: str, client_order_id: str = "") -> dict[str, Any]:
        """Return the state of an order (by client id or exchange id)."""
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if client_order_id:
            params["origClientOrderId"] = client_order_id
        return self._signed("GET", "/api/v3/order", params)

    def cancel_order(self, symbol: str, client_order_id: str = "") -> dict[str, Any]:
        """Cancel an open order and return the raw exchange payload."""
        params: dict[str, Any] = {"symbol": symbol.upper()}
        if client_order_id:
            params["origClientOrderId"] = client_order_id
        return self._signed("DELETE", "/api/v3/order", params)


__all__ = [
    "API_KEY_ENV",
    "API_SECRET_ENV",
    "BINANCE_SIDES",
    "BINANCE_ORDER_TYPES",
    "BinanceClient",
]
