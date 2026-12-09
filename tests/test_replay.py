"""Replay of recorded model decisions through the deterministic chain."""
from __future__ import annotations

import json

from grokbot.llm.schema import TradingDecision
from grokbot.simulation.replay import replay_decisions
from grokbot.strategy.grok_strategy import RecordedDecisionStrategy
from grokbot.strategy.strategies import create_strategy

from .conftest import make_book


def recorded(symbol: str = "BTCUSDT", **overrides) -> dict:
    payload = {
        "action": "BUY",
        "symbol": symbol,
        "confidence": 0.8,
        "suggested_position_pct": 0.1,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    payload.update(overrides)
    return payload


def test_strategy_is_registered():
    assert create_strategy("grok").name == "grok"
    assert create_strategy("grok_replay").name == "grok_replay"


def test_recorded_strategy_consumes_decisions_in_order():
    strategy = RecordedDecisionStrategy.from_audit_rows(
        [{"symbol": "BTCUSDT", "raw_response": json.dumps(recorded())}]
    )
    assert strategy.remaining == 1


def test_recorded_strategy_skips_unparsable_rows():
    strategy = RecordedDecisionStrategy.from_audit_rows(
        [{"symbol": "BTCUSDT", "raw_response": "not json"}]
    )
    assert strategy.remaining == 0


def test_from_json_file(tmp_path):
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps({"decisions": [recorded()]}), encoding="utf-8")
    strategy = RecordedDecisionStrategy.from_json_file(path)
    assert strategy.remaining == 1


def test_replay_produces_orders(settings):
    settings.risk.bankroll = 1000.0
    settings.risk.min_order_size = 0.001
    settings.risk.max_order_size = 500.0
    books = [make_book("BTCUSDT", bid="40", ask="41", bid_size="500", ask_size="500")]
    result = replay_decisions(settings, books, [{"symbol": "BTCUSDT", "raw_response": json.dumps(recorded())}])
    assert result.config["replayed_decisions"] == 1
    assert result.config["consumed_decisions"] == 1
    assert len(result.orders) == 1
    assert result.orders[0].ok is True


def test_replay_applies_the_same_screening_rules(settings):
    settings.risk.bankroll = 1000.0
    settings.risk.min_order_size = 0.001
    settings.risk.max_order_size = 500.0
    books = [make_book("BTCUSDT", bid="40", ask="41", bid_size="500", ask_size="500")]
    # The proposal has no stop loss, so the deterministic screen rejects it.
    result = replay_decisions(
        settings,
        books,
        [{"symbol": "BTCUSDT", "raw_response": json.dumps(recorded(stop_loss=None))}],
    )
    assert result.config["consumed_decisions"] == 1
    assert not result.orders or not result.orders[0].ok


def test_replay_can_be_restricted_to_one_symbol(settings):
    books = [make_book("BTCUSDT", bid="40", ask="41", bid_size="500", ask_size="500")]
    decisions = [
        {"symbol": "BTCUSDT", "raw_response": json.dumps(recorded("BTCUSDT"))},
        {"symbol": "ETHUSDT", "raw_response": json.dumps(recorded("ETHUSDT"))},
    ]
    result = replay_decisions(settings, books, decisions, symbol="ETHUSDT")
    assert result.config["replayed_decisions"] == 1


def test_replay_accepts_bare_decision_dicts(settings):
    settings.risk.bankroll = 1000.0
    settings.risk.min_order_size = 0.001
    settings.risk.max_order_size = 500.0
    books = [make_book("BTCUSDT", bid="40", ask="41", bid_size="500", ask_size="500")]
    result = replay_decisions(settings, books, [recorded()])
    assert result.config["replayed_decisions"] == 1


def test_decision_schema_roundtrip():
    decision = TradingDecision.from_dict(recorded())
    assert decision.action.value == "BUY"
    assert decision.to_dict()["symbol"] == "BTCUSDT"
