"""Read-only tool catalogue exposed to the model.

The model may *look* at market state but must never place or change orders;
that is the job of deterministic execution code.  Every schema in this module
is read-only and :func:`ensure_read_only` guards against accidental leakage
of a write tool into a request.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping

#: Tool names that can place, change or move money.
WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "place_order",
        "create_order",
        "cancel_order",
        "update_order",
        "submit_order",
        "market_order",
        "limit_order",
        "set_leverage",
        "set_stop_loss",
        "set_take_profit",
        "close_position",
        "open_position",
        "buy_btc",
        "sell_eth",
        "transfer",
        "withdraw",
        "deposit",
    }
)

#: Prefixes that also indicate a mutating tool.
WRITE_TOOL_PREFIXES: tuple[str, ...] = (
    "place",
    "create",
    "cancel",
    "transfer",
    "withdraw",
    "set_leverage",
    "set_stop",
    "set_take",
    "update",
    "submit",
    "close",
    "buy",
    "sell",
)

#: The read-only catalogue offered to the model.
READ_ONLY_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_market_snapshot",
            "description": "Read the latest price, bid, ask and spread for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string", "description": "Market symbol."}},
                "required": ["symbol"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_book",
            "description": "Read the current order book levels for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Market symbol."},
                    "depth": {"type": "integer", "description": "Number of levels per side."},
                },
                "required": ["symbol"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_candles",
            "description": "Read recent OHLCV candles for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Market symbol."},
                    "interval": {"type": "string", "description": "Candle interval, e.g. 15m."},
                    "limit": {"type": "integer", "description": "Number of candles."},
                },
                "required": ["symbol"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_position",
            "description": "Read the current position for a symbol.",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string", "description": "Market symbol."}},
                "required": ["symbol"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_portfolio",
            "description": "Read account equity, cash and open exposure.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_decisions",
            "description": "Read the most recent trade proposals for this symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Market symbol."},
                    "limit": {"type": "integer", "description": "Number of decisions."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_news",
            "description": "Read recent news items relevant to a symbol.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "Market symbol."},
                    "limit": {"type": "integer", "description": "Number of items."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]


def _tool_name(tool: Any) -> str:
    """Extract the function name from an OpenAI-style tool definition."""
    if not isinstance(tool, Mapping):
        return ""
    function = tool.get("function")
    if isinstance(function, Mapping):
        name = function.get("name")
        return str(name) if name else ""
    name = tool.get("name")
    return str(name) if name else ""


def is_write_tool(name: str) -> bool:
    """Return ``True`` when ``name`` may place or change orders."""
    if not name:
        return False
    lowered = name.lower()
    if lowered in WRITE_TOOL_NAMES:
        return True
    return any(lowered.startswith(prefix) for prefix in WRITE_TOOL_PREFIXES)


def ensure_read_only(tools: list[dict[str, Any]]) -> None:
    """Raise ``ValueError`` when ``tools`` contains a tool that may mutate state.

    Every tool of the list that is actually sent to the model is validated
    against the blacklist (explicit names plus dangerous prefixes).

    Raises:
        ValueError: listing every offending tool name.
    """
    offending: list[str] = []
    for tool in tools or []:
        name = _tool_name(tool)
        if is_write_tool(name):
            offending.append(name)
    if offending:
        raise ValueError(f"write tools are not allowed for the model: {', '.join(sorted(offending))}")


class ToolRegistry:
    """Registry of read-only tools and their handlers."""

    def __init__(self, handlers: Mapping[str, Callable[[dict[str, Any]], Any]] | None = None) -> None:
        """Create a registry pre-populated with the read-only catalogue."""
        self._tools: dict[str, dict[str, Any]] = {
            tool["function"]["name"]: {
                "description": tool["function"]["description"],
                "parameters": tool["function"]["parameters"],
                "handler": None,
            }
            for tool in READ_ONLY_TOOLS
        }
        for name, handler in (handlers or {}).items():
            self.register(name, handler)

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI-style tool schemas of all registered tools."""
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": spec.get("description", ""),
                    "parameters": spec.get("parameters", {"type": "object", "properties": {}}),
                },
            }
            for name, spec in self._tools.items()
        ]

    def register(
        self,
        name: str,
        handler: Callable[[dict[str, Any]], Any],
        *,
        description: str = "",
        parameters: dict | None = None,
    ) -> None:
        """Register a read-only handler.

        Raises:
            ValueError: when ``name`` is a write tool.
        """
        if is_write_tool(name):
            raise ValueError(f"refusing to register write tool '{name}'")
        existing = self._tools.get(name, {})
        self._tools[name] = {
            "description": description or existing.get("description", ""),
            "parameters": parameters or existing.get("parameters"),
            "handler": handler,
        }

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Invoke a handler and return its result as a JSON string.

        Never raises: unknown tools and failing handlers produce an error JSON.
        """
        spec = self._tools.get(name)
        handler = spec.get("handler") if spec else None
        if handler is None:
            return json.dumps({"error": f"unknown tool: {name}"})
        try:
            result = handler(arguments or {})
        except Exception as exc:  # noqa: BLE001 - tool errors must not escape
            return json.dumps({"error": str(exc)})
        try:
            return json.dumps(result, default=str)
        except (TypeError, ValueError):
            return json.dumps({"error": "tool result is not JSON serialisable"})

    @staticmethod
    def is_write_tool(name: str) -> bool:
        """Return ``True`` when ``name`` may place or change orders."""
        return is_write_tool(name)


__all__ = [
    "READ_ONLY_TOOLS",
    "WRITE_TOOL_NAMES",
    "WRITE_TOOL_PREFIXES",
    "ToolRegistry",
    "ensure_read_only",
    "is_write_tool",
]
