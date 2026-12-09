"""LLM layer: strict decision schema, xAI client, prompts and read-only tools.

The model only *proposes* trades; deterministic risk code validates and
executes them.  Everything in this package is therefore defensive: failures
degrade into a "no decision" result instead of raising into the trading loop.
"""
from __future__ import annotations

from .grok import (
    BudgetExceededError,
    ChatResult,
    DecisionRequest,
    DecisionResult,
    GrokClient,
    Transport,
)
from .prompts import DEFAULT_SYSTEM_PROMPT, build_messages, render_context
from .schema import (
    DECISION_JSON_SCHEMA,
    Action,
    DecisionError,
    TradingDecision,
    build_response_format,
)
from .tools import READ_ONLY_TOOLS, WRITE_TOOL_NAMES, ToolRegistry, ensure_read_only

__all__ = [
    "Action",
    "BudgetExceededError",
    "ChatResult",
    "DECISION_JSON_SCHEMA",
    "DEFAULT_SYSTEM_PROMPT",
    "DecisionError",
    "DecisionRequest",
    "DecisionResult",
    "GrokClient",
    "READ_ONLY_TOOLS",
    "ToolRegistry",
    "TradingDecision",
    "Transport",
    "WRITE_TOOL_NAMES",
    "build_messages",
    "build_response_format",
    "ensure_read_only",
    "render_context",
]
