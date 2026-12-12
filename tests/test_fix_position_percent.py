"""Regression tests for the position-size unit contract.

The model answered ``suggested_position_pct: 3.0`` meaning *3%* while the
schema required a fraction in ``[0, 1]``.  The valid BUY proposal was
therefore rejected by the schema check, the decision degraded to ``DEGRADED``
and no order was ever placed.

The wire contract is now a percentage (``position_percent``: ``3`` means 3%
of the bankroll) and the fraction is derived exactly once, in
:func:`grokbot.decision.size_weight`.
"""
from __future__ import annotations

import json
import logging

import pytest

from grokbot.config import GrokConfig, RiskConfig
from grokbot.decision import screen_decision, size_weight
from grokbot.llm.grok import DecisionRequest, GrokClient
from grokbot.llm.prompts import DEFAULT_SYSTEM_PROMPT
from grokbot.llm.schema import (
    DECISION_JSON_SCHEMA,
    DecisionError,
    TradingDecision,
)
from grokbot.models import MarketSnapshot, Portfolio
from grokbot.strategy.base import Action, StrategyContext
from grokbot.strategy.grok_strategy import RecordedDecisionStrategy

from .conftest import make_book


def _proposal(**overrides) -> dict:
    payload = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 0.8,
        "position_percent": 3.0,
        "stop_loss": 39000.0,
        "take_profit": 42000.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    payload.update(overrides)
    return payload


def _snapshot() -> MarketSnapshot:
    snap = MarketSnapshot(symbol="BTCUSDT")
    snap.bid = 40000.0
    snap.ask = 40100.0
    snap.price = 40050.0
    return snap


def _risk() -> RiskConfig:
    risk = RiskConfig()
    risk.min_confidence = 0.55
    risk.require_stop_loss = True
    return risk


def _client(content: str) -> GrokClient:
    """A client whose transport always answers with ``content``."""

    def transport(method, url, payload):
        return {
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    return GrokClient(
        config=GrokConfig(api_key_env="TEST_XAI_KEY"),
        transport=transport,
    )


# -- the unit contract ------------------------------------------------------
def test_three_percent_is_three_percent_and_survives_the_screen():
    # This is the exact payload the model produced in the paper run.
    decision = TradingDecision.from_dict(_proposal(position_percent=3.0))
    assert decision.position_percent == 3.0

    signal = screen_decision(decision, _snapshot(), _risk())
    assert signal.action is Action.BUY
    assert signal.size_weight == pytest.approx(0.03)
    assert signal.metadata["position_percent"] == 3.0


def test_one_percent_is_one_percent_not_the_whole_bankroll():
    decision = TradingDecision.from_dict(_proposal(position_percent=1.0))
    signal = screen_decision(decision, _snapshot(), _risk())
    assert signal.size_weight == pytest.approx(0.01)


def test_size_weight_converts_percent_to_fraction():
    risk = _risk()
    assert size_weight(3.0, risk) == pytest.approx(0.03)
    assert size_weight(0.5, risk) == pytest.approx(0.005)
    assert size_weight(100.0, risk) == 1.0
    assert size_weight(250.0, risk) == 1.0
    assert size_weight(-5.0, risk) == 0.0


def test_percent_outside_the_range_is_rejected():
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(position_percent=150.0))
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(position_percent=-1.0))
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(position_percent="3%"))


def test_percent_roundtrip_keeps_the_value():
    decision = TradingDecision.from_dict(_proposal(position_percent=3.0))
    assert decision.to_dict()["position_percent"] == 3.0
    assert TradingDecision.from_dict(decision.to_dict()).position_percent == 3.0


# -- the model may still use the legacy key ---------------------------------
def test_legacy_key_is_read_as_a_percentage():
    """A legacy value above 1.0 cannot come from the old schema: it is a percent."""
    payload = _proposal()
    payload.pop("position_percent")
    payload["suggested_position_pct"] = 3.0

    decision = TradingDecision.from_dict(payload)
    assert decision.position_percent == 3.0
    assert screen_decision(decision, _snapshot(), _risk()).size_weight == pytest.approx(0.03)


def test_legacy_fraction_is_read_as_a_fraction_of_the_bankroll():
    """The old contract stored a fraction: 0.1 means 10%, not 0.1%.

    The legacy key is converted with the same rule the replay uses, so a
    proposal that is traded and a proposal that is replayed mean the same.
    """
    payload = _proposal()
    payload.pop("position_percent")
    payload["suggested_position_pct"] = 0.1

    decision = TradingDecision.from_dict(payload)
    assert decision.position_percent == 10.0
    assert screen_decision(decision, _snapshot(), _risk()).size_weight == pytest.approx(0.1)


