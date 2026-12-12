"""Regressions of the two live-run defects (news storm and 429 amplification).

Both defects were found in a two-hour paper run:

* the news trigger fired every ~60 s instead of respecting
  ``triggers.interval_s``, because the gate only asked "is there a relevant
  item inside the lookback window?" instead of "did a *new* item arrive?";
* an HTTP 429 from the model gateway was retried three times within two
  seconds, which puts more pressure on an endpoint that just asked to slow
  down.
"""
from __future__ import annotations

import time

import pytest

from grokbot.config import NetworkConfig, Settings, TriggerConfig
from grokbot.errors import RateLimitError
from grokbot.http import RATE_LIMIT_STATUS, RETRYABLE_STATUS, ResilientSession
from grokbot.models import MarketSnapshot
from grokbot.triggers import TriggerGate


# --------------------------------------------------------------------------
# news trigger: only a new item wakes the model up
# --------------------------------------------------------------------------
def make_gate(**overrides) -> TriggerGate:
    config = TriggerConfig(
        interval_s=900.0,
        event_news=True,
        min_eval_interval_s=60.0,
        max_evaluations_per_hour=20,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    clock = {"t": 1000.0}
    gate = TriggerGate(config, clock=lambda: clock["t"])
    gate.clock_state = clock  # type: ignore[attr-defined]
    return gate


def test_429_is_not_part_of_the_generic_retry_policy():
    """A 429 must not be retried like a 5xx."""
    assert RATE_LIMIT_STATUS not in RETRYABLE_STATUS


def test_the_same_news_item_does_not_trigger_twice():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT", news_keys=["https://news.test/a"])
    gate.clock_state["t"] += 61  # type: ignore[attr-defined]

    # The article is still inside the lookback window -> no new evaluation.
    verdict = gate.should_evaluate("BTCUSDT", price=100.0, news_keys=["https://news.test/a"])
    assert not verdict.triggered
    assert verdict.family == ""


def test_a_new_news_item_triggers_an_evaluation():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT", news_keys=["https://news.test/a"])
    gate.clock_state["t"] += 61  # type: ignore[attr-defined]

    verdict = gate.should_evaluate(
        "BTCUSDT", price=100.0, news_keys=["https://news.test/a", "https://news.test/b"]
    )
    assert verdict.triggered
    assert verdict.family == "news"
    assert "new" in verdict.reason


def test_news_keys_are_remembered_per_symbol():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT", news_keys=["https://news.test/a"])
    gate.mark_evaluated("ETHUSDT", news_keys=["https://news.test/a"])
    assert gate.state("BTCUSDT").seen_news.keys() == {"https://news.test/a"}
    assert gate.state("ETHUSDT").seen_news.keys() == {"https://news.test/a"}
    # Both symbols have seen the article, so neither is woken up by it again.
    gate.clock_state["t"] += 61  # type: ignore[attr-defined]
    assert not gate.should_evaluate("ETHUSDT", price=100.0, news_keys=["https://news.test/a"]).triggered


def test_stale_news_no_longer_starves_the_timer():
    """With a constant (stale) digest the cadence must be the timer again.

    Before the fix the news family fired on every poll, so the evaluations
    happened every 60 s and the 900 s timer never came up.
    """
    gate = make_gate()
    clock = gate.clock_state  # type: ignore[attr-defined]
    digest = ["https://news.test/a", "https://news.test/b"]

    fired: list[tuple[float, str]] = []
    for index in range(1800):  # 30 minutes at a 2 s poll interval
        now = 1000.0 + index * 2.0
        clock["t"] = now
        verdict = gate.should_evaluate("BTCUSDT", price=100.0, news_keys=digest)
        if verdict.triggered:
            gate.mark_evaluated("BTCUSDT", news_keys=digest)
            fired.append((now, verdict.family))

    assert [family for _, family in fired] == ["timer"] * len(fired)
    assert len(fired) == 4
    gaps = [b[0] - a[0] for a, b in zip(fired, fired[1:])]
    assert all(gap >= 900.0 for gap in gaps)


def test_the_seen_news_state_stays_bounded():
    gate = make_gate()
    for index in range(1200):
        gate.mark_evaluated("BTCUSDT", news_keys=[f"https://news.test/{index}"])
    assert len(gate.state("BTCUSDT").seen_news) <= 500


# --------------------------------------------------------------------------
# the application hands the news keys of the snapshot to the gate
# --------------------------------------------------------------------------
def test_app_builds_news_keys_from_the_snapshot():
    from grokbot.app import TradingApp

    snapshot = MarketSnapshot(symbol="BTCUSDT")
    snapshot.news = [
        {"title": "a", "source": "s", "url": "https://news.test/a"},
        {"title": "b", "source": "s"},
    ]
    assert TradingApp._news_keys(snapshot) == ["https://news.test/a", "s|b"]


# --------------------------------------------------------------------------
# HTTP 429: fail fast, then cool the host down
# --------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code: int, text: str = "ok", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


class FakeSession:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple[str, str]] = []
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        item = self.script.pop(0) if self.script else FakeResponse(200, "{}")
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        return None


