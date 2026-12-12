"""Strict JSON schema for the Grok trade-proposal payload.

Grok only *proposes* trades; deterministic risk code validates and executes
them.  This module defines the wire format of a proposal and the parsing
rules that turn a raw model response into a :class:`TradingDecision`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from ..errors import GrokBotError

#: Number of characters that roughly equals one token (rough heuristic).
CHARS_PER_TOKEN = 4

#: Reasoning blocks emitted by thinking models (MiniMax, DeepSeek-R1, ...).
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
#: Markdown code fences around a JSON payload.
_CODE_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")


class DecisionError(GrokBotError):
    """The model payload could not be parsed into a valid decision."""


class Action(str, Enum):
    """Actions the model is allowed to propose."""

    BUY = "BUY"
    SELL = "SELL"
    CLOSE = "CLOSE"
    HOLD = "HOLD"
    ADJUST_SL_TP = "ADJUST_SL_TP"

    @classmethod
    def parse(cls, value: Any) -> "Action":
        """Parse ``value`` case-insensitively into an :class:`Action`."""
        if isinstance(value, Action):
            return value
        if not isinstance(value, str):
            raise DecisionError(f"action must be a string, got {type(value).__name__}")
        text = value.strip().upper()
        for member in cls:
            if member.value == text:
                return member
        allowed = ", ".join(m.value for m in cls)
        raise DecisionError(f"unknown action '{value}' (allowed: {allowed})")


def _require_number(value: Any, name: str, *, low: float, high: float) -> float:
    """Validate that ``value`` is a number within ``[low, high]``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionError(f"{name} must be a number, got {type(value).__name__}")
    number = float(value)
    if number < low or number > high:
        raise DecisionError(f"{name} must be in [{low}, {high}], got {number}")
    return number


def _require_optional_positive(value: Any, name: str) -> float | None:
    """Validate that ``value`` is ``None`` or a strictly positive number."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionError(f"{name} must be null or a number, got {type(value).__name__}")
    number = float(value)
    if number <= 0:
        raise DecisionError(f"{name} must be positive, got {number}")
    return number


def _require_text(value: Any, name: str) -> str:
    """Validate that ``value`` is a string."""
    if not isinstance(value, str):
        raise DecisionError(f"{name} must be a string, got {type(value).__name__}")
    return value


@dataclass(frozen=True)
class TradingDecision:
    """A single trade proposal produced by the model."""

    action: Action
    symbol: str
    confidence: float = 0.0
    suggested_position_pct: float = 0.0
    stop_loss: float | None = None
    take_profit: float | None = None
    rationale: str = ""
    time_horizon: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TradingDecision":
        """Build a decision from a decoded JSON object.

        Raises:
            DecisionError: if any field violates the schema.
        """
        if not isinstance(data, Mapping):
            raise DecisionError(f"decision payload must be an object, got {type(data).__name__}")

        action = Action.parse(data.get("action"))

        symbol = data.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise DecisionError("symbol must be a non-empty string")
        symbol = symbol.strip()

        confidence = _require_number(data.get("confidence", 0.0), "confidence", low=0.0, high=1.0)
        position_pct = _require_number(
            data.get("suggested_position_pct", 0.0), "suggested_position_pct", low=0.0, high=1.0
        )
        stop_loss = _require_optional_positive(data.get("stop_loss"), "stop_loss")
        take_profit = _require_optional_positive(data.get("take_profit"), "take_profit")
        rationale = _require_text(data.get("rationale", ""), "rationale")
        time_horizon = _require_text(data.get("time_horizon", ""), "time_horizon")

        return cls(
            action=action,
            symbol=symbol,
            confidence=confidence,
            suggested_position_pct=position_pct,
            stop_loss=stop_loss,
            take_profit=take_profit,
            rationale=rationale,
            time_horizon=time_horizon,
            raw=dict(data),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the decision as a plain JSON-serialisable dictionary."""
        return {
            "action": self.action.value,
            "symbol": self.symbol,
            "confidence": self.confidence,
            "suggested_position_pct": self.suggested_position_pct,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "rationale": self.rationale,
            "time_horizon": self.time_horizon,
        }


