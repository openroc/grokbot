"""News collection, relevance scoring and de-duplication.

The module is deliberately deterministic and free of LLM calls: feeds are parsed
with :mod:`xml.etree.ElementTree` (stdlib only) and relevance is computed from
a fixed keyword rule so that behaviour can be unit tested without network
access.
"""
from __future__ import annotations

import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence
from xml.etree import ElementTree

from ..http import ResilientSession
from ..logging_setup import get_logger

logger = get_logger("intel")

__all__ = [
    "NewsItem",
    "NewsSource",
    "RssNewsSource",
    "NewsAggregator",
    "relevance",
    "parse_rss",
]

#: Weight awarded to a single keyword occurrence.
KEYWORD_HIT_WEIGHT = 0.25

#: Well-known aliases used to map a ticker symbol onto words found in headlines.
SYMBOL_ALIASES: Mapping[str, tuple[str, ...]] = {
    "BTC": ("bitcoin",),
    "ETH": ("ethereum", "ether"),
    "SOL": ("solana",),
    "XRP": ("ripple",),
    "DOGE": ("dogecoin",),
    "AAPL": ("apple",),
    "MSFT": ("microsoft",),
    "AMZN": ("amazon",),
    "NVDA": ("nvidia",),
    "TSLA": ("tesla",),
    "META": ("facebook",),
    "GOOGL": ("google", "alphabet"),
    "NFLX": ("netflix",),
    "INTC": ("intel",),
    "AMD": ("advanced micro devices",),
    "COIN": ("coinbase",),
    "SPY": ("s&p 500", "s&p500"),
}


#: Quote currencies stripped from a pair to obtain the bare ticker.
QUOTE_SUFFIXES: tuple[str, ...] = (
    "USDT",
    "BUSD",
    "USDC",
    "TUSD",
    "FDUSD",
    "USD",
    "EUR",
    "BTC",
    "ETH",
    "BNB",
    "TRY",
    "DAI",
)


@dataclass(frozen=True)
class NewsItem:
    """A single news/social item."""

    id: str
    title: str
    url: str = ""
    source: str = ""
    published_at: float = 0.0  # unix seconds
    summary: str = ""
    symbols: tuple[str, ...] = ()
    score: float = 0.0  # relevance 0..1, filled by the aggregator


class NewsSource(Protocol):
    """Structural protocol implemented by every news source."""

    name: str

    def fetch(self, limit: int = 20) -> list[NewsItem]:
        """Return up to ``limit`` items."""
        ...


def _local_name(tag: str) -> str:
    """Strip an XML namespace from ``tag``."""
    return tag.rsplit("}", 1)[-1]


def _text(element: ElementTree.Element | None) -> str:
    """Return the whitespace-collapsed text of ``element``."""
    if element is None:
        return ""
    return re.sub(r"\s+", " ", "".join(element.itertext())).strip()


def _child(element: ElementTree.Element, *names: str) -> ElementTree.Element | None:
    """Return the first direct child whose local name matches one of ``names``."""
    wanted = {name.lower() for name in names}
    for child in element:
        if _local_name(child.tag).lower() in wanted:
            return child
    return None


def _strip_html(text: str) -> str:
    """Remove HTML tags from ``text``."""
    return re.sub(r"<[^>]+>", " ", text)


def _parse_timestamp(raw: str) -> float:
    """Parse an RFC 822 or ISO-8601 timestamp into unix seconds (0.0 on failure)."""
    raw = raw.strip()
    if not raw:
        return 0.0
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def _mentions(text: str, keywords: Sequence[str]) -> bool:
    """Return True when any keyword occurs in ``text`` as a whole word."""
    lowered = text.lower()
    for keyword in keywords:
        if re.search(rf"(?<!\w){re.escape(keyword.lower())}(?!\w)", lowered):
            return True
    return False


def _base_ticker(symbol: str) -> str:
    """Return the bare ticker of ``symbol``.

    ``"BTCUSDT"`` -> ``"BTC"``.  Symbols that are already bare tickers are
    returned unchanged.  The longest known quote suffix wins so that ``USDT``
    is stripped before ``USD``.
    """
    upper = symbol.strip().upper()
    for suffix in QUOTE_SUFFIXES:
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return upper[: -len(suffix)]
    return upper


