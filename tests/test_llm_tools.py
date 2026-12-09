"""Tests for the read-only tool catalogue and registry."""
from __future__ import annotations

import json

import pytest

from grokbot.llm.tools import (
    READ_ONLY_TOOLS,
    WRITE_TOOL_NAMES,
    ToolRegistry,
    ensure_read_only,
)


def test_read_only_tools_are_function_schemas():
    assert READ_ONLY_TOOLS
    for tool in READ_ONLY_TOOLS:
        assert tool["type"] == "function"
        assert tool["function"]["name"]
        assert tool["function"]["description"]


def test_write_tool_names_contain_expected_entries():
    for name in ("place_order", "create_order", "cancel_order", "set_leverage"):
        assert name in WRITE_TOOL_NAMES


def test_registry_schemas_include_registered_tools():
    registry = ToolRegistry()
    schemas = registry.schemas()
    assert schemas
    names = {schema["function"]["name"] for schema in schemas}
    assert "get_market_snapshot" in names

    registry.register("custom_reader", lambda args: {"ok": True}, description="custom")
    names = {schema["function"]["name"] for schema in registry.schemas()}
    assert "custom_reader" in names


def test_call_with_known_handler_returns_json():
    registry = ToolRegistry({"get_price": lambda args: {"price": args.get("symbol")}})
    out = registry.call("get_price", {"symbol": "BTCUSDT"})
    assert json.loads(out) == {"price": "BTCUSDT"}


def test_call_unknown_tool_returns_error_json():
    registry = ToolRegistry()
    out = json.loads(registry.call("nope", {}))
    assert out["error"].startswith("unknown tool")


def test_call_with_raising_handler_returns_error_json():
    def boom(args):
        raise RuntimeError("kaboom")

    registry = ToolRegistry({"boom": boom})
    out = json.loads(registry.call("boom", {}))
    assert out["error"] == "kaboom"


def test_register_write_tool_raises():
    registry = ToolRegistry()
    with pytest.raises(ValueError):
        registry.register("place_order", lambda args: {})


def test_is_write_tool():
    assert ToolRegistry.is_write_tool("place_order") is True
    assert ToolRegistry.is_write_tool("place_trade") is True
    assert ToolRegistry.is_write_tool("get_market_snapshot") is False


def test_ensure_read_only_rejects_write_tool():
    tools = [
        {"type": "function", "function": {"name": "get_price"}},
        {"type": "function", "function": {"name": "place_order"}},
    ]
    with pytest.raises(ValueError) as excinfo:
        ensure_read_only(tools)
    assert "place_order" in str(excinfo.value)


def test_ensure_read_only_accepts_read_only_set():
    ensure_read_only(list(READ_ONLY_TOOLS))