#: Flat JSON Schema describing a trading decision (all properties required).
DECISION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "action",
        "symbol",
        "confidence",
        "suggested_position_pct",
        "stop_loss",
        "take_profit",
        "rationale",
        "time_horizon",
    ],
    "properties": {
        "action": {
            "type": "string",
            "enum": [member.value for member in Action],
            "description": "Proposed action.",
        },
        "symbol": {"type": "string", "description": "Market symbol, e.g. BTCUSDT."},
        "confidence": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Confidence in the proposal between 0 and 1.",
        },
        "suggested_position_pct": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Suggested position size as a fraction of the bankroll.",
        },
        "stop_loss": {
            # ``anyOf`` instead of ``"type": ["number", "null"]``: several
            # OpenAI-compatible gateways (oneapi -> MiniMax) reject a union
            # ``type`` array but accept ``anyOf``.
            "anyOf": [{"type": "number", "exclusiveMinimum": 0}, {"type": "null"}],
            "description": "Stop-loss price; required for BUY/SELL/CLOSE.",
        },
        "take_profit": {
            "anyOf": [{"type": "number", "exclusiveMinimum": 0}, {"type": "null"}],
            "description": "Take-profit price; may be null.",
        },
        "rationale": {"type": "string", "description": "Short explanation of the proposal."},
        "time_horizon": {"type": "string", "description": "Expected holding period."},
    },
}


def build_response_format() -> dict[str, Any]:
    """Return the xAI/OpenAI ``response_format`` payload for strict JSON output."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "trading_decision",
            "strict": True,
            "schema": DECISION_JSON_SCHEMA,
        },
    }


def estimate_tokens(text: str) -> int:
    """Rough token estimate for ``text`` (4 characters per token)."""
    return max(1, len(text) // CHARS_PER_TOKEN)


def strip_reasoning(text: str) -> str:
    """Remove reasoning blocks from a model response.

    Thinking models (MiniMax, DeepSeek-R1, ...) may return their chain of
    thought inline, wrapped in ``<think>...</think>``, before the actual
    answer.  The reasoning is not part of the JSON payload and must not be
    parsed as such.

    Args:
        text: Raw assistant content.

    Returns:
        The content without reasoning blocks.
    """
    if not text:
        return ""
    cleaned = _THINK_BLOCK.sub("", text)
    if re.search(r"<think>", cleaned, re.IGNORECASE):
        # Unterminated block: the model was cut off.  Keep the answer that
        # came before the reasoning started and drop the fragment.
        cut = re.search(r"<think>", cleaned, re.IGNORECASE)
        if cut is not None:
            cleaned = cleaned[: cut.start()]
    return cleaned.strip()


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first JSON object from a raw model response.

    Tolerates reasoning blocks, markdown code fences and leading prose such as
    "Here is the decision:".

    Args:
        text: Raw assistant content.

    Returns:
        The decoded JSON object.

    Raises:
        DecisionError: when no JSON object can be decoded.
    """
    cleaned = strip_reasoning(text)
    cleaned = _CODE_FENCE.sub("", cleaned).strip()
    start = cleaned.find("{")
    if start == -1:
        raise DecisionError("no JSON object found in model response")
    for end in _object_ends(cleaned, start):
        try:
            data = json.loads(cleaned[start : end + 1])
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    raise DecisionError("invalid or unterminated JSON object in model response")


def _object_ends(text: str, start: int) -> list[int]:
    """Return the indices at which the JSON object starting at ``start`` closes.

    Braces inside string literals are ignored, so a rationale containing
    ``"}"`` does not truncate the object.
    """
    ends: list[int] = []
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                ends.append(index)
    return ends


__all__ = [
    "Action",
    "DecisionError",
    "TradingDecision",
    "DECISION_JSON_SCHEMA",
    "build_response_format",
    "estimate_tokens",
    "strip_reasoning",
    "extract_json_object",
]
