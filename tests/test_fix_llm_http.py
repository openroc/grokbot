"""Regression tests for the HTTP/LLM defect fixes (H5, H6, H10, M1, M2, M3, M10, M11).

No network access: every test uses fake sessions or fake transports.
"""
from __future__ import annotations

import json
import logging

import pytest

from grokbot.alerts import TelegramChannel
from grokbot.config import GrokConfig
from grokbot.errors import CircuitOpenError, TransportError
from grokbot.http import ResilientSession, redact_url
from grokbot.llm.grok import DecisionRequest, GrokClient
from grokbot.llm.prompts import build_messages, build_system_prompt
from grokbot.llm.tools import READ_ONLY_TOOLS, ensure_read_only, is_write_tool

TELEGRAM_TOKEN = "123456:SECRET-TOKEN"
TELEGRAM_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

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


class FakeResponse:
    """Minimal ``requests`` response double."""

    def __init__(self, status_code: int = 200, text: str = "{}"):
        self.status_code = status_code
        self.text = text
        self.headers: dict[str, str] = {}


class FakeSession:
    """Session double recording the calls and the effective timeout."""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.calls: list[dict] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        item = self.script.pop(0) if self.script else FakeResponse()
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        return None


def make_session(script=None, **kwargs):
    kwargs.setdefault("max_retries", 0)
    kwargs.setdefault("backoff_base_s", 0.0)
    kwargs.setdefault("rate_limit_per_s", 1000.0)
    return ResilientSession(session=FakeSession(script), sleep=lambda _s: None, **kwargs)


