"""The news fetch round: longer timeout, one retry, four sources in parallel.

A paper run on 2026-12-13 showed the real cost of the old arrangement: four
RSS sources were fetched one after the other with a 10 s read timeout and no
retry, so a round where the exit link stalled cost ``4 x 10 s`` of wall clock
inside the trading loop.

These tests pin the three changes:

* ``intel.request_timeout_s`` gives a feed more room before it is given up on,
* ``intel.max_retries`` allows one retry after a timeout or a network error
  (HTTP 429 stays *unretried*, that is handled by the per-host cool-down),
* ``intel.fetch_workers`` fetches the sources concurrently, so a stalling round
  costs one timeout instead of one timeout per source.
"""
from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit

import pytest
import requests

from grokbot.app import build_news_aggregator, build_news_session
from grokbot.config import ConfigError, IntelConfig, Settings
from grokbot.errors import RateLimitError, TransportError
from grokbot.http import ResilientSession
from grokbot.intel.news import NewsAggregator, NewsItem

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def test_the_defaults_are_the_improved_values():
    config = IntelConfig()
    assert config.request_timeout_s == 15.0
    # No retry by default: the fetch runs inside the trading loop, so a retry
    # would double the time the loop is blocked (15 s -> about 31 s).
    assert config.max_retries == 0
    assert config.fetch_workers == 4


def test_a_negative_number_of_retries_is_rejected():
    with pytest.raises(ConfigError):
        IntelConfig(max_retries=-1).validate()


def test_less_than_one_worker_is_rejected():
    with pytest.raises(ConfigError):
        IntelConfig(fetch_workers=0).validate()


def test_the_shipped_configuration_uses_the_improved_values():
    from pathlib import Path

    import yaml

    config_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw["intel"]["request_timeout_s"] == 15.0
    assert raw["intel"]["max_retries"] == 0
    assert raw["intel"]["fetch_workers"] == 4


def test_the_news_session_uses_the_configured_timeout_and_retries():
    settings = Settings()
    settings.intel.request_timeout_s = 21.5
    settings.intel.max_retries = 2

    session = build_news_session(settings)

    assert session.timeout_s == 21.5
    assert session.max_retries == 2


def test_the_aggregator_is_built_with_the_configured_worker_count():
    settings = Settings()
    settings.intel.feeds = [
        "https://a.test/rss",
        "https://b.test/rss",
        "https://c.test/rss",
        "https://d.test/rss",
    ]
    settings.intel.fetch_workers = 3

    aggregator = build_news_aggregator(settings, session=object())

    assert aggregator.max_workers == 3
    assert len(aggregator.sources) == 4


# --------------------------------------------------------------------------
# concurrent fetching
# --------------------------------------------------------------------------


class SlowSource:
    """A source that stalls for ``delay`` seconds before answering."""

    def __init__(self, name: str, delay: float = 0.2, items: int = 1) -> None:
        self.name = name
        self.delay = delay
        self.items = items
        self.symbols = ("BTCUSDT",)

    def fetch(self, limit: int = 20) -> list[NewsItem]:
        time.sleep(self.delay)
        return [
            NewsItem(
                id=f"{self.name}-{index}",
                title=f"{self.name} headline {index}",
                url=f"https://{self.name}.test/{index}",
                source=self.name,
                published_at=1000.0 + index,
            )
            for index in range(self.items)
        ]


class BrokenSource:
    """A source that always fails."""

    name = "broken"
    symbols = ("BTCUSDT",)

    def fetch(self, limit: int = 20) -> list[NewsItem]:
        raise RuntimeError("feed is down")


def _aggregator(sources, workers: int) -> NewsAggregator:
    return NewsAggregator(
        sources,
        max_items=20,
        lookback_minutes=1440,
        min_relevance=0.0,
        now=lambda: 2000.0,
        max_workers=workers,
    )


def test_the_sources_are_fetched_in_parallel():
    """Four slow sources must not cost four timeouts."""
    sources = [SlowSource(f"s{index}", delay=0.4) for index in range(4)]

    started = time.monotonic()
    items = _aggregator(sources, workers=4).collect()
    elapsed = time.monotonic() - started

    assert len(items) == 4
    # A serial fetch would need ~1.6 s; in parallel it is one stall.  The
    # thresholds are deliberately wide apart so a loaded machine cannot make
    # this test flaky.
    assert elapsed < 1.0


def test_one_worker_keeps_the_serial_fetch():
    sources = [SlowSource(f"s{index}", delay=0.15) for index in range(4)]

    started = time.monotonic()
    items = _aggregator(sources, workers=1).collect()
    elapsed = time.monotonic() - started

    assert len(items) == 4
    assert elapsed >= 0.4


def test_the_parallel_fetch_returns_the_same_items_as_the_serial_one():
    def build():
        return [
            SlowSource("a", delay=0.0, items=2),
            SlowSource("b", delay=0.0, items=1),
            SlowSource("c", delay=0.0, items=3),
        ]

    serial = _aggregator(build(), workers=1).collect()
    parallel = _aggregator(build(), workers=4).collect()

    assert [item.id for item in serial] == [item.id for item in parallel]


