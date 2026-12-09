"""Outbound alerting: dry-run behaviour, payloads and failure handling."""
from __future__ import annotations

from typing import Any

import pytest

from grokbot.alerts import (
    SEVERITIES,
    AlertMessage,
    FeishuChannel,
    Notifier,
    SlackChannel,
    TelegramChannel,
)
from grokbot.config import AlertConfig


class FakeResponse:
    """Minimal stand-in for :class:`grokbot.http.Response`."""

    def __init__(self, status_code: int = 200, text: str = "ok") -> None:
        self.status_code = status_code
        self.text = text


class FakeSession:
    """Records POST calls; raises when it must not be used."""

    def __init__(self, *, explode: bool = False, status_code: int = 200) -> None:
        self.calls: list[dict[str, Any]] = []
        self.explode = explode
        self.status_code = status_code

    def post(self, url: str, json: Any = None, **kwargs: Any) -> FakeResponse:
        if self.explode:
            raise AssertionError("HTTP request performed while it should have been skipped")
        self.calls.append({"url": url, "json": json, "kwargs": kwargs})
        return FakeResponse(self.status_code)


class BoomChannel:
    """Channel whose send() always raises."""

    name = "boom"

    def send(self, message: AlertMessage) -> bool:
        raise RuntimeError("channel exploded")


def test_severities_are_the_documented_set():
    assert SEVERITIES == ("info", "warning", "critical")


def test_dry_run_does_not_perform_a_request():
    session = FakeSession(explode=True)
    channel = FeishuChannel("https://example.invalid/hook", dry_run=True, session=session)
    assert channel.send(AlertMessage(title="t", body="b")) is True
    assert session.calls == []


def test_feishu_payload():
    session = FakeSession()
    channel = FeishuChannel("https://example.invalid/hook", dry_run=False, session=session)
    ok = channel.send(AlertMessage(title="Order filled", body="BTC filled", severity="warning",
                                   fields={"symbol": "BTCUSDT", "qty": 1.5}))
    assert ok is True
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"] == "https://example.invalid/hook"
    payload = call["json"]
    assert payload["msg_type"] == "text"
    text = payload["content"]["text"]
    assert "Order filled" in text
    assert "BTC filled" in text
    assert "symbol: BTCUSDT" in text
    assert "WARNING" in text


def test_telegram_payload():
    session = FakeSession()
    channel = TelegramChannel("TOKEN", "chat-42", dry_run=False, session=session)
    ok = channel.send(AlertMessage(title="Hi", body="There"))
    assert ok is True
    call = session.calls[0]
    assert call["url"] == "https://api.telegram.org/botTOKEN/sendMessage"
    assert call["json"]["chat_id"] == "chat-42"
    assert "There" in call["json"]["text"]


def test_slack_payload():
    session = FakeSession()
    channel = SlackChannel("https://example.invalid/slack", dry_run=False, session=session)
    ok = channel.send(AlertMessage(title="Hi", body="There"))
    assert ok is True
    call = session.calls[0]
    assert call["url"] == "https://example.invalid/slack"
    assert "There" in call["json"]["text"]
    assert set(call["json"]) == {"text"}


def test_notify_skips_kind_not_in_notify_on():
    session = FakeSession(explode=True)
    channel = FeishuChannel("https://example.invalid/hook", dry_run=False, session=session)
    notifier = Notifier([channel], notify_on=["fill"])
    assert notifier.notify("decision", "should be skipped") is False
    assert session.calls == []
    assert notifier.sent == 0
    assert notifier.failed == 0


def test_notify_sends_kind_in_notify_on():
    session = FakeSession()
    channel = FeishuChannel("https://example.invalid/hook", dry_run=False, session=session)
    notifier = Notifier([channel], notify_on=["fill"])
    assert notifier.notify("fill", "filled") is True
    assert notifier.sent == 1
    assert notifier.failed == 0


def test_channel_exception_is_swallowed():
    notifier = Notifier([BoomChannel()])
    assert notifier.notify("decision", "boom") is False
    assert notifier.failed == 1


def test_network_error_is_swallowed():
    class ExplodingSession:
        def post(self, url: str, json: Any = None, **kwargs: Any) -> FakeResponse:
            raise OSError("network down")

    channel = FeishuChannel("https://example.invalid/hook", dry_run=False, session=ExplodingSession())
    assert channel.send(AlertMessage(title="t", body="b")) is False


def test_http_error_status_is_a_failure():
    session = FakeSession(status_code=500)
    channel = SlackChannel("https://example.invalid/slack", dry_run=False, session=session)
    assert channel.send(AlertMessage(title="t", body="b")) is False


def test_unknown_severity_falls_back_to_info():
    session = FakeSession()
    channel = SlackChannel("https://example.invalid/slack", dry_run=False, session=session)
    channel.send(AlertMessage(title="t", body="b", severity="nonsense"))
    assert "INFO" in session.calls[0]["json"]["text"]


def test_from_config_creates_the_implied_channels():
    config = AlertConfig(
        feishu_webhook="https://example.invalid/feishu",
        telegram_bot_token="TOKEN",
        telegram_chat_id="chat-1",
        slack_webhook="https://example.invalid/slack",
        dry_run=False,
        notify_on=["decision"],
        timeout_s=7.5,
    )
    notifier = Notifier.from_config(config)
    names = [channel.name for channel in notifier.channels]
    assert names == ["feishu", "telegram", "slack"]
    for channel in notifier.channels:
        assert channel.dry_run is False
        assert channel.timeout_s == 7.5
    assert notifier.notify_on == {"decision"}


def test_from_config_without_webhooks_has_no_channels():
    notifier = Notifier.from_config(AlertConfig())
    assert notifier.channels == []


def test_notify_returns_true_when_at_least_one_channel_accepts():
    class OkChannel:
        name = "ok"

        def send(self, message: AlertMessage) -> bool:
            return True

    notifier = Notifier([BoomChannel(), OkChannel()])
    assert notifier.notify("decision", "half way") is True
    assert notifier.sent == 1
    assert notifier.failed == 1


@pytest.mark.parametrize("channel_cls", [FeishuChannel, SlackChannel])
def test_dry_run_returns_true_for_all_channels(channel_cls):
    session = FakeSession(explode=True)
    channel = channel_cls("https://example.invalid/hook", dry_run=True, session=session)
    assert channel.send(AlertMessage(title="t", body="b")) is True
