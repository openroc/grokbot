"""End-to-end wiring of the trading application (offline).

The tests inject a fake exchange client and a fake decision engine, so the
whole chain - trigger gate, decision, risk gateway, execution, audit - runs
without touching the network.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from grokbot.app import TradingApp, build_app, doctor
from grokbot.audit import AuditStore
from grokbot.decision import DecisionOutcome
from grokbot.llm.schema import Action as ModelAction
from grokbot.llm.schema import TradingDecision
from grokbot.models import OrderBook
from grokbot.strategy.base import Action, Signal

from .conftest import make_book


class FakeBinanceClient:
    """Exchange client double that serves deterministic books."""

    def __init__(self, books: list[OrderBook]):
        self.books = books
        self.index = 0
        self.filter_calls = 0
        self.kline_calls = 0

    def get_books(self, symbols, depth: int = 20):
        self.index += 1
        book = self.books[(self.index - 1) % len(self.books)]
        return {symbol: book for symbol in symbols}

    def symbol_filters(self, symbol: str):
        self.filter_calls += 1
        return {"tick_size": Decimal("0.01"), "step_size": Decimal("0.001")}

    def get_klines(self, symbol: str, interval: str = "15m", limit: int = 100):
        self.kline_calls += 1
        return []

    def has_credentials(self) -> bool:
        return False


class FakeDecisionEngine:
    """Decision engine double that returns a canned proposal."""

    def __init__(self, decision: TradingDecision | None = None, *, degraded: bool = False):
        self.decision = decision
        self.degraded = degraded
        self.calls = 0

    def decide(self, symbol, snapshot, portfolio=None) -> DecisionOutcome:
        self.calls += 1
        if self.degraded or self.decision is None:
            return DecisionOutcome(
                symbol=symbol,
                degraded=True,
                error="model unavailable",
                signal=Signal(
                    action=Action.HOLD,
                    token_id=symbol,
                    reason="model unavailable",
                    strategy="grok",
                ),
            )
        signal = Signal(
            action=Action.BUY,
            token_id=symbol,
            price=snapshot.ask,
            confidence=self.decision.confidence,
            size_weight=0.4,
            reason=self.decision.rationale,
            strategy="grok",
            metadata={
                "stop_loss": self.decision.stop_loss,
                "take_profit": self.decision.take_profit,
                "decision_id": "test",
            },
        )
        return DecisionOutcome(symbol=symbol, decision=self.decision, signal=signal)


def buy_proposal(symbol: str = "BTCUSDT", **overrides: Any) -> TradingDecision:
    payload = {
        "action": "BUY",
        "symbol": symbol,
        "confidence": 0.8,
        "suggested_position_pct": 0.1,
        "stop_loss": 0.39,
        "take_profit": 0.48,
        "rationale": "momentum",
        "time_horizon": "4h",
    }
    payload.update(overrides)
    return TradingDecision.from_dict(payload)


@pytest.fixture()
def tmp_settings(settings, tmp_path):
    """Settings that write their audit database into the temporary folder."""
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    return settings


def test_paper_run_executes_a_buy_proposal(tmp_settings):
    tmp_settings.mode = "paper"
    tmp_settings.risk.bankroll = 1000.0
    client = FakeBinanceClient(
        [make_book("BTCUSDT", bid="0.40", ask="0.42", bid_size="500", ask_size="200")]
    )
    engine = FakeDecisionEngine(buy_proposal())
    app = TradingApp(tmp_settings, client=client, decision_engine=engine)
    status = app.run(duration_s=0.2, max_iterations=1)

    assert engine.calls == 1
    assert status.orders_submitted == 1
    assert status.orders_blocked == 0
    assert status.decisions == 1
    assert status.degraded_decisions == 0
    position = app.portfolio.positions["BTCUSDT"]
    assert position.size > 0
    assert client.filter_calls == 1  # the tick size is fetched once per symbol


def test_degraded_model_never_trades(tmp_settings):
    tmp_settings.mode = "paper"
    client = FakeBinanceClient([make_book("BTCUSDT", bid="0.40", ask="0.42")])
    engine = FakeDecisionEngine(degraded=True)
    app = TradingApp(tmp_settings, client=client, decision_engine=engine)
    status = app.run(duration_s=0.2, max_iterations=1)

    assert engine.calls == 1
    assert status.orders_submitted == 0
    assert status.degraded_decisions == 1
    assert status.equity == pytest.approx(1000.0)


def test_decisions_are_audited(tmp_settings):
    tmp_settings.mode = "paper"
    client = FakeBinanceClient([make_book("BTCUSDT", bid="0.40", ask="0.42", ask_size="200")])
    app = TradingApp(
        tmp_settings, client=client, decision_engine=FakeDecisionEngine(buy_proposal())
    )
    app.run(duration_s=0.2, max_iterations=1)

    # The app closes its audit store on shutdown, so read the file again.
    store = AuditStore(tmp_settings.monitoring.audit_db_path)
    try:
        rows = store.decisions(symbol="BTCUSDT")
        assert rows, "the decision must be recorded in the audit store"
        assert rows[0]["action"] == "BUY"
        orders = store.orders()
        assert orders and orders[0]["symbol"] == "BTCUSDT"
    finally:
        store.close()


def test_kill_switch_stops_trading(tmp_settings):
    from grokbot.killswitch import engage

    tmp_settings.mode = "paper"
    engage("test stop", tmp_settings.monitoring.kill_switch_path)
    client = FakeBinanceClient([make_book("BTCUSDT", bid="0.40", ask="0.42", ask_size="200")])
    engine = FakeDecisionEngine(buy_proposal())
    app = TradingApp(tmp_settings, client=client, decision_engine=engine)
    status = app.run(duration_s=0.2, max_iterations=1)

    assert status.orders_submitted == 0
    assert engine.calls == 0  # the model is not even asked
    assert status.kill_switch is True


def test_protective_stop_loss_closes_the_position(tmp_settings):
    tmp_settings.mode = "paper"
    client = FakeBinanceClient(
        [
            make_book("BTCUSDT", bid="0.40", ask="0.42", bid_size="500", ask_size="200"),
            make_book("BTCUSDT", bid="0.37", ask="0.38", bid_size="500", ask_size="200"),
        ]
    )
    engine = FakeDecisionEngine(buy_proposal(stop_loss=0.39))
    app = TradingApp(tmp_settings, client=client, decision_engine=engine)
    app.run(duration_s=0.5, max_iterations=2)

    position = app.portfolio.positions.get("BTCUSDT")
    assert position is not None
    # The position was opened and then closed again by the protective exit.
    assert position.size == 0


def test_app_reports_status(tmp_settings):
    tmp_settings.mode = "paper"
    app = TradingApp(tmp_settings, client=FakeBinanceClient([make_book("BTCUSDT")]))
    status = app.status()
    assert status.mode == "paper"
    assert status.equity == pytest.approx(1000.0)


def test_build_app_configures_logging(tmp_settings):
    tmp_settings.mode = "paper"
    tmp_settings.monitoring.log_file = "logs/test-grokbot.log"
    app = build_app(tmp_settings, client=FakeBinanceClient([make_book("BTCUSDT")]))
    assert app.settings.mode == "paper"


def test_shutdown_cancels_open_orders(tmp_settings):
    tmp_settings.mode = "paper"
    app = TradingApp(tmp_settings, client=FakeBinanceClient([make_book("BTCUSDT")]))
    app.shutdown()
    assert app.guards.open_orders == {}


def test_doctor_reports_missing_symbols_and_keys(tmp_settings, monkeypatch):
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    tmp_settings.symbols = []
    tmp_settings.grok.enabled = True
    report = doctor(tmp_settings, check_network=False)
    names = {check["name"]: check for check in report["checks"]}
    assert names["symbols"]["ok"] is False
    assert names["grok-api-key"]["ok"] is False
    assert report["ok"] is False


def test_doctor_is_ok_when_configured(tmp_settings, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test")
    tmp_settings.grok.enabled = True
    report = doctor(tmp_settings, check_network=False)
    assert report["ok"] is True


def test_audit_rows_are_json_serialisable(tmp_settings):
    tmp_settings.mode = "paper"
    client = FakeBinanceClient([make_book("BTCUSDT", bid="0.40", ask="0.42", ask_size="200")])
    app = TradingApp(
        tmp_settings, client=client, decision_engine=FakeDecisionEngine(buy_proposal())
    )
    app.run(duration_s=0.2, max_iterations=1)
    rows = AuditStore(tmp_settings.monitoring.audit_db_path).decisions()
    json.dumps(rows, default=str)  # must not raise