def test_the_live_parser_and_the_replay_agree_on_the_legacy_key():
    """The same payload must not mean two different sizes."""
    for legacy in (0.1, 3.0):
        payload = {
            "action": "BUY",
            "symbol": "BTCUSDT",
            "confidence": 0.8,
            "suggested_position_pct": legacy,
            "stop_loss": 39.0,
            "take_profit": 48.0,
            "rationale": "breakout",
            "time_horizon": "4h",
        }
        live = TradingDecision.from_dict(dict(payload))
        strategy = RecordedDecisionStrategy.from_audit_rows(
            [{"symbol": "BTCUSDT", "raw_response": json.dumps(payload)}]
        )
        replayed = strategy.on_book(
            StrategyContext(
                book=make_book("BTCUSDT", bid="40", ask="41"),
                portfolio=Portfolio(),
            )
        )
        assert live.position_percent == pytest.approx(replayed.size_weight * 100.0)


def test_legacy_key_is_logged(caplog):
    payload = _proposal()
    payload.pop("position_percent")
    payload["suggested_position_pct"] = 3.0

    with caplog.at_level(logging.WARNING, logger="grokbot.llm.schema"):
        TradingDecision.from_dict(payload)

    assert any("deprecated" in record.message for record in caplog.records)


def test_a_valid_proposal_is_not_degraded_end_to_end(monkeypatch):
    monkeypatch.setenv("TEST_XAI_KEY", "test-key")
    content = json.dumps(_proposal(position_percent=3.0))
    client = _client(content)

    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 40050.0}))

    assert result.degraded is False
    assert result.error == ""
    assert result.decision is not None
    assert result.decision.position_percent == 3.0


# -- recorded (legacy) audit rows keep their old meaning -------------------
def test_legacy_audit_row_keeps_its_fraction_meaning():
    # Rows written before the percent contract stored a fraction.
    legacy = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 0.8,
        "suggested_position_pct": 0.1,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    strategy = RecordedDecisionStrategy.from_audit_rows(
        [{"symbol": "BTCUSDT", "raw_response": json.dumps(legacy)}]
    )
    signal = strategy.on_book(
        StrategyContext(
            book=make_book("BTCUSDT", bid="40", ask="41"),
            portfolio=Portfolio(),
        )
    )
    assert signal.action is Action.BUY
    assert signal.size_weight == pytest.approx(0.1)


def test_new_audit_row_replays_with_the_same_weight():
    current = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 0.8,
        "position_percent": 10.0,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    strategy = RecordedDecisionStrategy.from_audit_rows(
        [{"symbol": "BTCUSDT", "raw_response": json.dumps(current)}]
    )
    signal = strategy.on_book(
        StrategyContext(
            book=make_book("BTCUSDT", bid="40", ask="41"),
            portfolio=Portfolio(),
        )
    )
    assert signal.size_weight == pytest.approx(0.1)


def test_legacy_row_with_a_percentage_value_is_not_inflated():
    # A legacy value above 1.0 cannot come from the old schema (it capped the
    # field at 1.0), so it is a percentage of the bankroll: 3 % stays 3 %.
    legacy = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 0.8,
        "suggested_position_pct": 3.0,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    strategy = RecordedDecisionStrategy.from_audit_rows(
        [{"symbol": "BTCUSDT", "raw_response": json.dumps(legacy)}]
    )
    signal = strategy.on_book(
        StrategyContext(
            book=make_book("BTCUSDT", bid="40", ask="41"),
            portfolio=Portfolio(),
        )
    )
    assert signal.size_weight == pytest.approx(0.03)


# -- the model is told what the unit is -------------------------------------
def test_schema_exposes_the_percent_contract():
    properties = DECISION_JSON_SCHEMA["properties"]
    assert "position_percent" in properties
    assert "suggested_position_pct" not in properties
    assert properties["position_percent"]["maximum"] == 100.0
    assert "PERCENTAGE" in properties["position_percent"]["description"]
    assert "3 means 3%" in properties["position_percent"]["description"]
    assert "position_percent" in DECISION_JSON_SCHEMA["required"]


def test_prompt_states_the_unit_with_an_example():
    assert "position_percent" in DEFAULT_SYSTEM_PROMPT
    assert "never 0.03" in DEFAULT_SYSTEM_PROMPT
    assert "suggested_position_pct" not in DEFAULT_SYSTEM_PROMPT
