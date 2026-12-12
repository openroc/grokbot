"""The decision layer: screening, degradation and timeouts."""
from __future__ import annotations

import time

import pytest

from grokbot.config import RiskConfig
from grokbot.decision import (
    DecisionEngine,
    SnapshotBuilder,
    screen_decision,
    size_weight,
    stop_on_correct_side,
)
from grokbot.llm.grok import DecisionResult
from grokbot.llm.schema import TradingDecision
from grokbot.models import MarketSnapshot, Portfolio
from grokbot.strategy.base import Action

from .conftest import make_book


def proposal(**overrides) -> TradingDecision:
    payload = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 0.8,
        "position_percent": 10.0,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    payload.update(overrides)
    return TradingDecision.from_dict(payload)


def snapshot(symbol: str = "BTCUSDT") -> MarketSnapshot:
    snap = MarketSnapshot(symbol=symbol)
    snap.bid = 40.0
    snap.ask = 41.0
    snap.price = 40.5
    return snap


def risk_config() -> RiskConfig:
    config = RiskConfig()
    config.min_confidence = 0.55
    config.require_stop_loss = True
    return config


def test_buy_proposal_becomes_a_signal():
    signal = screen_decision(proposal(), snapshot(), risk_config())
    assert signal.action is Action.BUY
    assert signal.price == 41.0  # buys lift the offer
    assert signal.confidence == pytest.approx(0.8)
    assert signal.metadata["stop_loss"] == 39.0


def test_sell_proposal_uses_the_bid():
    # A sell is priced at the bid (40.0); its take profit has to sit below
    # that price, so it is 30.0 here.
    signal = screen_decision(
        proposal(action="SELL", stop_loss=45.0, take_profit=30.0), snapshot(), risk_config()
    )
    assert signal.action is Action.SELL
    assert signal.price == 40.0


def test_symbol_mismatch_is_rejected():
    signal = screen_decision(proposal(symbol="ETHUSDT"), snapshot(), risk_config())
    assert signal.action is Action.HOLD
    assert "symbol mismatch" in signal.reason


def test_low_confidence_is_rejected():
    signal = screen_decision(proposal(confidence=0.2), snapshot(), risk_config())
    assert signal.action is Action.HOLD
    assert "confidence" in signal.reason


def test_missing_stop_loss_is_rejected():
    signal = screen_decision(
        proposal(stop_loss=None), snapshot(), risk_config()
    )
    assert signal.action is Action.HOLD
    assert "no stop loss" in signal.reason


def test_stop_loss_on_the_wrong_side_is_rejected():
    signal = screen_decision(proposal(stop_loss=50.0), snapshot(), risk_config())
    assert signal.action is Action.HOLD
    assert "wrong side" in signal.reason


def test_hold_action_stays_hold():
    signal = screen_decision(proposal(action="HOLD"), snapshot(), risk_config())
    assert signal.action is Action.HOLD


def test_size_weight_is_capped():
    # ``position_percent`` is a percentage of the bankroll and is converted
    # into a fraction once; the per-market cap is enforced by the risk
    # manager, not by the weight.
    risk = risk_config()
    risk.max_position_per_market = 0.25
    assert size_weight(12.5, risk) == pytest.approx(0.125)
    assert size_weight(10.0, risk) == pytest.approx(0.10)
    assert size_weight(100.0, risk) == 1.0
    assert size_weight(250.0, risk) == 1.0
    assert size_weight(-1.0, risk) == 0.0


def test_stop_on_correct_side():
    assert stop_on_correct_side(Action.BUY, 100.0, 90.0) is True
    assert stop_on_correct_side(Action.BUY, 100.0, 110.0) is False
    assert stop_on_correct_side(Action.SELL, 100.0, 110.0) is True
    assert stop_on_correct_side(Action.SELL, 100.0, 90.0) is False
    assert stop_on_correct_side(Action.BUY, 100.0, None) is True


def test_snapshot_builder_uses_the_book():
    builder = SnapshotBuilder()
    snap = builder.build("BTCUSDT", make_book("BTCUSDT", bid="40", ask="41"), Portfolio())
    assert snap.symbol == "BTCUSDT"
    assert float(snap.bid) == 40.0
    assert float(snap.ask) == 41.0


def test_snapshot_builder_computes_indicators():
    candles = [
        {
            "open_time": index,
            "open": "40.0",
            "high": "41.0",
            "low": "39.0",
            "close": "40.5",
            "volume": "10",
            "close_time": index,
        }
        for index in range(30)
    ]
    builder = SnapshotBuilder(candles_provider=lambda symbol: candles)
    snap = builder.build("BTCUSDT", make_book("BTCUSDT"), Portfolio())
    assert snap.indicators
    assert "rsi_14" in snap.indicators


class FakeGrokClient:
    """Grok client double."""

    def __init__(self, result: DecisionResult | None = None, delay: float = 0.0):
        self.result = result or DecisionResult(decision=None, raw={}, error="boom", degraded=True)
        self.delay = delay
        self.calls = 0
        self.config = type("Cfg", (), {"timeout_s": 1.0})()

    def decide(self, request) -> DecisionResult:
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return self.result


def test_engine_degrades_on_model_failure():
    client = FakeGrokClient()
    engine = DecisionEngine(client, risk_config(), timeout_s=1.0)
    outcome = engine.decide("BTCUSDT", snapshot(), Portfolio())
    assert outcome.degraded is True
    assert outcome.signal.action is Action.HOLD
    assert outcome.signal is not None


def test_engine_degrades_on_timeout():
    client = FakeGrokClient(delay=0.5)
    engine = DecisionEngine(client, risk_config(), timeout_s=0.05)
    outcome = engine.decide("BTCUSDT", snapshot(), Portfolio())
    assert outcome.degraded is True
    assert "timeout" in outcome.error


def test_engine_screens_a_valid_proposal():
    client = FakeGrokClient(
        DecisionResult(decision=proposal(), raw={}, prompt_tokens=10, completion_tokens=5)
    )
    engine = DecisionEngine(client, risk_config(), timeout_s=1.0)
    outcome = engine.decide("BTCUSDT", snapshot(), Portfolio())
    assert outcome.degraded is False
    assert outcome.signal is not None and outcome.signal.action is Action.BUY
    assert outcome.prompt_tokens == 10
