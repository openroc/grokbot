"""Regression tests for the context, sizing and budget fixes.

The tests cover the defects found in the review:

* the ``grokbot decide`` command fed the model an empty context (no candles,
  no indicators, no news) so the model answered "insufficient market data",
* the audit store cut the decision context at a fixed character offset, which
  left invalid JSON behind,
* a decision only recorded the tokens of its *last* model round, while the
  accumulated statistics counted every round,
* the position sizing used the configured quantum instead of the exchange
  step size, so a small order was rounded down to zero,
* the minimum order size was only checked against the configured value and
  ignored the floors the exchange reports,
* the remaining token budget and the disabled news feed were invisible.
"""
from __future__ import annotations

import argparse
import json
from decimal import Decimal
from typing import Any

import pytest

from grokbot.app import TradingApp, doctor
from grokbot.audit import AuditStore, context_summary
from grokbot.config import GrokConfig, RiskConfig
from grokbot.decision import DecisionOutcome
from grokbot.errors import RiskViolation
from grokbot.llm.grok import DecisionRequest, DecisionResult, GrokClient
from grokbot.llm.schema import TradingDecision
from grokbot.models import MarketSnapshot, Order, Portfolio, Side
from grokbot.risk.guards import GuardConfig, GuardSet
from grokbot.risk.manager import RiskManager

from .conftest import make_book
from .test_app import FakeBinanceClient, FakeDecisionEngine, buy_proposal

HOLD_DECISION = {
    "action": "HOLD",
    "symbol": "BTCUSDT",
    "confidence": 0.5,
    "position_percent": 0.0,
    "stop_loss": None,
    "take_profit": None,
    "rationale": "nothing to do",
    "time_horizon": "1d",
}


# -- helpers ----------------------------------------------------------------
def _candles(count: int = 30, start: float = 47000.0) -> list[dict[str, Any]]:
    """Build a simple, deterministic OHLCV series."""
    candles: list[dict[str, Any]] = []
    for index in range(count):
        close = start + index * 10.0
        candles.append(
            {
                "open_time": 1730000000000 + index * 900_000,
                "open": str(close - 5),
                "high": str(close + 5),
                "low": str(close - 5),
                "close": str(close),
                "volume": "12.5",
                "close_time": 1730000060000 + index * 900_000,
            }
        )
    return candles


def _payload(content: str, prompt_tokens: int = 100, completion_tokens: int = 20) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _tool_call_payload(prompt_tokens: int = 10, completion_tokens: int = 5) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "get_price",
                                "arguments": '{"symbol": "BTCUSDT"}',
                            },
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _client(payloads: list[dict], config: GrokConfig) -> GrokClient:
    """A Grok client whose transport replays ``payloads`` in order."""
    queue = list(payloads)

    def transport(method, url, payload):
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    return GrokClient(config, transport=transport)


@pytest.fixture()
def api_key_env(monkeypatch):
    monkeypatch.setenv("TEST_XAI_KEY", "test-key")
    return "TEST_XAI_KEY"


@pytest.fixture()
def tmp_settings(settings, tmp_path):
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    return settings


# -- A: the CLI decision sees the market ------------------------------------
def test_cli_decide_gives_the_model_the_market_context(settings, monkeypatch, capsys):
    """``grokbot decide`` must hand the model candles and indicators."""
    settings.market_data.kline_limit = 50
    captured: list[DecisionRequest] = []

    class FakeClient:
        def __init__(self, host, session):
            self.session = session
            self.kline_calls: list[tuple[str, str, int]] = []

        def get_book(self, symbol, depth: int = 20):
            return make_book(symbol, bid="47600", ask="47700", bid_size="10", ask_size="10")

        def get_klines(self, symbol, interval: str = "15m", limit: int = 100):
            self.kline_calls.append((symbol, interval, limit))
            return _candles(30)

    class FakeGrok:
        def __init__(self, config, session):
            self.config = config
            self.session = session

        def decide(self, request):
            captured.append(request)
            return DecisionResult(
                decision=TradingDecision.from_dict(HOLD_DECISION),
                raw={},
                latency_s=0.01,
                prompt_tokens=1234,
                completion_tokens=56,
            )

    monkeypatch.setattr("grokbot.cli._settings", lambda args: settings)
    monkeypatch.setattr("grokbot.clients.binance.BinanceClient", FakeClient)
    monkeypatch.setattr("grokbot.llm.grok.GrokClient", FakeGrok)

    from grokbot.cli import cmd_decide

    args = argparse.Namespace(symbol="BTCUSDT")
    assert cmd_decide(args) == 0

    assert captured, "the model must have been called"
    context = captured[0].context
    assert context["candles"], "the model must see the candles"
    assert context["indicators"], "the model must see the indicators"

    payload = json.loads(capsys.readouterr().out)
    assert payload["context"]["candles"] > 0
    assert payload["context"]["indicators"]
    assert payload["tokens"]["prompt"] == 1234


