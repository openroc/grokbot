"""Regression tests for the confidence unit contract.

The model answered ``confidence: 45`` meaning *45%* while the schema required
a fraction in ``[0, 1]``.  The proposal was rejected by the schema check and
the decision degraded to ``DEGRADED``, so a perfectly usable signal was lost.

A percentage is now accepted and converted exactly once, at the parsing
boundary (:func:`grokbot.llm.schema._parse_confidence`).  Everything
downstream keeps working on a fraction in ``[0, 1]``.
"""
from __future__ import annotations

import json
import logging

import pytest

from grokbot.config import GrokConfig, RiskConfig
from grokbot.decision import screen_decision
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
def test_percentage_confidence_becomes_a_fraction():
    # This is the exact payload the model produced in the paper run.
    decision = TradingDecision.from_dict(_proposal(confidence=45))
    assert decision.confidence == pytest.approx(0.45)


def test_percentage_confidence_survives_the_screen():
    decision = TradingDecision.from_dict(_proposal(confidence=62))
    signal = screen_decision(decision, _snapshot(), _risk())
    assert signal.action is Action.BUY
    assert signal.confidence == pytest.approx(0.62)


def test_fraction_confidence_is_untouched():
    assert TradingDecision.from_dict(_proposal(confidence=0.62)).confidence == pytest.approx(0.62)
    assert TradingDecision.from_dict(_proposal(confidence=0.0)).confidence == 0.0
    assert TradingDecision.from_dict(_proposal(confidence=1.0)).confidence == 1.0


def test_out_of_range_confidence_is_rejected():
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(confidence=150.0))
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(confidence=-0.1))
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(confidence="high"))
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(_proposal(confidence=True))


def test_confidence_roundtrip_does_not_convert_twice():
    decision = TradingDecision.from_dict(_proposal(confidence=45))
    assert decision.to_dict()["confidence"] == pytest.approx(0.45)
    assert TradingDecision.from_dict(decision.to_dict()).confidence == pytest.approx(0.45)


def test_percentage_confidence_is_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="grokbot.llm.schema"):
        TradingDecision.from_dict(_proposal(confidence=45))

    assert any("percentage" in record.message for record in caplog.records)


def test_fraction_confidence_is_not_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="grokbot.llm.schema"):
        TradingDecision.from_dict(_proposal(confidence=0.62))

    assert not any("percentage" in record.message for record in caplog.records)


def test_a_valid_proposal_is_not_degraded_end_to_end(monkeypatch):
    monkeypatch.setenv("TEST_XAI_KEY", "test-key")
    content = json.dumps(_proposal(confidence=45))
    client = _client(content)

    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 40050.0}))

    assert result.degraded is False
    assert result.error == ""
    assert result.decision is not None
    assert result.decision.confidence == pytest.approx(0.45)


# -- recorded rows replay with the same meaning -----------------------------
def _replay(raw: dict):
    strategy = RecordedDecisionStrategy.from_audit_rows(
        [{"symbol": "BTCUSDT", "raw_response": json.dumps(raw)}]
    )
    return strategy.on_book(
        StrategyContext(
            book=make_book("BTCUSDT", bid="40", ask="41"),
            portfolio=Portfolio(),
        )
    )


def test_recorded_percentage_row_replays_as_a_fraction():
    recorded = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 62,
        "position_percent": 3.0,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    signal = _replay(recorded)
    assert signal.action is Action.BUY
    assert signal.confidence == pytest.approx(0.62)


def test_recorded_percentage_row_below_the_threshold_is_not_a_buy():
    recorded = {
        "action": "BUY",
        "symbol": "BTCUSDT",
        "confidence": 45,
        "position_percent": 3.0,
        "stop_loss": 39.0,
        "take_profit": 48.0,
        "rationale": "breakout",
        "time_horizon": "4h",
    }
    signal = _replay(recorded)
    # 45 % is read as 0.45, which is below the 0.55 minimum - the proposal is
    # rejected on the confidence rule, not on a unit mismatch.
    assert signal.action is Action.HOLD
    assert signal.metadata["confidence"] == pytest.approx(0.45)
    assert "confidence" in signal.metadata["rejected_reason"]


# -- the model is told what the unit is -------------------------------------
def test_schema_exposes_the_percent_tolerance():
    properties = DECISION_JSON_SCHEMA["properties"]
    assert properties["confidence"]["maximum"] == 100.0
    assert "percentage" in properties["confidence"]["description"]
    assert "45 means 45%" in properties["confidence"]["description"]


def test_prompt_states_the_unit_with_an_example():
    assert "confidence" in DEFAULT_SYSTEM_PROMPT
    assert "FRACTION" in DEFAULT_SYSTEM_PROMPT
    assert "never 62" in DEFAULT_SYSTEM_PROMPT