def make_session(script, **kwargs):
    kwargs.setdefault("max_retries", 3)
    kwargs.setdefault("backoff_base_s", 0.0)
    kwargs.setdefault("rate_limit_per_s", 1000.0)
    return ResilientSession(session=FakeSession(script), sleep=lambda _s: None, **kwargs)


def test_a_429_is_not_retried():
    session = make_session([FakeResponse(429, "slow down") for _ in range(6)])
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    # One request, not four: the gateway that just refused must not be hammered.
    assert len(session.session.calls) == 1


def test_a_cooled_down_host_is_not_contacted_again():
    session = make_session([FakeResponse(429, "slow down") for _ in range(6)])
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    with pytest.raises(RateLimitError) as excinfo:
        session.get("https://example.test/x")
    assert "cooling down" in str(excinfo.value)
    # The second call never reached the network.
    assert len(session.session.calls) == 1


def test_the_cool_down_only_affects_the_cooling_host():
    session = make_session([FakeResponse(429, "slow down")])
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    response = session.get("https://other.test/x")
    assert response.status_code == 200
    assert len(session.session.calls) == 2


def test_a_success_clears_the_cool_down():
    session = make_session([FakeResponse(429, "slow down"), FakeResponse(200, "{}")])
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    session._clear_rate_limit("example.test")
    assert session._cooldown_remaining("example.test") == 0.0
    assert session.get("https://example.test/x").status_code == 200


def test_consecutive_429s_double_the_cool_down():
    session = make_session([FakeResponse(429) for _ in range(4)])
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    first = session._rate_limit_until["example.test"]
    # Let the cool-down expire, then let the host refuse again.
    session._rate_limit_until["example.test"] = 0.0
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    second = session._rate_limit_until["example.test"]
    assert second > first
    assert session._rate_limit_streak["example.test"] == 2
    # 60 s -> 120 s
    assert session._cooldown_remaining("example.test") > 100.0


def test_the_cool_down_expires():
    session = make_session(
        [FakeResponse(429), FakeResponse(200, "{}")], rate_limit_cooldown_s=0.05
    )
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    time.sleep(0.06)
    assert session.get("https://example.test/x").status_code == 200


def test_retry_after_is_respected():
    session = make_session(
        [FakeResponse(429, "slow down", {"Retry-After": "42"})],
        rate_limit_cooldown_s=10.0,
        rate_limit_cooldown_max_s=300.0,
    )
    with pytest.raises(RateLimitError):
        session.get("https://example.test/x")
    remaining = session._cooldown_remaining("example.test")
    assert 40.0 <= remaining <= 42.0


def test_the_cool_down_comes_from_the_configuration():
    settings = Settings()
    settings.network.rate_limit_cooldown_s = 90.0
    settings.network.rate_limit_cooldown_max_s = 600.0
    settings.validate()
    assert settings.network.rate_limit_cooldown_s == 90.0
    assert isinstance(settings.network, NetworkConfig)