class LogCapture(logging.Handler):
    """Collect log records emitted by a logger."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        return "\n".join(record.getMessage() for record in self.records)


@pytest.fixture()
def capture_logs():
    """Attach a capture handler to the ``grokbot`` logger tree."""
    logger = logging.getLogger("grokbot")
    handler = LogCapture()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


@pytest.fixture()
def api_key_env(monkeypatch):
    """Provide a dummy API key in the environment."""
    monkeypatch.setenv("TEST_XAI_KEY", "test-key")
    return "TEST_XAI_KEY"


# -- H6: secrets must never reach the logs ----------------------------------
def test_redact_url_masks_telegram_token():
    redacted = redact_url(TELEGRAM_URL)

    assert TELEGRAM_TOKEN not in redacted
    assert "SECRET-TOKEN" not in redacted
    assert redacted.startswith("https://api.telegram.org/")
    assert "***" in redacted


def test_redact_url_masks_webhook_secret():
    webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/aaaaaaaa-bbbb-cccc-dddd"
    redacted = redact_url(webhook)

    assert "aaaaaaaa-bbbb-cccc-dddd" not in redacted
    assert redacted.startswith("https://open.feishu.cn/")


def test_redact_url_drops_query_and_fragment():
    redacted = redact_url("https://api.x.ai/v1/chat?token=abcdef123456#frag")

    assert "abcdef123456" not in redacted
    assert "?" in redacted
    assert "frag" not in redacted


def test_redact_url_keeps_safe_urls_readable():
    assert redact_url("https://api.binance.com/api/v3/klines") == "https://api.binance.com/api/v3/klines"


def test_telegram_dry_run_log_does_not_leak_the_token(capture_logs):
    channel = TelegramChannel(TELEGRAM_TOKEN, "42", dry_run=True)

    assert channel.send(_alert()) is True
    logged = capture_logs.text

    assert TELEGRAM_TOKEN not in logged
    assert "SECRET-TOKEN" not in logged
    assert "api.telegram.org" in logged


def test_telegram_error_message_does_not_leak_the_token(capture_logs):
    class ExplodingSession:
        def post(self, url, json=None, **kwargs):
            raise TransportError(f"post to {url} failed")

    channel = TelegramChannel(TELEGRAM_TOKEN, "42", dry_run=False, session=ExplodingSession())

    assert channel.send(_alert()) is False
    logged = capture_logs.text

    assert TELEGRAM_TOKEN not in logged
    assert "SECRET-TOKEN" not in logged


def _alert():
    from grokbot.alerts import AlertMessage

    return AlertMessage(title="t", body="b")


# -- M1: one circuit breaker per host ---------------------------------------
def test_circuit_breaker_is_isolated_per_host():
    session = make_session(
        [FakeResponse(500, "boom"), FakeResponse(200, "{}")],
        circuit_failure_threshold=1,
    )

    with pytest.raises(TransportError):
        session.get("https://a.example.test/x")
    # The breaker for a.example.test is now open.
    with pytest.raises(CircuitOpenError):
        session.get("https://a.example.test/x")
    # A different host must not be blocked by the first host's failures.
    response = session.get("https://b.example.test/y")
    assert response.status_code == 200


def test_circuit_breakers_are_tracked_per_host():
    session = make_session([FakeResponse(500, "boom")], circuit_failure_threshold=1)

    with pytest.raises(TransportError):
        session.get("https://a.example.test/x")

    breakers = session.breakers
    assert "a.example.test" in breakers
    assert breakers["a.example.test"].state == "open"
    assert "b.example.test" not in breakers


# -- M2: the shared session timeout is never rewritten ----------------------
def test_per_request_timeout_does_not_mutate_the_session_timeout():
    session = make_session([FakeResponse(200, "{}")], timeout_s=10.0)

    session.get("https://example.test/x", timeout=1.5)

    assert session.timeout_s == 10.0
    assert session.session.calls[0]["timeout"] == 1.5


def test_default_timeout_is_used_when_none_is_given():
    session = make_session([FakeResponse(200, "{}")], timeout_s=10.0)

    session.get("https://example.test/x")

    assert session.session.calls[0]["timeout"] == 10.0


def test_grok_transport_does_not_rewrite_the_shared_timeout(api_key_env):
    session = make_session(
        [FakeResponse(200, json.dumps({"choices": [{"message": {"content": "{}"}}]}))],
        timeout_s=30.0,
    )
    config = GrokConfig(api_key_env="TEST_XAI_KEY", timeout_s=7.5)
    client = GrokClient(config, session=session)

    client._default_transport("POST", "https://api.x.ai/v1/chat/completions", {}, 7.5)

    assert session.timeout_s == 30.0
    assert session.session.calls[0]["timeout"] == 7.5


# -- H10: a tool-call turn must still produce a decision ---------------------
def _tool_call_payload() -> dict:
    return {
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


def _decision_payload() -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": json.dumps(DECISION)}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 7},
    }


def test_tool_call_turn_produces_a_decision(api_key_env):
    payloads = [_tool_call_payload(), _decision_payload()]
    calls: list[dict] = []

    def transport(method, url, payload):
        calls.append({"method": method, "url": url, "payload": payload})
        return payloads.pop(0)

    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)
    result = client.decide(
        DecisionRequest(
            symbol="BTCUSDT",
            context={"price": 62000.0},
            tools=[{"type": "function", "function": {"name": "get_price"}}],
            handlers={"get_price": lambda args: {"price": 62000.0}},
        )
    )

    assert result.degraded is False
    assert result.error == ""
    assert result.decision is not None
    assert result.decision.action.value == "BUY"
    assert len(calls) == 2


def test_tool_loop_is_not_repeated_when_initial_is_given(api_key_env):
    payloads = [_tool_call_payload(), _decision_payload()]
    calls: list[dict] = []

    def transport(method, url, payload):
        calls.append(payload)
        return payloads.pop(0)

    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)
    first = client.chat([{"role": "user", "content": "go"}])
    client.run_tool_loop(
        [{"role": "user", "content": "go"}],
        [],
        {},
        initial=first,
    )

    # One chat before the loop plus one follow-up chat inside the loop:
    # the initial chat was not repeated (that would make three calls).
    assert len(calls) == 2
    assert any(m.get("role") == "tool" for m in calls[1]["messages"])


def test_unfinished_tool_calls_report_a_clear_error(api_key_env):
    def transport(method, url, payload):
        return _tool_call_payload()

    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)
    result = client.decide(
        DecisionRequest(
            symbol="BTCUSDT",
            context={},
            tools=[{"type": "function", "function": {"name": "get_price"}}],
            handlers={"get_price": lambda args: {"price": 1.0}},
        )
    )

    assert result.degraded is True
    assert result.decision is None
    assert "tool calls not completed" in result.error
    assert "invalid decision json" not in result.error
    assert client.stats["errors"] == 1


def test_empty_content_without_tool_calls_keeps_the_json_error(api_key_env):
    def transport(method, url, payload):
        return {
            "choices": [{"message": {"role": "assistant", "content": ""}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)
    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={}))

    assert result.degraded is True
    assert result.error.startswith("invalid decision json")


# -- H5: budget exhaustion is visible ---------------------------------------
def test_budget_exhaustion_increments_errors_and_logs(api_key_env, capture_logs):
    config = GrokConfig(api_key_env="TEST_XAI_KEY", daily_token_budget=1)
    client = GrokClient(config, transport=lambda m, u, p: {"choices": []})

    result = client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 1.0}))

    assert result.degraded is True
    assert result.error == "token budget exhausted"
    assert client.stats["errors"] == 1
    assert client.stats["budget_exhausted"] == 1
    assert "budget" in capture_logs.text.lower()


def test_reset_daily_budget_clears_the_budget_counter(api_key_env):
    config = GrokConfig(api_key_env="TEST_XAI_KEY", daily_token_budget=1)
    client = GrokClient(config, transport=lambda m, u, p: {"choices": []})

    client.decide(DecisionRequest(symbol="BTCUSDT", context={"price": 1.0}))
    assert client.stats["budget_exhausted"] == 1

    client.reset_daily_budget()
    assert client.stats["budget_exhausted"] == 0
    assert client.stats["total_tokens"] == 0


# -- M3: the prompt must not repeat the same news item ----------------------
def test_news_items_are_deduplicated():
    items = [
        {"id": "n1", "title": "one", "source": "feed"},
        {"id": "n2", "title": "two", "source": "feed"},
        {"id": "n3", "title": "three", "source": "feed"},
    ]
    messages = build_messages("BTCUSDT", {"news": items}, items)

    rendered = messages[1]["content"]
    assert rendered.count("n1") == 1
    assert rendered.count("n2") == 1
    assert rendered.count("n3") == 1


def test_news_dedup_also_matches_on_url_and_source_title():
    context_news = [{"url": "https://x/a", "source": "feed", "title": "a"}]
    extra_news = [
        {"url": "https://x/a", "source": "other", "title": "b"},
        {"source": "feed", "title": "a"},
    ]
    messages = build_messages("BTCUSDT", {"news": context_news}, extra_news)

    rendered = messages[1]["content"]
    assert rendered.count("https://x/a") == 1
    assert rendered.count('"feed"') == 1


def test_news_without_identity_fields_deduplicate_by_content():
    item = {"summary": "same text"}
    messages = build_messages("BTCUSDT", {"news": [item]}, [item])

    rendered = messages[1]["content"]
    assert rendered.count("same text") == 1


def test_news_dedup_keeps_the_order_and_the_limit():
    items = [{"id": f"n{i}", "title": f"t{i}"} for i in range(1, 16)]
    messages = build_messages("BTCUSDT", {"news": items}, items)

    rendered = messages[1]["content"]
    # The first five items are dropped by the MAX_NEWS truncation.
    assert '"n1"' not in rendered
    assert '"n6"' in rendered
    assert '"n15"' in rendered


# -- M10: the write-tool blacklist ------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "update_order",
        "submit_order",
        "close_position",
        "set_stop_loss",
        "buy_btc",
        "sell_eth",
        "market_order",
    ],
)
def test_ensure_read_only_rejects_write_tools(name):
    tools = [{"type": "function", "function": {"name": name}}]

    assert is_write_tool(name) is True
    with pytest.raises(ValueError):
        ensure_read_only(tools)


def test_ensure_read_only_accepts_the_read_only_catalogue():
    ensure_read_only(list(READ_ONLY_TOOLS))


def test_ensure_read_only_validates_the_list_that_is_passed():
    """A write tool hidden next to read-only tools is still rejected."""
    tools = list(READ_ONLY_TOOLS) + [
        {"type": "function", "function": {"name": "close_position"}}
    ]

    with pytest.raises(ValueError):
        ensure_read_only(tools)


def test_read_only_catalogue_stays_read_only():
    for tool in READ_ONLY_TOOLS:
        name = tool["function"]["name"]
        assert is_write_tool(name) is False


# -- M11: the stop-loss band reaches the prompt ------------------------------
def test_system_prompt_mentions_the_price_band():
    prompt = build_system_prompt("BASE PROMPT", 0.02)

    assert prompt.startswith("BASE PROMPT")
    assert "2%" in prompt
    assert "stop-loss" in prompt


def test_decision_prompt_carries_the_configured_price_band(api_key_env):
    calls: list[dict] = []

    def transport(method, url, payload):
        calls.append(payload)
        return {
            "choices": [{"message": {"role": "assistant", "content": json.dumps(DECISION)}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    config = GrokConfig(api_key_env="TEST_XAI_KEY", price_band_pct=0.03)
    client = GrokClient(config, transport=transport)
    client.decide(DecisionRequest(symbol="BTCUSDT", context={}))

    system_prompt = calls[0]["messages"][0]["content"]
    assert "3%" in system_prompt


def test_sentiment_summary_returns_a_plain_dict(api_key_env):
    def transport(method, url, payload):
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {"label": "bullish", "score": 0.4, "summary": "good news"}
                        ),
                    }
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)
    summary = client.sentiment_summary([{"id": "n1", "title": "btc up"}], "BTCUSDT")

    assert summary is not None
    assert summary["label"] == "bullish"
    assert summary["score"] == 0.4
    assert summary["summary"] == "good news"
    assert json.dumps(summary)


def test_sentiment_summary_returns_none_on_failure(api_key_env):
    def transport(method, url, payload):
        raise RuntimeError("boom")

    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=transport)

    assert client.sentiment_summary([{"id": "n1"}], "BTCUSDT") is None


def test_sentiment_summary_returns_none_without_news(api_key_env):
    client = GrokClient(GrokConfig(api_key_env="TEST_XAI_KEY"), transport=lambda m, u, p: {})

    assert client.sentiment_summary([], "BTCUSDT") is None
