"""Strict JSON schema for the Grok trade-proposal payload.

Grok only *proposes* trades; deterministic risk code validates and executes
them.  This module defines the wire format of a proposal and the parsing
rules that turn a raw model response into a :class:`TradingDecision`.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from ..errors import GrokBotError

logger = logging.getLogger(__name__)

#: Number of characters that roughly equals one token (rough heuristic).
CHARS_PER_TOKEN = 4

#: Wire key used before the percent contract (a fraction of the bankroll).
LEGACY_POSITION_KEY = "suggested_position_pct"

#: Largest position size the model may ask for, in percent of the bankroll.
MAX_POSITION_PERCENT = 100.0

#: Largest confidence value the model may send (read as a percentage).
MAX_CONFIDENCE_PERCENT = 100.0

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


def _parse_confidence(value: Any) -> float:
    """Read the model's confidence as a fraction in ``[0.0, 1.0]``.

    The wire contract is a **fraction** (``0.62`` means 62%).  Models often
    answer with a percentage instead (``45`` meaning 45%), and the gateway
    does not enforce the JSON schema, so a percentage is accepted and
    converted here instead of dropping a valid proposal.

    Args:
        value: Raw ``confidence`` value from the model payload.

    Returns:
        The confidence as a fraction in ``[0.0, 1.0]``.

    Raises:
        DecisionError: if the value is not a number in ``[0, 100]``.
    """
    number = _require_number(
        value, "confidence", low=0.0, high=MAX_CONFIDENCE_PERCENT
    )
    if number <= 1.0:
        return number
    logger.warning(
        "proposal sent confidence=%.4f as a percentage; it is read as %.4f (fraction)",
        number,
        number / 100.0,
    )
    return number / 100.0


def legacy_position_to_percent(value: float) -> float:
    """Convert a legacy ``suggested_position_pct`` value to the percent contract.

    The legacy field carried a **fraction** of the bankroll (``0.1`` = 10%),
    because the old schema capped it at ``1.0``.  A value above ``1.0`` cannot
    come from that era, so it is read as a percentage already (``3`` = 3%).

    This is the single conversion used by **both** the live parser and the
    replay of recorded audit rows, so a payload cannot mean one thing live and
    another thing hundred times larger (or smaller) on replay.

    Args:
        value: The raw legacy value.

    Returns:
        The position size as a percentage of the bankroll in ``[0, 100]``.
    """
    number = float(value)
    if number <= 1.0:
        # Old era: a fraction of the bankroll.
        return max(0.0, min(1.0, number)) * 100.0
    # Percent era: the value already is a percentage of the bankroll.
    return min(MAX_POSITION_PERCENT, number)


def _parse_position_percent(data: Mapping[str, Any]) -> float:
    """Read the requested position size as a percentage of the bankroll.

    The wire contract is a **percentage** (``3`` means 3% of the bankroll).
    The legacy key ``suggested_position_pct`` is still accepted and converted
    with :func:`legacy_position_to_percent` - the gateway does not enforce the
    JSON schema, so the model may keep answering with the old key and
    dropping the proposal would lose a valid signal.
    """
    if "position_percent" in data:
        return _require_number(
            data["position_percent"], "position_percent", low=0.0, high=MAX_POSITION_PERCENT
        )
    if LEGACY_POSITION_KEY in data:
        value = _require_number(
            data[LEGACY_POSITION_KEY], LEGACY_POSITION_KEY, low=0.0, high=MAX_POSITION_PERCENT
        )
        percent = legacy_position_to_percent(value)
        logger.warning(
            "proposal used the deprecated %s field; it is read as %.4g%% of the bankroll",
            LEGACY_POSITION_KEY,
            percent,
        )
        return percent
    return 0.0


@dataclass(frozen=True)
class TradingDecision:
    """A single trade proposal produced by the model.

    ``position_percent`` is the requested position size as a **percentage of
    the bankroll** (``3`` means 3%).  The fraction used for order sizing is
    derived from it, never stored twice.
    """

    action: Action
    symbol: str
    confidence: float = 0.0
    position_percent: float = 0.0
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

        confidence = _parse_confidence(data.get("confidence", 0.0))
        position_percent = _parse_position_percent(data)
        stop_loss = _require_optional_positive(data.get("stop_loss"), "stop_loss")
        take_profit = _require_optional_positive(data.get("take_profit"), "take_profit")
        rationale = _require_text(data.get("rationale", ""), "rationale")
        time_horizon = _require_text(data.get("time_horizon", ""), "time_horizon")

        return cls(
            action=action,
            symbol=symbol,
            confidence=confidence,
            position_percent=position_percent,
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
            "position_percent": self.position_percent,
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
        "position_percent",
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
            "maximum": 100.0,
            "description": (
                "Confidence in the proposal as a fraction between 0 and 1 "
                "(0.62 means 62%). A value above 1 is read as a percentage "
                "(45 means 45%)."
            ),
        },
        "position_percent": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 100.0,
            "description": (
                "Suggested position size as a PERCENTAGE of the bankroll: "
                "3 means 3% of the bankroll, never 0.03."
            ),
        },
        "stop_loss": {
            # ``anyOf`` instead of ``"type": ["number", "null"]``: several
            # OpenAI-compatible gateways (oneapi -> MiniMax) reject a union
            # ``type`` array but accept ``anyOf``.
            "anyOf": [{"type": "number", "exclusiveMinimum": 0}, {"type": "null"}],
            "description": (
                "Stop-loss price; required for BUY/SELL/CLOSE. "
                "For ADJUST_SL_TP it is the new stop loss, and null keeps the "
                "current one unchanged."
            ),
        },
        "take_profit": {
            "anyOf": [{"type": "number", "exclusiveMinimum": 0}, {"type": "null"}],
            "description": (
                "Take-profit price; may be null. For ADJUST_SL_TP it is the new "
                "take profit, and null keeps the current one unchanged."
            ),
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
    "LEGACY_POSITION_KEY",
    "MAX_POSITION_PERCENT",
    "MAX_CONFIDENCE_PERCENT",
    "legacy_position_to_percent",
    "build_response_format",
    "estimate_tokens",
    "strip_reasoning",
    "extract_json_object",
]