def _symbol_keywords(symbol: str) -> tuple[str, ...]:
    """Return the searchable keywords derived from ``symbol``."""
    cleaned = symbol.strip()
    if not cleaned:
        return ()
    keywords = [cleaned]
    upper = cleaned.upper()
    base = _base_ticker(cleaned)
    if base != upper:
        keywords.append(base)
    aliases = SYMBOL_ALIASES.get(base) or SYMBOL_ALIASES.get(upper, ())
    keywords.extend(aliases)
    seen: dict[str, None] = {}
    for keyword in keywords:
        seen.setdefault(keyword.lower(), None)
    return tuple(seen)


def relevance(item: NewsItem, symbols: Sequence[str]) -> float:
    """Return the relevance of ``item`` for ``symbols`` as a value in ``0..1``.

    An item whose own ``symbols`` contain one of the queried symbols exactly
    (case-insensitive) is a full match and scores ``1.0``.  Otherwise every
    occurrence of a symbol-related keyword in the title and summary is worth
    ``0.25``, capped at ``1.0``.  Nothing matched yields ``0.0``.
    """
    if not symbols:
        return 0.0
    item_symbols = {sym.strip().lower() for sym in item.symbols if sym.strip()}
    for symbol in symbols:
        if symbol.strip().lower() in item_symbols:
            return 1.0

    keywords: list[str] = []
    for symbol in symbols:
        for keyword in _symbol_keywords(symbol):
            if keyword not in keywords:
                keywords.append(keyword)
    if not keywords:
        return 0.0

    pattern = re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(keyword) for keyword in keywords) + r")(?!\w)",
        re.IGNORECASE,
    )
    haystack = f"{item.title} {item.summary}"
    hits = len(pattern.findall(haystack))
    if hits == 0:
        return 0.0
    return min(1.0, hits * KEYWORD_HIT_WEIGHT)


def parse_rss(
    xml_text: str,
    *,
    source: str = "",
    symbols: Sequence[str] = (),
) -> list[NewsItem]:
    """Parse an RSS 2.0 (or Atom) document into :class:`NewsItem` objects.

    Malformed XML yields an empty list instead of raising.  Items whose text
    mentions one of ``symbols`` are tagged with it.
    """
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        logger.warning("malformed feed XML from source=%s", source or "?")
        return []

    items: list[NewsItem] = []
    for element in root.iter():
        if _local_name(element.tag).lower() not in {"item", "entry"}:
            continue

        title = _text(_child(element, "title"))
        link = ""
        link_el = _child(element, "link")
        if link_el is not None:
            link = (link_el.get("href") or _text(link_el)).strip()
        summary = _strip_html(_text(_child(element, "description", "summary", "content")))
        summary = re.sub(r"\s+", " ", summary).strip()

        date_raw = _text(_child(element, "pubDate", "published", "updated", "date"))
        published_at = _parse_timestamp(date_raw)

        guid = _text(_child(element, "guid", "id"))
        if guid:
            item_id = guid
        elif link:
            item_id = link
        else:
            digest = hashlib.sha1(f"{source}|{title}".encode("utf-8")).hexdigest()
            item_id = f"{source or 'news'}:{digest[:16]}"

        tagged = tuple(
            symbol
            for symbol in symbols
            if _symbol_keywords(symbol) and _mentions(f"{title} {summary}", _symbol_keywords(symbol))
        )
        items.append(
            NewsItem(
                id=item_id,
                title=title,
                url=link,
                source=source,
                published_at=published_at,
                summary=summary,
                symbols=tagged,
            )
        )
    return items


class RssNewsSource:
    """Reads an RSS 2.0 feed with :mod:`xml.etree.ElementTree` (stdlib only)."""

    def __init__(
        self,
        name: str,
        url: str,
        *,
        session: ResilientSession | None = None,
        timeout_s: float = 10.0,
        symbols: Sequence[str] = (),
        parser: Callable[[str], list[NewsItem]] | None = None,
    ) -> None:
        self.name = name
        self.url = url
        self.timeout_s = timeout_s
        self.symbols = tuple(symbols)
        self._session = session
        self._parser = parser

    def fetch(self, limit: int = 20) -> list[NewsItem]:
        """Fetch and parse the feed; never raises on network failure."""
        parser = self._parser
        session = self._session
        if session is None and parser is None:
            # Build a default client lazily; a custom parser needs no transport.
            session = ResilientSession(timeout_s=self.timeout_s)
            self._session = session
        text = ""
        if session is not None:
            try:
                text = session.get(self.url).text
            except Exception as exc:  # noqa: BLE001 - a bad feed must not break collection
                logger.warning("feed fetch failed for source=%s: %s", self.name, exc)
                return []

        try:
            if parser is not None:
                items = _call_parser(parser, text)
            else:
                items = parse_rss(text, source=self.name, symbols=self.symbols)
        except Exception as exc:  # noqa: BLE001 - malformed feeds must not break collection
            logger.warning("feed parse failed for source=%s: %s", self.name, exc)
            return []
        if limit is not None and limit >= 0:
            items = items[:limit]
        return items


