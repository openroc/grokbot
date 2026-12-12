"""Tests for the strict trading-decision schema."""
from __future__ import annotations

import pytest

from grokbot.llm.schema import (
    DECISION_JSON_SCHEMA,
    Action,
    DecisionError,
    TradingDecision,
    build_response_format,
)

VALID = {
    "action": "BUY",
    "symbol": "BTCUSDT",
    "confidence": 0.8,
    "position_percent": 10.0,
    "stop_loss": 60000.0,
    "take_profit": 66000.0,
    "rationale": "breakout",
    "time_horizon": "4h",
}


def test_valid_payload_parses():
    decision = TradingDecision.from_dict(VALID)
    assert decision.action is Action.BUY
    assert decision.symbol == "BTCUSDT"
    assert decision.confidence == 0.8
    assert decision.position_percent == 10.0
    assert decision.stop_loss == 60000.0
    assert decision.take_profit == 66000.0
    assert decision.rationale == "breakout"
    assert decision.time_horizon == "4h"


def test_action_is_case_insensitive():
    decision = TradingDecision.from_dict({**VALID, "action": "hold"})
    assert decision.action is Action.HOLD


def test_extra_keys_are_kept_in_raw():
    decision = TradingDecision.from_dict({**VALID, "notes": "extra"})
    assert decision.raw["notes"] == "extra"
    assert decision.action is Action.BUY


def test_missing_optional_keys_use_defaults():
    decision = TradingDecision.from_dict({"action": "SELL", "symbol": "ETHUSDT"})
    assert decision.confidence == 0.0
    assert decision.position_percent == 0.0
    assert decision.stop_loss is None
    assert decision.take_profit is None
    assert decision.rationale == ""
    assert decision.time_horizon == ""


@pytest.mark.parametrize(
    "payload",
    [
        {**VALID, "action": "FLY"},
        {**VALID, "action": 7},
        {**VALID, "symbol": ""},
        {**VALID, "symbol": 42},
        {**VALID, "confidence": 150.0},
        {**VALID, "confidence": -0.1},
        {**VALID, "confidence": "high"},
        {**VALID, "position_percent": 150.0},
        {**VALID, "position_percent": -1.0},
        {**VALID, "position_percent": "10%"},
        {**VALID, "position_percent": True},
        {**VALID, "stop_loss": -1.0},
        {**VALID, "stop_loss": "abc"},
        {**VALID, "take_profit": 0.0},
        {**VALID, "rationale": 5},
        {**VALID, "time_horizon": None},
    ],
)
def test_invalid_payloads_raise_decision_error(payload):
    with pytest.raises(DecisionError):
        TradingDecision.from_dict(payload)


def test_to_dict_roundtrip():
    decision = TradingDecision.from_dict(VALID)
    assert decision.to_dict()["action"] == "BUY"
    assert decision.to_dict()["symbol"] == "BTCUSDT"


def test_build_response_format_shape():
    fmt = build_response_format()
    assert fmt["type"] == "json_schema"
    js = fmt["json_schema"]
    assert js["name"] == "trading_decision"
    assert js["strict"] is True
    assert js["schema"] is DECISION_JSON_SCHEMA


def test_decision_json_schema_structure():
    assert DECISION_JSON_SCHEMA["type"] == "object"
    assert DECISION_JSON_SCHEMA["additionalProperties"] is False
    properties = DECISION_JSON_SCHEMA["properties"]
    assert len(properties) == 8
    assert set(properties) == {
        "action",
        "symbol",
        "confidence",
        "position_percent",
        "stop_loss",
        "take_profit",
        "rationale",
        "time_horizon",
    }
    assert set(DECISION_JSON_SCHEMA["required"]) == set(properties)
