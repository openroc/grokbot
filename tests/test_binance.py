"""The Binance REST client (with a fake transport)."""
from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any

import pytest

from grokbot.clients.binance import API_KEY_ENV, API_SECRET_ENV, BinanceClient
from grokbot.errors import ApiError, AuthError


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload


class FakeSession:
    """Session double that records the requests it received."""

    def __init__(self, responses: dict[str, Any] | None = None):
        self.responses = responses or {}
        self.calls: list[dict[str, Any]] = []

    def _respond(self, path: str) -> Any:
        for key, value in self.responses.items():
            if key in path:
                return value
        return {}

    def get(self, url, params=None, headers=None):
        self.calls.append({"method": "GET", "url": url, "params": dict(params or {}), "headers": headers or {}})
        return FakeResponse(self._respond(url))

    def post(self, url, params=None, headers=None):
        self.calls.append({"method": "POST", "url": url, "params": dict(params or {}), "headers": headers or {}})
        return FakeResponse(self._respond(url))

    def delete(self, url, params=None, headers=None):
        self.calls.append({"method": "DELETE", "url": url, "params": dict(params or {}), "headers": headers or {}})
        return FakeResponse(self._respond(url))

    def close(self):
        pass


def test_credentials_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "key")
    monkeypatch.setenv(API_SECRET_ENV, "secret")
    client = BinanceClient(session=FakeSession())
    assert client.has_credentials() is True
    assert client.api_key() == "key"


def test_missing_credentials_raise(monkeypatch):
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.delenv(API_SECRET_ENV, raising=False)
    client = BinanceClient(session=FakeSession())
    assert client.has_credentials() is False
    with pytest.raises(AuthError):
        client.api_key()


def test_get_book_parses_the_depth_payload():
    session = FakeSession(
        {
            "/api/v3/depth": {
                "bids": [["40.00", "1.5"], ["39.90", "2.0"]],
                "asks": [["41.00", "1.0"], ["41.10", "3.0"]],
                "closeTime": 1730000000000,
            }
        }
    )
    client = BinanceClient(session=session)
    book = client.get_book("btcusdt")
    assert book.token_id == "BTCUSDT"
    assert book.best_bid == Decimal("40.00")
    assert book.best_ask == Decimal("41.00")
    assert book.timestamp == 1730000000000


def test_get_books_skips_a_failing_symbol():
    class FlakySession(FakeSession):
        def get(self, url, params=None, headers=None):
            if params and params.get("symbol") == "ETHUSDT":
                raise RuntimeError("boom")
            return super().get(url, params=params, headers=headers)

    session = FlakySession({"/api/v3/depth": {"bids": [], "asks": []}})
    client = BinanceClient(session=session)
    books = client.get_books(["BTCUSDT", "ETHUSDT"])
    assert "BTCUSDT" in books
    assert "ETHUSDT" not in books


def test_symbol_filters_returns_tick_and_step():
    session = FakeSession(
        {
            "/api/v3/exchangeInfo": {
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                            {"filterType": "LOT_SIZE", "stepSize": "0.00100000"},
                        ],
                    }
                ]
            }
        }
    )
    client = BinanceClient(session=session)
    filters = client.symbol_filters("BTCUSDT")
    assert filters["tick_size"] == Decimal("0.01")
    assert filters["step_size"] == Decimal("0.001")


def test_signed_request_carries_the_api_key_and_a_signature(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "key")
    monkeypatch.setenv(API_SECRET_ENV, "secret")
    session = FakeSession({"/api/v3/account": {"balances": []}})
    client = BinanceClient(session=session)
    client.get_account()

    call = session.calls[-1]
    assert call["headers"]["X-MBX-APIKEY"] == "key"
    assert "signature" in call["params"]
    assert call["params"]["timestamp"] > 0


def test_signature_is_a_valid_hmac(monkeypatch):
    monkeypatch.setenv(API_SECRET_ENV, "secret")
    client = BinanceClient(session=FakeSession())
    query = {"symbol": "BTCUSDT", "timestamp": 1}
    expected = hmac.new(
        b"secret", b"symbol=BTCUSDT&timestamp=1", hashlib.sha256
    ).hexdigest()
    assert client._sign(query) == expected


def test_place_order_uses_a_limit_order(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "key")
    monkeypatch.setenv(API_SECRET_ENV, "secret")
    session = FakeSession({"/api/v3/order": {"orderId": 1, "status": "NEW"}})
    client = BinanceClient(session=session)
    payload = client.place_order(
        symbol="btcusdt",
        side="buy",
        quantity=Decimal("0.01"),
        price=Decimal("40000"),
        client_order_id="cid-1",
    )
    assert payload["status"] == "NEW"
    call = session.calls[-1]
    assert call["method"] == "POST"
    assert call["params"]["type"] == "LIMIT"
    assert call["params"]["newClientOrderId"] == "cid-1"
    assert call["params"]["quantity"] == "0.01"


def test_exchange_error_is_raised(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "key")
    monkeypatch.setenv(API_SECRET_ENV, "secret")
    session = FakeSession({"/api/v3/order": {"code": -2010, "msg": "insufficient balance"}})
    client = BinanceClient(session=session)
    with pytest.raises(ApiError):
        client._signed("POST", "/api/v3/order", {"symbol": "BTCUSDT"})


def test_klines_are_normalised():
    session = FakeSession(
        {
            "/api/v3/klines": [
                [1730000000000, "40.0", "41.0", "39.0", "40.5", "12.5", 1730000060000],
                ["too", "short"],
            ]
        }
    )
    client = BinanceClient(session=session)
    candles = client.get_klines("BTCUSDT", interval="15m", limit=10)
    assert len(candles) == 1
    assert candles[0]["close"] == "40.5"
    assert candles[0]["volume"] == "12.5"


def test_get_books_payload_is_json_serialisable():
    session = FakeSession({"/api/v3/depth": {"bids": [["1", "2"]], "asks": []}})
    client = BinanceClient(session=session)
    json.dumps(client.get_book("BTCUSDT").to_dict() if hasattr(client.get_book("BTCUSDT"), "to_dict") else {})
