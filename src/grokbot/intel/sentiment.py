"""Deterministic lexicon sentiment scoring.

No LLM calls: the score is computed from a small built-in English finance
lexicon using whole-word, case-insensitive matching.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..logging_setup import get_logger
from .news import NewsItem

logger = get_logger("intel")

__all__ = [
    "SentimentScore",
    "LexiconSentiment",
    "SentimentAggregator",
    "POSITIVE_LEXICON",
    "NEGATIVE_LEXICON",
]

#: Score above which an item is labelled ``positive``.
POSITIVE_THRESHOLD = 0.15

#: Score below which an item is labelled ``negative``.
NEGATIVE_THRESHOLD = -0.15

#: Built-in positive finance lexicon with weights in ``[-1, 1]``.
POSITIVE_LEXICON: Mapping[str, float] = {
    "surge": 0.8,
    "surges": 0.8,
    "soar": 0.8,
    "soars": 0.8,
    "rally": 0.7,
    "rallies": 0.7,
    "breakout": 0.7,
    "approval": 0.7,
    "approved": 0.7,
    "upgrade": 0.7,
    "upgraded": 0.7,
    "beat": 0.6,
    "beats": 0.6,
    "gain": 0.5,
    "gains": 0.5,
    "profit": 0.5,
    "profits": 0.5,
    "bullish": 0.7,
    "record": 0.5,
    "strong": 0.5,
    "growth": 0.5,
    "expand": 0.5,
    "expansion": 0.5,
    "optimism": 0.6,
    "outperform": 0.6,
    "boost": 0.5,
    "boosts": 0.5,
    "recovery": 0.6,
    "rebound": 0.6,
    "partnership": 0.5,
    "dividend": 0.4,
    "buyback": 0.4,
}

#: Built-in negative finance lexicon with weights in ``[-1, 1]``.
NEGATIVE_LEXICON: Mapping[str, float] = {
    "plunge": -0.8,
    "plunges": -0.8,
    "crash": -0.9,
    "crashes": -0.9,
    "tumble": -0.6,
    "tumbles": -0.6,
    "slump": -0.7,
    "slumps": -0.7,
    "ban": -0.7,
    "banned": -0.7,
    "downgrade": -0.7,
    "downgraded": -0.7,
    "lawsuit": -0.7,
    "probe": -0.6,
    "investigation": -0.6,
    "fraud": -0.9,
    "scandal": -0.8,
    "loss": -0.6,
    "losses": -0.6,
    "miss": -0.5,
    "misses": -0.5,
    "bearish": -0.7,
    "weak": -0.5,
    "decline": -0.5,
    "declines": -0.5,
    "warning": -0.6,
    "recall": -0.6,
    "halt": -0.6,
    "bankruptcy": -0.9,
    "layoff": -0.5,
    "layoffs": -0.5,
    "default": -0.8,
    "penalty": -0.6,
    "selloff": -0.6,
    "downturn": -0.6,
}


@dataclass(frozen=True)
class SentimentScore:
    """The sentiment of a piece of text."""

    score: float  # -1.0 .. 1.0
    label: str  # "positive" | "negative" | "neutral"
    matched: tuple[str, ...] = ()


class LexiconSentiment:
    """Scores text against a positive/negative word lexicon."""

    def __init__(
        self,
        positive: Mapping[str, float] | None = None,
        negative: Mapping[str, float] | None = None,
    ) -> None:
        self.positive = dict(POSITIVE_LEXICON if positive is None else positive)
        self.negative = dict(NEGATIVE_LEXICON if negative is None else negative)
        self._pattern = self._build_pattern(self.positive, self.negative)

    @staticmethod
    def _build_pattern(
        positive: Mapping[str, float],
        negative: Mapping[str, float],
    ) -> re.Pattern[str] | None:
        """Compile a whole-word alternation over all lexicon words."""
        words = sorted({word.lower() for word in positive} | {word.lower() for word in negative})
        if not words:
            return None
        alternation = "|".join(re.escape(word) for word in words)
        return re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE)

    def score(self, text: str) -> SentimentScore:
        """Return the sentiment of ``text``."""
        if not text or not text.strip() or self._pattern is None:
            return SentimentScore(score=0.0, label="neutral", matched=())

        matched: set[str] = set()
        for match in self._pattern.finditer(text):
            matched.add(match.group(0).lower())
        if not matched:
            return SentimentScore(score=0.0, label="neutral", matched=())

        total = 0.0
        for word in matched:
            total += float(self.positive.get(word, self.negative.get(word, 0.0)))
        value = max(-1.0, min(1.0, total / len(matched)))
        if value > POSITIVE_THRESHOLD:
            label = "positive"
        elif value < NEGATIVE_THRESHOLD:
            label = "negative"
        else:
            label = "neutral"
        return SentimentScore(score=value, label=label, matched=tuple(sorted(matched)))


class SentimentAggregator:
    """Scores news items and summarises their sentiment."""

    def __init__(self, scorer: LexiconSentiment | None = None) -> None:
        self.scorer = scorer or LexiconSentiment()

    def score_items(self, items: Iterable[NewsItem]) -> list[tuple[NewsItem, SentimentScore]]:
        """Return ``(item, score)`` pairs for every item."""
        scored: list[tuple[NewsItem, SentimentScore]] = []
        for item in items:
            text = f"{item.title} {item.summary}".strip()
            scored.append((item, self.scorer.score(text)))
        return scored

    def summarise(self, items: Iterable[NewsItem], symbol: str = "") -> dict[str, Any]:
        """Summarise the sentiment of ``items``.

        When ``symbol`` is given, only items mentioning that symbol (in their
        own ``symbols`` or in their text) are considered.
        """
        materialised = list(items)
        if symbol:
            needle = symbol.strip().lower()
            materialised = [
                item
                for item in materialised
                if needle in {sym.lower() for sym in item.symbols}
                or needle in f"{item.title} {item.summary}".lower()
            ]

        scored = self.score_items(materialised)
        if scored:
            mean = sum(score.score for _item, score in scored) / len(scored)
        else:
            mean = 0.0
            logger.debug("sentiment summary for symbol=%s has no matching items", symbol or "*")
        if mean > POSITIVE_THRESHOLD:
            label = "positive"
        elif mean < NEGATIVE_THRESHOLD:
            label = "negative"
        else:
            label = "neutral"

        payload = {
            "score": mean,
            "label": label,
            "count": len(scored),
            "items": [
                {
                    "title": item.title,
                    "score": score.score,
                    "label": score.label,
                    "source": item.source,
                    "url": item.url,
                    "published_at": item.published_at,
                }
                for item, score in scored
            ],
        }
        return payload