def test_a_broken_feed_does_not_break_the_round():
    sources = [SlowSource("a"), BrokenSource(), SlowSource("b")]

    items = _aggregator(sources, workers=3).collect()

    assert {item.source for item in items} == {"a", "b"}


def test_a_broken_feed_does_not_break_the_serial_round():
    sources = [SlowSource("a"), BrokenSource()]

    items = _aggregator(sources, workers=1).collect()

    assert [item.source for item in items] == ["a"]


# --------------------------------------------------------------------------
# retries
# --------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int, text: str = "ok", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    def json(self):
        return {}


class FakeSession:
    """A requests-like session that replays a script of outcomes."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.headers = {}
        self.proxies = {}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        outcome = self.script.pop(0) if self.script else FakeResponse(200, "{}")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _session(script, **kwargs):
    kwargs.setdefault("backoff_base_s", 0.0)
    kwargs.setdefault("rate_limit_per_s", 1000.0)
    return ResilientSession(session=FakeSession(script), sleep=lambda _s: None, **kwargs)


def test_a_stalled_feed_costs_one_timeout_with_the_shipped_settings():
    """A stalled feed must cost exactly one timeout - the loop cannot wait longer."""
    settings = Settings()
    session = _session(
        [requests.exceptions.Timeout("read timed out") for _ in range(4)],
        max_retries=settings.intel.max_retries,
    )

    with pytest.raises(TransportError):
        session.get("https://example.test/rss")

    # One attempt only: no retry, so the trading loop waits for one timeout.
    assert len(session.session.calls) == 1


def test_a_timeout_is_retried_when_retries_are_enabled():
    session = _session(
        [requests.exceptions.Timeout("read timed out"), FakeResponse(200, "{}")],
        max_retries=1,
    )

    response = session.get("https://example.test/rss")

    assert response.status_code == 200
    assert len(session.session.calls) == 2
    assert session.stats["retries"] == 1


def test_a_timeout_is_given_up_on_after_the_configured_retries():
    session = _session(
        [requests.exceptions.Timeout("read timed out") for _ in range(4)],
        max_retries=1,
    )

    with pytest.raises(TransportError):
        session.get("https://example.test/rss")

    # One initial attempt plus one retry - and then the feed is left alone.
    assert len(session.session.calls) == 2


def test_a_rate_limited_feed_is_not_retried():
    session = _session([FakeResponse(429, "slow down") for _ in range(4)], max_retries=3)

    with pytest.raises(RateLimitError):
        session.get("https://example.test/rss")

    assert len(session.session.calls) == 1


def test_the_news_session_uses_the_configured_retry_budget():
    """The news session inherits the configured retry count."""
    settings = Settings()
    settings.intel.max_retries = 1

    session = build_news_session(settings)

    assert session.max_retries == 1


def test_the_news_session_does_not_retry_by_default():
    settings = Settings()

    session = build_news_session(settings)

    assert session.max_retries == 0


# --------------------------------------------------------------------------
# one session, many threads
# --------------------------------------------------------------------------


class ConcurrentFakeSession:
    """A fake session that answers per host and counts the calls safely."""

    def __init__(self) -> None:
        self.headers = {}
        self.proxies = {}
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def request(self, method, url, **kwargs):
        with self._lock:
            self.calls.append(url)
        host = urlsplit(url).netloc
        if "limited" in host:
            return FakeResponse(429, "slow down")
        if "stalled" in host:
            raise requests.exceptions.Timeout("read timed out")
        return FakeResponse(200, "{}")

    def calls_to(self, host: str) -> int:
        with self._lock:
            return sum(1 for url in self.calls if host in url)


def test_one_session_serves_several_threads_at_once():
    """The four news threads share one session; the counters must survive it."""
    fake = ConcurrentFakeSession()
    session = ResilientSession(
        session=fake,
        sleep=lambda _s: None,
        max_retries=1,
        backoff_base_s=0.0,
        rate_limit_per_s=1000.0,
    )

    errors: list[str] = []

    def hammer(host: str, count: int) -> None:
        for _ in range(count):
            try:
                session.get(f"https://{host}/rss")
            except (RateLimitError, TransportError):
                errors.append(host)

    threads = [
        threading.Thread(target=hammer, args=("ok.test", 25)),
        threading.Thread(target=hammer, args=("ok.test", 25)),
        threading.Thread(target=hammer, args=("ok.test", 25)),
        threading.Thread(target=hammer, args=("ok.test", 25)),
        threading.Thread(target=hammer, args=("limited.test", 3)),
        threading.Thread(target=hammer, args=("stalled.test", 1)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Every answer that came back is counted exactly once: 100 successful
    # answers plus the single HTTP 429.
    assert session.stats["requests"] == 101
    assert fake.calls_to("ok.test") == 100
    # The rate-limited host is cooled down after the first answer.
    assert fake.calls_to("limited.test") == 1
    # The stalled host is tried once and retried once.
    assert fake.calls_to("stalled.test") == 2
    # Only the expected errors happened.
    assert set(errors) <= {"limited.test", "stalled.test"}