# -- B: the audit context is always valid JSON ------------------------------
def test_context_summary_keeps_a_small_context_intact():
    context = {"symbol": "BTCUSDT", "price": "47660.0", "indicators": {"sma_20": 1.0}}
    payload = context_summary(context)
    assert json.loads(payload) == context
    assert "_truncated" not in json.loads(payload)


def test_context_summary_stays_valid_json_for_a_huge_context():
    context = {
        "symbol": "BTCUSDT",
        "candles": [{"close": str(47000 + index)} for index in range(2000)],
        "news": [{"title": "x" * 200} for _ in range(50)],
        "indicators": {"sma_20": 1.0},
    }
    payload = context_summary(context, max_chars=2000)
    parsed = json.loads(payload)  # must not raise
    assert parsed["symbol"] == "BTCUSDT"
    assert parsed["_truncated"] is True
    assert "candles" not in parsed
    assert len(payload) <= 2000


def test_audit_stores_a_parseable_input_summary(tmp_settings):
    """The stored ``input_summary`` must survive ``json.loads``."""
    tmp_settings.mode = "paper"
    app = TradingApp(
        tmp_settings,
        client=FakeBinanceClient([make_book("BTCUSDT")]),
        decision_engine=FakeDecisionEngine(buy_proposal()),
    )
    snapshot = MarketSnapshot(symbol="BTCUSDT")
    snapshot.candles = [{"close": str(47000 + index)} for index in range(2000)]
    outcome = DecisionOutcome(
        symbol="BTCUSDT",
        decision=buy_proposal(),
        decision_id="test-decision",
        latency_s=0.2,
        prompt_tokens=100,
        completion_tokens=20,
    )
    app._audit_decision(outcome, snapshot)

    store = AuditStore(tmp_settings.monitoring.audit_db_path)
    try:
        rows = store.decisions(symbol="BTCUSDT")
    finally:
        store.close()
    assert rows
    parsed = json.loads(rows[0]["input_summary"])
    assert parsed["symbol"] == "BTCUSDT"
    assert parsed["_truncated"] is True


# -- C: a decision records the tokens of every round ------------------------
def test_decision_tokens_cover_every_tool_round(api_key_env):
    config = GrokConfig(api_key_env="TEST_XAI_KEY")
    client = _client(
        [
            _tool_call_payload(prompt_tokens=10, completion_tokens=5),
            _payload(json.dumps(HOLD_DECISION), prompt_tokens=20, completion_tokens=7),
        ],
        config,
    )

    result = client.decide(
        DecisionRequest(
            symbol="BTCUSDT",
            context={"price": 47660.0},
            tools=[{"type": "function", "function": {"name": "get_price"}}],
            handlers={"get_price": lambda args: {"price": 47660.0}},
        )
    )

    assert result.degraded is False
    # 10 + 20 prompt tokens of the two rounds, not only the last one.
    assert result.prompt_tokens == 30
    assert result.completion_tokens == 12
    # The per-decision usage and the accumulated statistics agree.
    assert client.stats["prompt_tokens"] == 30
    assert client.stats["total_tokens"] == 42


# -- D: the exchange step size is used for the quantisation -----------------
def test_exchange_step_size_keeps_a_small_order_alive():
    """A 1% BTC position must not be rounded down to zero."""
    risk = RiskManager(RiskConfig(size_quantum=0.001), Portfolio(cash=Decimal("1000")))
    price = Decimal("47660")

    coarse = risk.size_order(
        side=Side.BUY, price=price, token_id="BTCUSDT", weight=0.01
    )
    assert coarse == 0, "the old behaviour rounds the position away"

    risk.set_step_size("BTCUSDT", Decimal("0.00001"))
    assert risk.step_size_for("BTCUSDT") == Decimal("0.00001")

    size = risk.size_order(side=Side.BUY, price=price, token_id="BTCUSDT", weight=0.01)
    assert size > 0
    assert size == Decimal("0.00020")