def _call_parser(parser: Callable[..., Any], text: str) -> list[NewsItem]:
    """Call ``parser`` with the feed text, or without arguments when allowed."""
    try:
        import inspect

        signature = inspect.signature(parser)
        required = [
            parameter
            for parameter in signature.parameters.values()
            if parameter.kind
            in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)
            and parameter.default is parameter.empty
        ]
        if not required:
            return list(parser())
    except (TypeError, ValueError):
        pass
    return list(parser(text))


class NewsAggregator:
    """Collects, de-duplicates, filters and scores news items."""

    def __init__(
        self,
        sources: Sequence[NewsSource] | None = None,
        *,
        max_items: int = 20,
        lookback_minutes: int = 120,
        min_relevance: float = 0.2,
        now: Callable[[], float] = time.time,
        max_workers: int = 1,
    ) -> None:
        self.sources = list(sources or [])
        self.max_items = max_items
        self.lookback_minutes = lookback_minutes
        self.min_relevance = min_relevance
        #: How many sources are fetched at the same time.  ``1`` keeps the
        #: serial fetch; a higher number makes a round in which every source
        #: stalls cost one timeout instead of one timeout per source.
        self.max_workers = max(1, int(max_workers))
        self._now = now

    def collect(self) -> list[NewsItem]:
        """Return the collected items, newest first, with ``score`` filled in."""
        collected: list[NewsItem] = []
        for items in self._fetch_all():
            collected.extend(items)

        deduped: dict[str, NewsItem] = {}
        for item in collected:
            key = item.id or item.url or f"{item.title}|{item.source}"
            if key in deduped:
                continue
            deduped[key] = item

        cutoff = self._now() - self.lookback_minutes * 60.0
        # Items without a timestamp are treated as stale: only published items
        # inside the lookback window survive.
        aged = [item for item in deduped.values() if item.published_at >= cutoff]

        symbols = self._all_symbols(aged)
        scored: list[NewsItem] = []
        for item in aged:
            score = relevance(item, symbols) if symbols else 0.0
            if symbols and score < self.min_relevance:
                continue
            scored.append(replace(item, score=score))

        scored.sort(key=lambda item: item.published_at, reverse=True)
        if self.max_items is not None and self.max_items >= 0:
            scored = scored[: self.max_items]
        return scored

    def _fetch_all(self) -> list[list[NewsItem]]:
        """Fetch every source and return their items, source by source.

        With ``max_workers > 1`` the sources are fetched concurrently: a round
        in which every source stalls then costs one timeout instead of one
        timeout per source.  The order of the returned lists follows the order
        of the sources, so the batch does not depend on which source answered
        first.
        """
        if self.max_workers <= 1 or len(self.sources) <= 1:
            return [self._fetch_source(source) for source in self.sources]

        workers = min(self.max_workers, len(self.sources))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._fetch_source, source) for source in self.sources]
            return [future.result() for future in futures]

    def _fetch_source(self, source: NewsSource) -> list[NewsItem]:
        """Fetch one source; a broken feed never breaks the batch."""
        try:
            return list(source.fetch(limit=self.max_items))
        except Exception as exc:  # noqa: BLE001 - one broken feed must not break the batch
            logger.warning("source %s failed: %s", getattr(source, "name", "?"), exc)
            return []

    def relevant(self, items: Iterable[NewsItem], symbol: str) -> list[NewsItem]:
        """Return the items that are relevant for ``symbol``, most relevant first."""
        matches = [item for item in items if relevance(item, (symbol,)) > 0.0]
        matches.sort(key=lambda item: relevance(item, (symbol,)), reverse=True)
        return matches

    def _all_symbols(self, items: Sequence[NewsItem]) -> tuple[str, ...]:
        """Return the symbol universe used for scoring.

        Symbols configured on the sources take precedence; when no source
        declares any, the symbols referenced by the items themselves are used.
        """
        symbols: list[str] = []
        for source in self.sources:
            for symbol in getattr(source, "symbols", ()) or ():
                if symbol not in symbols:
                    symbols.append(symbol)
        if not symbols:
            for item in items:
                for symbol in item.symbols:
                    if symbol not in symbols:
                        symbols.append(symbol)
        return tuple(symbols)
