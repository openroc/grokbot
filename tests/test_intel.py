"""Tests for the intel layer: RSS parsing, aggregation, relevance and sentiment."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from grokbot.intel.news import (
    NewsAggregator,
    NewsItem,
    RssNewsSource,
    parse_rss,
    relevance,
)
from grokbot.intel.sentiment import LexiconSentiment, SentimentAggregator, SentimentScore

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Sample Feed</title>
    <item>
      <title>Apple surges on record quarter</title>
      <link>https://example.com/aapl</link>
      <pubDate>Mon, 05 Feb 2024 10:00:00 +0000</pubDate>
      <description>Apple beats expectations and upgrades guidance.</description>
    </item>
  </channel>
</rss>
"""


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text
        self.status_code = 200


class _FakeSession:
    """Minimal stand-in for :class:`grokbot.http.ResilientSession`."""

    def __init__(self, text: str = "", error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[str] = []

    def get(self, url: str, params=None, **kwargs):
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        return _FakeResponse(self.text)


def test_parse_rss_extracts_single_item():
    items = parse_rss(RSS_XML, source="feed", symbols=["AAPL"])
    assert len(items) == 1
    item = items[0]
    assert item.title == "Apple surges on record quarter"
    assert item.url == "https://example.com/aapl"
    assert item.source == "feed"
    assert item.published_at == pytest.approx(
        datetime(2024, 2, 5, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    )
    assert "AAPL" in item.symbols


def test_parse_rss_tolerates_malformed_xml():
    assert parse_rss("<rss><channel><item><title>oops") == []
    assert parse_rss("") == []


def test_parse_rss_handles_atom_entries():
    atom = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>Bitcoin rally</title>
        <link href="https://example.com/btc"/>
        <updated>2024-02-05T10:00:00Z</updated>
        <summary>Bitcoin climbs.</summary>
      </entry>
    </feed>"""
    items = parse_rss(atom, source="atom", symbols=["BTC"])
    assert len(items) == 1
    assert items[0].url == "https://example.com/btc"
    assert items[0].published_at > 0
    assert "BTC" in items[0].symbols


def test_rss_source_uses_injected_session():
    session = _FakeSession(RSS_XML)
    source = RssNewsSource("feed", "https://example.com/rss", session=session, symbols=["AAPL"])
    items = source.fetch(limit=5)
    assert len(items) == 1
    assert items[0].title == "Apple surges on record quarter"
    assert session.calls == ["https://example.com/rss"]


def test_rss_source_uses_injected_parser_without_network():
    expected = [NewsItem(id="x", title="parsed", source="fake")]
    source = RssNewsSource("fake", "https://example.com/rss", parser=lambda _xml: expected)
    assert source.fetch(limit=5) == expected


def test_rss_source_builds_a_session_when_none_is_injected(monkeypatch):
    created: list[object] = []

    def _factory(**kwargs):
        session = _FakeSession(RSS_XML)
        created.append(session)
        return session

    monkeypatch.setattr("grokbot.intel.news.ResilientSession", _factory)
    source = RssNewsSource("feed", "https://example.com/rss")
    items = source.fetch(limit=5)
    assert len(items) == 1
    assert len(created) == 1


def test_rss_source_returns_empty_list_on_network_failure():
    session = _FakeSession(error=RuntimeError("boom"))
    source = RssNewsSource("feed", "https://example.com/rss", session=session)
    assert source.fetch(limit=5) == []


class _StubSource:
    """A news source returning a fixed item list."""

    def __init__(self, name: str, items: list[NewsItem], symbols: tuple[str, ...] = ()) -> None:
        self.name = name
        self.items = items
        self.symbols = symbols

    def fetch(self, limit: int = 20) -> list[NewsItem]:
        return self.items[:limit]


def test_aggregator_dedupes_filters_and_sorts():
    now = 1_700_000_000.0
    fresh_old = NewsItem(id="a", title="Fresh", published_at=now - 60, symbols=("AAPL",))
    duplicate = NewsItem(id="a", title="Fresh copy", published_at=now - 60, symbols=("AAPL",))
    newest = NewsItem(id="b", title="Newest", published_at=now - 10, symbols=("AAPL",))
    stale = NewsItem(id="c", title="Stale", published_at=now - 8000, symbols=("AAPL",))

    aggregator = NewsAggregator(
        [_StubSource("one", [fresh_old, duplicate, stale], symbols=("AAPL",)),
         _StubSource("two", [newest], symbols=("AAPL",))],
        lookback_minutes=120,
        min_relevance=0.2,
        now=lambda: now,
    )
    items = aggregator.collect()
    assert [item.id for item in items] == ["b", "a"]
    assert items[0].published_at > items[1].published_at
    assert all(item.score >= 0.2 for item in items)


def test_aggregator_survives_a_failing_source():
    now = 1_700_000_000.0
    good = NewsItem(id="a", title="Good", published_at=now - 10, symbols=("AAPL",))

    class _Broken:
        name = "broken"

        def fetch(self, limit: int = 20) -> list[NewsItem]:
            raise RuntimeError("boom")

    aggregator = NewsAggregator(
        [_Broken(), _StubSource("ok", [good], symbols=("AAPL",))],
        now=lambda: now,
    )
    items = aggregator.collect()
    assert [item.id for item in items] == ["a"]


def test_aggregator_truncates_to_max_items():
    now = 1_700_000_000.0
    items = [
        NewsItem(id=f"id{index}", title=f"Item {index}", published_at=now - index, symbols=("AAPL",))
        for index in range(5)
    ]
    aggregator = NewsAggregator(
        [_StubSource("one", items, symbols=("AAPL",))], max_items=2, now=lambda: now
    )
    assert len(aggregator.collect()) == 2


def test_relevance_exact_symbol_match_is_one():
    item = NewsItem(id="a", title="Anything", symbols=("AAPL",))
    assert relevance(item, ["AAPL"]) == 1.0
    assert relevance(item, ["aapl"]) == 1.0


def test_relevance_keyword_hit_is_positive():
    item = NewsItem(id="a", title="Apple rallies after approval")
    score = relevance(item, ["AAPL"])
    assert 0.0 < score < 1.0


def test_relevance_without_match_is_zero():
    item = NewsItem(id="a", title="Rain in Spain")
    assert relevance(item, ["AAPL"]) == 0.0
    assert relevance(item, []) == 0.0


def test_aggregator_relevant_selects_matching_items():
    items = [
        NewsItem(id="a", title="Apple surges", symbols=("AAPL",)),
        NewsItem(id="b", title="Unrelated weather story"),
    ]
    aggregator = NewsAggregator([])
    matched = aggregator.relevant(items, "AAPL")
    assert [item.id for item in matched] == ["a"]


def test_sentiment_scores_positive_and_negative_text():
    scorer = LexiconSentiment()
    positive = scorer.score("Shares surge after approval and upgrade")
    assert positive.label == "positive"
    assert positive.score > 0.15
    assert "surge" in positive.matched

    negative = scorer.score("Stock plunge amid crash and lawsuit")
    assert negative.label == "negative"
    assert negative.score < -0.15


def test_sentiment_is_neutral_without_matches():
    result = LexiconSentiment().score("The weather is fine today")
    assert result == SentimentScore(score=0.0, label="neutral", matched=())


def test_sentiment_aggregator_summarises_items():
    items = [
        NewsItem(id="a", title="Apple surges on approval", source="feed", url="https://x/a"),
        NewsItem(id="b", title="Apple plunges amid lawsuit", source="feed", url="https://x/b"),
    ]
    summary = SentimentAggregator().summarise(items)
    assert summary["count"] == 2
    assert isinstance(summary["score"], float)
    assert summary["label"] in {"positive", "negative", "neutral"}
    assert len(summary["items"]) == 2
    assert summary["items"][0]["title"] == "Apple surges on approval"
    assert summary["items"][0]["source"] == "feed"


def test_sentiment_aggregator_filters_by_symbol():
    items = [
        NewsItem(id="a", title="Tesla drops", symbols=("TSLA",)),
        NewsItem(id="b", title="Apple surges", symbols=("AAPL",)),
    ]
    summary = SentimentAggregator().summarise(items, symbol="TSLA")
    assert summary["count"] == 1
    assert summary["items"][0]["title"] == "Tesla drops"