def test_unknown_symbols_fall_back_to_the_configured_quantum():
    risk = RiskManager(RiskConfig(size_quantum=0.001), Portfolio(cash=Decimal("1000")))
    assert risk.step_size_for("ETHUSDT") == Decimal("0.001")


# -- D: the exchange floors are enforced ------------------------------------
def test_guard_uses_the_stricter_exchange_minimum():
    guards = GuardSet(GuardConfig(min_size=Decimal("0.0001")))
    guards.set_min_order("BTCUSDT", Decimal("0.001"), Decimal("0"))
    order = Order(
        token_id="BTCUSDT", side=Side.BUY, price=Decimal("47660"), size=Decimal("0.0005")
    )
    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)
    assert excinfo.value.rule == "min_order_size"
    assert "exchange minimum" in str(excinfo.value)


def test_guard_rejects_an_order_below_the_configured_notional():
    guards = GuardSet(GuardConfig(min_size=Decimal("0.0001"), min_notional=Decimal("50")))
    order = Order(
        token_id="BTCUSDT", side=Side.BUY, price=Decimal("47660"), size=Decimal("0.0005")
    )
    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)
    assert excinfo.value.rule == "min_order_notional"
    assert excinfo.value.context["minimum"] == pytest.approx(50.0)


def test_guard_applies_the_exchange_notional_floor():
    guards = GuardSet(GuardConfig(min_size=Decimal("0.0001")))
    guards.set_min_order("BTCUSDT", Decimal("0"), Decimal("10"))
    order = Order(
        token_id="BTCUSDT", side=Side.BUY, price=Decimal("47660"), size=Decimal("0.0001")
    )
    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)
    assert excinfo.value.rule == "min_order_notional"
    assert excinfo.value.context["minimum"] == pytest.approx(10.0)


def test_symbol_filters_report_the_minimum_quantity_and_notional():
    from grokbot.clients.binance import BinanceClient

    from .test_binance import FakeSession

    session = FakeSession(
        {
            "/api/v3/exchangeInfo": {
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                            {
                                "filterType": "LOT_SIZE",
                                "stepSize": "0.00001000",
                                "minQty": "0.00001000",
                                "maxQty": "9000.00000000",
                            },
                            {"filterType": "NOTIONAL", "minNotional": "5.00000000"},
                        ],
                    }
                ]
            }
        }
    )
    filters = BinanceClient(session=session).symbol_filters("BTCUSDT")
    assert filters["tick_size"] == Decimal("0.01")
    assert filters["step_size"] == Decimal("0.00001")
    assert filters["min_qty"] == Decimal("0.00001")
    assert filters["max_qty"] == Decimal("9000")
    assert filters["min_notional"] == Decimal("5")


# -- E and F: the budget and the intel state are visible --------------------
def test_doctor_reports_the_size_limits_the_budget_and_the_intel_state(tmp_settings):
    report = doctor(tmp_settings, check_network=False)
    checks = {check["name"]: check for check in report["checks"]}
    assert "size-limits" in checks
    assert "token-budget" in checks
    assert "intel" in checks
    assert "no news" in checks["intel"]["detail"]
    assert "min_order_notional" in checks["size-limits"]["detail"]


def test_status_reports_the_remaining_token_budget(tmp_settings):
    tmp_settings.grok.daily_token_budget = 500_000
    app = TradingApp(tmp_settings, client=FakeBinanceClient([make_book("BTCUSDT")]))
    status = app.status()
    assert status.llm_token_budget == 500_000
    assert status.llm_tokens_remaining == 500_000
    assert status.intel_enabled is False


def test_status_separates_the_intel_switch_from_the_feed_count(tmp_settings):
    """``intel.enabled`` on with no feed is still "no news for the model"."""
    tmp_settings.intel.enabled = True
    tmp_settings.intel.feeds = []
    app = TradingApp(tmp_settings, client=FakeBinanceClient([make_book("BTCUSDT")]))
    status = app.status()
    assert status.intel_enabled is False
    assert status.intel_feeds == 0

    tmp_settings.intel.feeds = ["https://example.invalid/feed.xml"]
    status = TradingApp(
        tmp_settings, client=FakeBinanceClient([make_book("BTCUSDT")])
    ).status()
    assert status.intel_enabled is True
    assert status.intel_feeds == 1
