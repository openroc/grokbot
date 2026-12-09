"""Tests for the Grok API client (no network, fake transport only)."""
from __future__ import annotations

import json

import pytest

from grokbot.config import GrokConfig
from grokbot.errors import AuthError
from grokbot.llm.grok import DecisionRequest, GrokClient

DECISION = {
    "action": "BUY",
    "symbol": "BTCUSDT",
    "confidence": 0.75,
    "suggested_position_pct": 0.05,
    "stop_loss": 59000.0,
    "take_profit": 65000.0,
    "rationale": "momentum",
    "time_horizon": "1d",
}


@pytest.fixture()
def api_key_env(monkeypatch):
    """Provide a dummy API key in the environment."""
    monkeypatch.setenv("TEST_XAI_KEY", "test-key")
    return "TEST_XAI_KEY"


def _payload(content: str, prompt_tokens: int = 100, completion_tokens: int = 20) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def _client(payloads, config: GrokConfig | None = None) -> GrokClient:
    """Build a client whose transport returns the given payloads in order."""
    queue = list(payloads)
    calls: list[dict] = []

    def transport(method, url, payload):
        calls.append({"method": method, "url": url, "payload": payload})
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    client = GrokClient(config or GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)
    client.calls = calls  # type: ignore[attr-defined]
    return client


def test_decide_parses_valid_payload(api_key_env):
    client = _client([_payload(json.dumps(DECISION))])
    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 62000.0}))

    assert result.degraded is False
    assert result.error == ""
    assert result.decision is not None
    assert result.decision.action.value == "BUY"
    assert result.decision.symbol == "BTCUSDT"
    assert result.prompt_tokens == 100
    assert result.completion_tokens == 20


def test_decide_with_malformed_json_is_degraded(api_key_env):
    client = _client([_payload("{not json")])
    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={}))

    assert result.degraded is True
    assert result.decision is None
    assert result.error.startswith("invalid decision json")


def test_decide_with_invalid_fields_is_degraded(api_key_env):
    client = _client([_payload(json.dumps({**DECISION, "confidence": 3.0}))])
    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={}))

    assert result.degraded is True
    assert result.decision is None
    assert "invalid decision json" in result.error


def test_missing_api_key_raises_and_decide_degrades(monkeypatch):
    monkeypatch.delenv("TEST_XAI_KEY", raising=False)
    config = GrokConfig(api_key_env="TEST_XAI_KEY")
    client = _client([_payload(json.dumps(DECISION))], config)

    with pytest.raises(AuthError):
        client.api_key()

    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={}))
    assert result.degraded is True
    assert result.decision is None
    assert "API key" in result.error


def test_token_usage_is_accumulated(api_key_env):
    client = _client([_payload(json.dumps(DECISION))])
    client.decide(DecisionRequest(symbol="BTCUSDT", context={}))
    client.decide(DecisionRequest(symbol="ETHUSDT", context={}))

    stats = client.stats
    assert stats["requests"] == 2
    assert stats["prompt_tokens"] == 200
    assert stats["completion_tokens"] == 40
    assert stats["total_tokens"] == 240


def test_budget_cap_blocks_the_call(api_key_env):
    config = GrokConfig(api_key_env="TEST_XAI_KEY", daily_token_budget=1)
    client = _client([_payload(json.dumps(DECISION))], config)

    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 1.0}))

    assert result.degraded is True
    assert result.decision is None
    assert result.error == "token budget exhausted"
    assert client.stats["budget_exhausted"] == 1
    assert client.stats["requests"] == 0
    assert not getattr(client, "calls")  # the API was never called


def test_budget_cap_disabled_when_non_positive(api_key_env):
    config = GrokConfig(api_key_env="TEST_XAI_KEY", daily_token_budget=0)
    client = _client([_payload(json.dumps(DECISION))], config)

    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={}))
    assert result.degraded is False
    assert result.decision is not None


def test_reset_daily_budget_clears_tokens(api_key_env):
    client = _client([_payload(json.dumps(DECISION))])
    client.decide(DecisionRequest(symbol="BTCUSDT", context={}))
    assert client.stats["total_tokens"] == 120
    client.reset_daily_budget()
    assert client.stats["total_tokens"] == 0


def test_request_payload_shape(api_key_env):
    client = _client([_payload(json.dumps(DECISION))])
    client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 62000.0}))

    call = client.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/chat/completions")
    payload = call["payload"]
    assert payload["model"] == "grok-4.7"
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["strict"] is True


def test_live_search_adds_web_search_tool(api_key_env):
    config = GrokConfig(api_key_env="TEST_XAI_KEY", enable_live_search=True)
    client = _client([_payload(json.dumps(DECISION))], config)
    client.decide(DecisionRequest(symbol="BTCUSDT", context={}))

    tools = client.calls[0]["payload"]["tools"]
    assert {"type": "web_search"} in tools


def test_run_tool_loop_round_trip(api_key_env):
    first = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "get_price", "arguments": '{"symbol": "BTCUSDT"}'},
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    second = _payload(json.dumps(DECISION), prompt_tokens=20, completion_tokens=7)
    client = _client([first, second])

    seen: list[dict] = []

    def handler(args):
        seen.append(args)
        return {"price": 62000.0}

    result = client.run_tool_loop(
        [{"role": "user", "content": "go"}],
        [{"type": "function", "function": {"name": "get_price"}}],
        {"get_price": handler},
        max_rounds=3,
    )

    assert seen == [{"symbol": "BTCUSDT"}]
    assert client.stats["requests"] == 2
    assert json.loads(result.content)["action"] == "BUY"
    second_payload = client.calls[1]["payload"]
    tool_messages = [m for m in second_payload["messages"] if m["role"] == "tool"]
    assert tool_messages
    assert json.loads(tool_messages[0]["content"]) == {"price": 62000.0}
    assert tool_messages[0]["tool_call_id"] == "call_1"


def test_run_tool_loop_unknown_tool(api_key_env):
    first = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "place_order", "arguments": "{}"}}
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
    second = _payload(json.dumps(DECISION))
    client = _client([first, second])

    client.run_tool_loop(
        [{"role": "user", "content": "go"}],
        [{"type": "function", "function": {"name": "place_order"}}],
        {},
        max_rounds=1,
    )

    tool_messages = [m for m in client.calls[1]["payload"]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_messages[0]["content"]) == {"error": "unknown tool"}
