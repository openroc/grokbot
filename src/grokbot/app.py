"""Application wiring and the trading loop.

:class:`TradingApp` assembles the whole system and runs the trading loop:

* market data (Binance order books, klines),
* the trigger gate that decides *when* the model may think,
* the Grok decision engine (proposals only),
* the deterministic risk gateway (guards + risk manager),
* the execution engine (OMS),
* the audit store and the operator notifier.

The three modes are strictly separated:

``backtest`` / ``simulation``
    never open a network connection to an exchange and never talk to the
    model; they replay recorded or synthetic data (see
    :mod:`grokbot.simulation.backtest`).
``paper``
    trades with live market data against the simulated broker.
``live``
    trades with live market data against the exchange; it refuses to start
    without credentials and without an explicit operator confirmation.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from .alerts import Notifier
from .audit import (
    AIDecisionLog,
    AuditStore,
    OrderRecord,
    RiskEvaluation,
    SystemEvent,
    context_summary,
)
from .clients.binance import BinanceClient
from .config import Settings, resolve_proxy
from .decision import DecisionEngine, DecisionOutcome, SnapshotBuilder
from .errors import GrokBotError, merge_reason
from .execution.broker import Broker
from .execution.engine import ExecutionEngine, ExecutionResult
from .execution.live import LiveBroker
from .execution.paper import PaperBroker
from .http import ResilientSession, build_session, redact_url
from .intel.news import NewsAggregator, NewsItem, RssNewsSource, parse_rss
from .intel.sentiment import SentimentAggregator
from .killswitch import read_state as read_kill_switch
from .llm.grok import GrokClient
from .llm.tools import READ_ONLY_TOOLS, ToolRegistry, ensure_read_only
from .logging_setup import configure_logging, context_filter, get_logger
from .marketdata.collector import MarketDataCollector
from .marketdata.recorder import MarketDataRecorder
from .models import MarketSnapshot, OrderBook, Portfolio
from .monitoring import ErrorMonitor
from .risk.guards import GuardConfig, GuardSet
from .risk.manager import RiskManager
from .strategy.base import Action, Signal
from .triggers import TriggerGate
from .web.server import WebDashboard
from .web.state import AppDashboardState

logger = get_logger("app")

#: Share of the daily token budget below which the operator is warned.
BUDGET_WARN_RATIO = 0.2


@dataclass
class AppStatus:
    """Snapshot of the running system."""

    mode: str
    symbols: list[str] = field(default_factory=list)
    equity: float = 0.0
    cash: float = 0.0
    positions: int = 0
    orders_submitted: int = 0
    orders_blocked: int = 0
    risk_blocks: int = 0
    open_orders: int = 0
    decisions: int = 0
    degraded_decisions: int = 0
    llm_tokens: int = 0
    kill_switch: bool = False
    uptime_s: float = 0.0
    last_error: str = ""
    #: Configured daily token budget of the decision engine (0 = unlimited).
    llm_token_budget: int = 0
    #: Tokens still available before the daily budget is exhausted.
    llm_tokens_remaining: int = 0
    #: Whether the news / sentiment feed is enabled *and* has at least one source.
    intel_enabled: bool = False
    #: Number of configured news sources (0 = the model sees no news).
    intel_feeds: int = 0


def build_news_aggregator(settings: Settings, session: Any) -> NewsAggregator:
    """Build the news aggregator described by ``settings.intel``.

    The aggregator is shared by the trading loop and the one-shot CLI
    commands so that both see exactly the same feeds.
    """
    sources = [
        RssNewsSource(
            name=_feed_name(url, index),
            url=url,
            session=session,
            timeout_s=settings.intel.request_timeout_s,
            symbols=list(settings.symbols),
        )
        for index, url in enumerate(settings.intel.feeds)
    ]
    return NewsAggregator(
        sources,
        max_items=settings.intel.max_items,
        lookback_minutes=settings.intel.lookback_minutes,
        min_relevance=settings.intel.min_relevance,
        max_workers=settings.intel.fetch_workers,
    )


def _feed_name(url: str, index: int) -> str:
    """Return a human readable name for a feed URL (its host, or ``feed-N``)."""
    host = urlsplit(url).netloc.lower()
    if not host:
        return f"feed-{index}"
    return host.removeprefix("www.") or f"feed-{index}"


#: ``Accept`` header used for the feed requests.  The feeds are RSS documents,
#: so the default JSON content type of the shared session would ask for
#: something the sites do not serve.
NEWS_ACCEPT = "application/rss+xml, application/xml;q=0.9, */*;q=0.8"


def news_route(settings: Settings) -> str | None:
    """Return the resolved route used for the news fetches.

    ``intel.proxy`` wins; an empty value inherits ``network.proxy``.  ``None``
    means "no proxy".
    """
    raw = settings.intel.proxy if settings.intel.proxy else settings.network.proxy
    return resolve_proxy(raw)


def uses_local_dns(proxy: str | None) -> bool:
    """Return ``True`` when the proxy resolves the host name locally.

    ``socks5://`` hands the host name to ``requests``, which resolves it with
    the local resolver before the tunnel is opened.  ``socks5h://`` sends the
    host name to the proxy, which resolves it itself.  A poisoned or filtered
    local resolver therefore breaks every ``socks5://`` route while
    ``socks5h://`` keeps working.
    """
    if not proxy:
        return False
    scheme = proxy.split("://", 1)[0].strip().lower()
    return scheme in {"socks5", "socks4", "socks"}


def build_news_session(settings: Settings) -> ResilientSession:
    """Create the HTTP session used for the news fetches.

    The news fetches run **inside** the trading loop, so they must not stall
    it: the session uses the (shorter) ``intel.request_timeout_s`` instead of
    the network timeout and allows ``intel.max_retries`` retries per feed
    (``0`` by default, so a stalled feed costs exactly one timeout;
    ``1`` means one retry, i.e. two attempts in the worst case - which
    doubles the time the loop is blocked).  The per-host circuit breaker makes
    the following evaluations fail immediately.  ``intel.proxy`` decides the
    route; it is separate from the model route on purpose: a news site blocked
    on the direct route may still be reachable through a proxy, while the
    model gateway usually must not go through one.  A feed that answers with
    HTTP 429 is put on a cool-down instead of being retried, so a rate-limited
    site is left alone.
    """
    network = settings.network
    raw = settings.intel.proxy if settings.intel.proxy else network.proxy
    return ResilientSession(
        timeout_s=settings.intel.request_timeout_s,
        max_retries=settings.intel.max_retries,
        rate_limit_per_s=network.rate_limit_per_s,
        circuit_failure_threshold=network.circuit_failure_threshold,
        circuit_reset_s=network.circuit_reset_s,
        rate_limit_cooldown_s=network.rate_limit_cooldown_s,
        rate_limit_cooldown_max_s=network.rate_limit_cooldown_max_s,
        proxy=resolve_proxy(raw),
        user_agent=network.user_agent,
        default_accept=NEWS_ACCEPT,
        # The digest is refreshed every ``intel.refresh_interval_s`` (300 s by
        # default), so the connection idles for a full interval between two
        # rounds.  A pooled keep-alive connection that the upstream closed in
        # the meantime is only noticed when the read runs into the timeout,
        # which cost 15 s per feed and emptied the news context of every
        # decision in the following interval (measured on 2026-12-13: every
        # source timed out in one round out of two).  Closing the connection
        # after every request makes the stale connection impossible: the
        # handshake costs about 0.5 s per round, which is negligible next to
        # the 300 s refresh interval.  The news session only - the shared
        # session (Binance, model gateway) keeps its pooled connections.
        close_connection=True,
    )


class TradingApp:
    """The trading system."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: BinanceClient | None = None,
        broker: Broker | None = None,
        grok_client: GrokClient | None = None,
        decision_engine: DecisionEngine | None = None,
        audit: AuditStore | None = None,
        notifier: Notifier | None = None,
        recorder: MarketDataRecorder | None = None,
        monitor: ErrorMonitor | None = None,
        news: NewsAggregator | None = None,
    ) -> None:
        self.settings = settings
        self.monitor = monitor or ErrorMonitor(
            threshold=settings.monitoring.error_threshold,
            window_s=settings.monitoring.error_window_s,
            webhook=settings.monitoring.alert_webhook,
        )
        self.session = build_session(settings)
        #: Sessions created on top of :attr:`session` (model, news) that have to
        #: be closed on shutdown as well.
        self._owned_sessions: list[ResilientSession] = []
        self.client = client or BinanceClient(settings.network.exchange_host, self.session)
        self.recorder = recorder

        self.portfolio = Portfolio(cash=Decimal(str(settings.risk.bankroll)))
        self.risk = RiskManager(settings.risk, self.portfolio)
        self.guards = GuardSet(
            GuardConfig(
                tick_size=Decimal(str(settings.execution.price_tick)),
                min_size=Decimal(str(settings.risk.min_order_size)),
                max_size=Decimal(str(settings.risk.max_order_size)),
                max_price_deviation=Decimal(str(settings.risk.max_price_deviation)),
                duplicate_window_s=settings.execution.duplicate_window_s,
                max_open_orders=settings.risk.max_open_orders,
                min_notional=Decimal(str(settings.risk.min_order_notional)),
            )
        )
        self.broker = broker or self._build_broker()
        # The engine never blocks the trading loop.  In live mode an accepted
        # order that does not fill immediately stays open and its fills are
        # collected asynchronously by ``poll_open_fills``; in paper mode the
        # order is pulled straight away.
        self.engine = ExecutionEngine(
            self.broker,
            self.risk,
            self.guards,
            self.monitor,
            settings,
            wait_for_fills=settings.is_live,
        )

        # -- intelligence ---------------------------------------------------
        self.grok = grok_client
        if self.grok is None and settings.grok.enabled:
            self.grok = GrokClient(settings.grok, self._grok_session())
        self.gate = TriggerGate(settings.triggers)
        self.audit = audit if audit is not None else AuditStore(settings.monitoring.audit_db_path)
        self.notifier = notifier if notifier is not None else Notifier.from_config(
            settings.alerts, session=self.session
        )
        self.news = news if news is not None else self._build_news()
        self.sentiment = SentimentAggregator()
        self.snapshot_builder = SnapshotBuilder(
            candles_provider=self._candles_for,
            news_provider=self._news_for,
            sentiment_provider=self._sentiment_for,
            candle_limit=settings.market_data.kline_limit,
        )
        self.decision_engine = decision_engine
        if self.decision_engine is None and self.grok is not None:
            self.decision_engine = DecisionEngine(
                self.grok,
                settings.risk,
                # The decision timeout covers the whole model call (including
                # the HTTP retries); it must not be shorter than the retry
                # budget, otherwise a retry that would have succeeded is
                # thrown away (and its tokens are burned for nothing).
                timeout_s=settings.decision_timeout_s,
                tools=list(READ_ONLY_TOOLS),
                tool_handlers=self._tool_handlers,
                usage_sink=self._record_late_usage,
            )
        ensure_read_only(list(READ_ONLY_TOOLS))

        self.collector: MarketDataCollector | None = None
        self._started_at = time.time()
        self._stop = threading.Event()
        self._last_error = ""
        self._decisions = 0
        self._degraded = 0
        self._protective: dict[str, dict[str, float]] = {}
        self._news_items: list[NewsItem] = []
        self._news_fetched_at = 0.0
        self._last_heartbeat = 0.0
        self._kill_switch_engaged = False
        #: Per-symbol cooldown until which no new proposal is requested.
        #: Set after a protective exit so the model cannot immediately
        #: re-enter the position it was just stopped out of.
        self._cooldown_until: dict[str, float] = {}
        #: The most recent proposals, exposed to the model through the
        #: ``get_recent_decisions`` read-only tool.
        self._recent_decisions: deque[dict[str, Any]] = deque(maxlen=50)
        #: Token counters (and the reason) of model calls that outlived the
        #: decision timeout, keyed by decision id.  The bound keeps a stuck
        #: decision (one that is never written) from piling up forever.
        self._late_usage: dict[str, tuple[int, int, str]] = {}
        #: The (UTC) day the LLM token budget counters belong to.
        self._budget_day = datetime.now(timezone.utc).date()
        #: Whether the operator was already warned about the token budget.
        self._budget_warned = False
        self._budget_exhausted_reported = False
        #: The local web dashboard (only when ``web.enabled`` is set).
        self._web: WebDashboard | None = None

    # -- construction -------------------------------------------------------
    def _grok_session(self) -> ResilientSession:
        """Return the HTTP session used for model calls.

        The exchange needs the outbound proxy, while the model endpoint often
        lives inside the LAN (an OpenAI-compatible gateway) and is *not*
        reachable through that proxy.  ``grok.proxy`` decides which route the
        decision layer takes; when it matches the shared session the session is
        reused.
        """
        settings = self.settings
        raw = settings.grok.proxy if settings.grok.proxy else settings.network.proxy
        if resolve_proxy(raw) == resolve_proxy(settings.network.proxy):
            return self.session
        session = build_session(settings, proxy=raw)
        self._owned_sessions.append(session)
        return session

    def _news_session(self) -> ResilientSession:
        """Return the HTTP session used for the news fetches.

        The news layer gets its own session: its own route (``intel.proxy``),
        its own timeout and no retries - a dead feed must not stall the
        trading loop.  The session is owned by the app and closed on shutdown.
        """
        session = build_news_session(self.settings)
        self._owned_sessions.append(session)
        return session

    def _build_broker(self) -> Broker:
        """Build the broker for the configured mode."""
        if self.settings.is_live:
            if not self.client.has_credentials():
                raise GrokBotError(
                    "live trading requires Binance credentials "
                    "(environment variables BINANCE_API_KEY / BINANCE_API_SECRET)"
                )
            return LiveBroker(self.client)
        return PaperBroker(
            book_provider=lambda symbol: self.collector.latest(symbol) if self.collector else None,
            fill_ratio=self.settings.execution.paper_fill_ratio,
            latency_ms_mean=self.settings.execution.latency_ms_mean,
            latency_ms_std=self.settings.execution.latency_ms_std,
            partial_fill_ratio=self.settings.execution.partial_fill_ratio,
        )

    def _build_news(self) -> NewsAggregator:
        """Build the news aggregator from the configured feeds."""
        if not self.settings.intel.enabled or not self.settings.intel.feeds:
            # Without a source there is nothing to fetch: the shared session is
            # enough and no dedicated news session is opened.
            return build_news_aggregator(self.settings, self.session)
        return build_news_aggregator(self.settings, self._news_session())

    # -- market data --------------------------------------------------------
    def setup_collector(self, symbols: list[str]) -> MarketDataCollector:
        """Create the market-data collector for ``symbols``."""
        self._load_tick_sizes(symbols)
        self.collector = MarketDataCollector(
            fetch_books=self._fetch_books,
            token_ids=symbols,
            settings=self.settings,
            recorder=self.recorder if self.settings.market_data.record else None,
        )
        return self.collector

    def _fetch_books(self, symbols: list[str]) -> dict[str, OrderBook]:
        """Fetch the order books of ``symbols``."""
        return self.client.get_books(symbols, depth=self.settings.market_data.book_depth)

    def _load_tick_sizes(self, symbols: list[str]) -> None:
        """Remember the exchange filters per symbol (best effort).

        The tick size rounds the price, the step size is the quantity grid
        the risk layer quantises to, and the minimum quantity / notional are
        the order floors the exchange enforces.
        """
        for symbol in symbols:
            try:
                filters = self.client.symbol_filters(symbol)
            except Exception as exc:  # noqa: BLE001 - keep the configured default
                logger.warning("could not fetch tick size for %s: %s", symbol, exc)
                continue
            tick = filters.get("tick_size") or Decimal(0)
            if tick > 0:
                self.guards.set_tick_size(symbol, tick)
            step = filters.get("step_size") or Decimal(0)
            if step > 0:
                self.risk.set_step_size(symbol, step)
            min_qty = filters.get("min_qty") or Decimal(0)
            min_notional = filters.get("min_notional") or Decimal(0)
            if min_qty > 0 or min_notional > 0:
                self.guards.set_min_order(symbol, min_qty, min_notional)

    def _candles_for(self, symbol: str) -> list[dict[str, Any]]:
        """Return the recent candles of ``symbol``."""
        return self.client.get_klines(
            symbol,
            interval=self.settings.market_data.kline_interval,
            limit=self.settings.market_data.kline_limit,
        )

    # -- news ---------------------------------------------------------------
    def _refresh_news(self) -> list[NewsItem]:
        """Refresh the news digest at most every ``intel.refresh_interval_s``.

        The digest is refreshed **by time**, not by whether it happens to be
        empty: a non-empty cache used to short-circuit the whole check, so the
        first successful collection froze the news for the entire lifetime of
        the process - new articles never reached the model again.

        The interval is a configuration value because it is the request rate
        towards the RSS sources: the main loop builds a snapshot every couple
        of seconds, so a short interval hammers the feeds (and an IP-limited
        feed answers 429) even though the model only reads the digest at the
        next evaluation.  A failed round does not shorten the wait either -
        the next attempt happens one interval later.
        """
        if not self.settings.intel.enabled:
            return []
        now = time.monotonic()
        interval = self.settings.intel.refresh_interval_s
        if (now - self._news_fetched_at) < interval:
            return self._news_items
        self._news_fetched_at = now
        try:
            self._news_items = self.news.collect()
        except Exception as exc:  # noqa: BLE001 - news must never break the loop
            logger.warning("news collection failed: %s", exc)
            self._news_items = []
        return self._news_items

    def _news_for(self, symbol: str) -> list[dict[str, Any]]:
        """Return the relevant news items of ``symbol``."""
        items = self._refresh_news()
        if not items:
            return []
        relevant = self.news.relevant(items, symbol)
        return [
            {
                "title": item.title,
                "source": item.source,
                "url": item.url,
                "published_at": item.published_at,
                "score": round(item.score, 3),
            }
            for item in relevant[: self.settings.intel.max_items]
        ]

    @staticmethod
    def _news_keys(snapshot: MarketSnapshot) -> list[str]:
        """Return the identifiers of the news items carried by ``snapshot``.

        The article URL identifies an item when the feed provides one; the
        source and the title are the fallback.  The keys are what lets the
        trigger gate tell a **new** article apart from one that is merely
        still inside the lookback window.
        """
        keys: list[str] = []
        for item in snapshot.news or []:
            url = str(item.get("url") or "").strip()
            if url:
                keys.append(url)
                continue
            title = str(item.get("title") or "").strip()
            source = str(item.get("source") or "").strip()
            if title or source:
                keys.append(f"{source}|{title}")
        return keys

    def _sentiment_for(self, symbol: str) -> dict[str, Any]:
        """Return the sentiment summary of ``symbol``."""
        items = self._refresh_news()
        if not items:
            return {}
        if self.settings.intel.use_grok_sentiment and self.grok is not None:
            summary = self._grok_sentiment(symbol, items)
            if summary is not None:
                return summary
        return self.sentiment.summarise(items, symbol)

    def _grok_sentiment(
        self, symbol: str, items: list[NewsItem]
    ) -> dict[str, Any] | None:
        """Ask the model for a sentiment summary (falls back to the local one)."""
        try:
            summary = self.grok.sentiment_summary(items, symbol)
        except Exception as exc:  # noqa: BLE001 - fall back to the local scorer
            logger.warning("grok sentiment failed for %s: %s", symbol, exc)
            return None
        if not summary:
            return None
        return dict(summary)

    # -- read-only tools ----------------------------------------------------
    # The model may call these while it thinks.  They only ever *read* state:
    # nothing here places, changes or cancels an order.

    def _tool_handlers(
        self, symbol: str
    ) -> dict[str, Callable[[dict[str, Any]], Any]]:
        """Return the read-only tool handlers bound to ``symbol``."""
        return {
            "get_market_snapshot": lambda args: self._tool_market_snapshot(symbol),
            "get_order_book": lambda args: self._tool_order_book(symbol, args),
            "get_candles": lambda args: self._tool_candles(symbol, args),
            "get_position": lambda args: self._tool_position(symbol),
            "get_portfolio": lambda args: self._tool_portfolio(),
            "get_recent_decisions": lambda args: self._tool_recent_decisions(symbol, args),
            "get_news": lambda args: self._tool_news(symbol, args),
        }

    def _tool_market_snapshot(self, symbol: str) -> dict[str, Any]:
        """Return the current market snapshot of ``symbol``."""
        book = self.collector.latest(symbol) if self.collector else None
        snapshot = self.snapshot_builder.build(symbol, book, self.portfolio)
        return dict(snapshot.to_context())

    def _tool_order_book(self, symbol: str, args: dict[str, Any]) -> dict[str, Any]:
        """Return the top levels of the order book of ``symbol``."""
        book = self.collector.latest(symbol) if self.collector else None
        if book is None:
            return {"error": f"no order book available for {symbol}"}
        levels = max(1, min(50, int(args.get("levels") or 10)))
        spread_pct = None
        if book.spread is not None and book.best_ask:
            spread_pct = float(book.spread / book.best_ask)
        return {
            "symbol": symbol,
            "best_bid": float(book.best_bid) if book.best_bid is not None else None,
            "best_ask": float(book.best_ask) if book.best_ask is not None else None,
            "mid": float(book.mid) if book.mid is not None else None,
            "spread_pct": spread_pct,
            "imbalance": book.imbalance(levels),
            "bids": [
                {"price": float(level.price), "size": float(level.size)}
                for level in book.bids[:levels]
            ],
            "asks": [
                {"price": float(level.price), "size": float(level.size)}
                for level in book.asks[:levels]
            ],
        }

    def _tool_candles(self, symbol: str, args: dict[str, Any]) -> dict[str, Any]:
        """Return the most recent candles of ``symbol``."""
        limit = max(1, min(200, int(args.get("limit") or 20)))
        try:
            candles = list(self._candles_for(symbol))
        except Exception as exc:  # noqa: BLE001 - tools must never raise
            return {"error": str(exc)}
        return {"symbol": symbol, "candles": candles[-limit:]}

    def _tool_position(self, symbol: str) -> dict[str, Any]:
        """Return the open position of ``symbol``."""
        position = self.portfolio.positions.get(symbol)
        if position is None:
            return {"symbol": symbol, "position": None}
        return {
            "symbol": symbol,
            "size": float(position.size),
            "avg_price": float(position.avg_price),
            "last_mark": float(position.last_mark) if position.last_mark else None,
            "unrealized_pnl": float(position.unrealized_pnl),
        }

    def _tool_portfolio(self) -> dict[str, Any]:
        """Return the account equity, cash and open exposure."""
        return {
            "equity": float(self.portfolio.equity),
            "cash": float(self.portfolio.cash),
            "exposure": float(self.portfolio.market_value),
            "positions": {
                token_id: {
                    "size": float(position.size),
                    "avg_price": float(position.avg_price),
                }
                for token_id, position in self.portfolio.positions.items()
            },
        }

    def _tool_recent_decisions(
        self, symbol: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Return the most recent proposals recorded in this session."""
        limit = max(1, min(50, int(args.get("limit") or 10)))
        items = [item for item in self._recent_decisions if item.get("symbol") == symbol]
        return {"symbol": symbol, "decisions": items[-limit:]}

    def _tool_news(self, symbol: str, args: dict[str, Any]) -> dict[str, Any]:
        """Return the recent news items relevant to ``symbol``."""
        limit = max(1, min(50, int(args.get("limit") or 10)))
        return {"symbol": symbol, "news": self._news_for(symbol)[:limit]}

    # -- trading loop -------------------------------------------------------
    def step(self) -> list[ExecutionResult]:
        """Run one trading iteration over the currently cached books."""
        results: list[ExecutionResult] = []
        if self.collector is None:
            return results

        if self._kill_switch_engaged:
            return results

        # Collect the fills of orders that are still resting.  This never
        # blocks: it is a single non-blocking read per open order.
        try:
            self.engine.poll_open_fills()
        except Exception as exc:  # noqa: BLE001 - polling must never break the loop
            logger.warning("could not poll resting orders: %s", exc)

        books = self.collector.latest_all()
        for symbol, book in books.items():
            try:
                self.collector.require_fresh(symbol)
            except GrokBotError as exc:
                self.monitor.record_error("stale_data", str(exc))
                continue

            snapshot = self.snapshot_builder.build(symbol, book, self.portfolio)
            # The model can only propose an adjustment to the protective levels
            # if it knows what they currently are.
            snapshot.protective = dict(self._protective.get(symbol, {}))
            if not self._should_evaluate(symbol, snapshot):
                continue

            outcome = self._decide(symbol, snapshot)
            self._audit_decision(outcome, snapshot)
            signal = outcome.signal
            if signal is None:
                continue

            if signal.action is Action.ADJUST_SL_TP:
                # An adjustment is not an order: it re-prices the protective
                # levels of an open position and never reaches the exchange.
                self._apply_protective_adjustment(symbol, signal, book)
                continue

            if not signal.is_actionable:
                continue

            result = self.engine.execute(signal, book=book)
            results.append(result)
            self._audit_execution(outcome, result)
            if result.ok:
                self._remember_protective_levels(symbol, signal)
                logger.info("executed: %s", signal.describe())
            elif result.rule == "order_resting":
                # The order was accepted and is waiting for fills; they are
                # collected on a later cycle.  This is not a risk block.
                logger.info("order resting for %s: %s", symbol, result.reason)
                self._notify(
                    "order",
                    f"order for {symbol} accepted, awaiting fills",
                    severity="info",
                    fields={"symbol": symbol, "rule": result.rule},
                )
            else:
                logger.info("not executed (%s): %s", result.rule, result.reason)
                self._notify(
                    "risk_block",
                    f"order for {symbol} blocked ({result.rule})",
                    severity="warning",
                    fields={"rule": result.rule, "reason": result.reason},
                )

        results.extend(self._protective_exits(books))
        self._mark_positions()
        return results

    def _should_evaluate(self, symbol: str, snapshot: MarketSnapshot) -> bool:
        """Ask the trigger gate whether the model may think about ``symbol``."""
        cooldown_until = self._cooldown_until.get(symbol, 0.0)
        if cooldown_until > time.monotonic():
            logger.info(
                "symbol %s is in cooldown for %.0fs more", symbol, cooldown_until - time.monotonic()
            )
            return False
        price = float(snapshot.price) if snapshot.price is not None else None
        atr = snapshot.indicators.get("atr_14")
        position = self.portfolio.positions.get(symbol)
        pnl_pct = 0.0
        if position is not None and position.size != 0 and position.avg_price > 0:
            mark = float(position.last_mark or snapshot.price or 0)
            pnl_pct = (mark - float(position.avg_price)) / float(position.avg_price)
        verdict = self.gate.should_evaluate(
            symbol,
            price=price,
            atr=atr,
            news_keys=self._news_keys(snapshot),
            pnl_pct=pnl_pct,
        )
        self.gate.note_price(symbol, price)
        if verdict.triggered:
            logger.info("trigger for %s: %s (%s)", symbol, verdict.reason, verdict.family)
            return True
        return False

    def _decide(self, symbol: str, snapshot: MarketSnapshot) -> DecisionOutcome:
        """Run one decision cycle for ``symbol``."""
        # The news the model is about to see is marked as seen here, so the
        # same article does not trigger the news family again while it stays
        # inside the lookback window.
        self.gate.mark_evaluated(symbol, news_keys=self._news_keys(snapshot))
        if self.decision_engine is None:
            outcome = DecisionOutcome(
                symbol=symbol,
                degraded=True,
                error="the Grok decision engine is disabled",
            )
            return outcome
        return self.decision_engine.decide(symbol, snapshot, self.portfolio)

    def _start_cooldown(self, symbol: str) -> None:
        """Block new proposals for ``symbol`` for the configured cooldown."""
        cooldown = float(self.settings.risk.cooldown_after_stop_s)
        if cooldown <= 0:
            return
        self._cooldown_until[symbol] = time.monotonic() + cooldown
        logger.info("cooldown for %s set to %.0fs", symbol, cooldown)

    def _protective_exits(self, books: dict[str, OrderBook]) -> list[ExecutionResult]:
        """Close positions that hit a protective level.

        Two independent protections are applied:

        * the model's stop loss / take profit, remembered in ``self._protective``;
        * the portfolio-level ``risk.stop_loss_pct`` rule, which closes any
          position whose unrealised loss exceeds a fraction of the equity.
        """
        results: list[ExecutionResult] = []
        marks = {
            symbol: book.mid for symbol, book in books.items() if book.mid is not None
        }
        portfolio_stops = {
            signal.token_id: signal for signal in self.risk.stop_loss_signals(marks)
        }

        for symbol in list(self.portfolio.positions):
            position = self.portfolio.positions.get(symbol)
            if position is None or position.size == 0:
                self._protective.pop(symbol, None)
                continue
            book = books.get(symbol)
            if book is None or book.mid is None:
                continue
            mark = book.mid
            levels = self._protective.get(symbol, {})
            stop = levels.get("stop_loss")
            target = levels.get("take_profit")
            reason = ""
            strategy = "protective"
            stopped = False
            if stop and ((position.size > 0 and mark <= Decimal(str(stop)))
                         or (position.size < 0 and mark >= Decimal(str(stop)))):
                reason = f"stop loss hit at {mark} (level {stop})"
                stopped = True
            elif target and ((position.size > 0 and mark >= Decimal(str(target)))
                             or (position.size < 0 and mark <= Decimal(str(target)))):
                reason = f"take profit hit at {mark} (level {target})"
            elif symbol in portfolio_stops:
                reason = portfolio_stops[symbol].reason
                strategy = "risk_stop"
                stopped = True
            if not reason:
                continue
            # A protective exit must *cross* the spread: selling a long at the
            # mid price would rest above the best bid and never fill.
            exit_price = book.best_bid if position.size > 0 else book.best_ask
            if exit_price is None:
                exit_price = mark
            signal = Signal(
                action=Action.CLOSE,
                token_id=symbol,
                price=exit_price,
                reason=reason,
                strategy=strategy,
            )
            result = self.engine.execute(signal, book=book)
            results.append(result)
            self._audit_protective_exit(result, reason, strategy)
            self._after_protective_exit(symbol, result, reason, stopped)

        # Drop protective levels of symbols that are no longer held.
        for symbol in list(self._protective):
            position = self.portfolio.positions.get(symbol)
            if position is None or position.size == 0:
                self._protective.pop(symbol, None)
        return results

    def _audit_protective_exit(
        self, result: ExecutionResult, reason: str, strategy: str
    ) -> None:
        """Record a protective exit in the order log.

        A protective exit is *not* a model decision, so it has no
        ``decision_id``.  It is written to the order log nevertheless: without
        it a stop loss is invisible in the audit, the dashboard cannot draw
        the exit point and the position it reconstructs from the orders keeps
        a lot that was closed long ago.

        The ``strategy`` column tells who closed the position (``protective``
        for a stop loss / take profit, ``risk_stop`` for the portfolio level
        stop) and ``reason`` says which level was hit.  A blocked attempt is
        recorded as well (with the rule that stopped it), so the audit shows
        that the exit was *tried* and refused.

        The risk verdict of the exit is **not** written to ``risk_evaluations``:
        that table is keyed by the decision id, and a protective exit has none.
        The verdict lives in the order row itself.
        """
        order = result.order
        if order is None:
            # The order was never built (the risk layer refused it before the
            # order existed): there is no order to record.
            return
        filled = float(result.filled_size)
        if result.ack is not None:
            status = result.ack.status.value
        elif not result.ok:
            status = "BLOCKED"
        else:
            status = "FILLED" if filled > 0 else "UNKNOWN"
        detail = reason
        if not result.ok:
            detail = f"{reason}; blocked ({result.rule or 'unknown'}): {result.reason}"
        try:
            self.audit.log_order(
                OrderRecord(
                    client_order_id=order.client_order_id,
                    exchange_order_id=result.ack.exchange_order_id if result.ack else "",
                    symbol=order.token_id,
                    side=order.side.value,
                    order_type=order.order_type.value,
                    qty=float(order.size),
                    price=float(order.price),
                    status=status,
                    filled_qty=filled,
                    avg_fill_price=float(result.ack.avg_price) if result.ack else 0.0,
                    decision_id="",
                    strategy=strategy,
                    reason=detail,
                )
            )
        except Exception as exc:  # noqa: BLE001 - auditing must not break the loop
            logger.warning("could not audit protective exit: %s", exc)

    def _after_protective_exit(
        self, symbol: str, result: ExecutionResult, reason: str, stopped: bool
    ) -> None:
        """Clean up after a protective exit.

        The protective level is only removed when the close actually
        succeeded.  When the close was blocked (for instance by the daily-loss
        circuit breaker) the level is kept, so the exit is retried on the next
        cycle instead of leaving the position unprotected.
        """
        if not result.ok:
            self._notify(
                "protective_exit_failed",
                f"protective exit for {symbol} failed: {result.reason or result.rule}",
                severity="critical",
                fields={"symbol": symbol, "rule": result.rule, "reason": result.reason},
            )
            logger.error(
                "protective exit for %s failed (%s): %s - keeping the protective level",
                symbol,
                result.rule,
                result.reason,
            )
            return
        self._protective.pop(symbol, None)
        if stopped:
            self._start_cooldown(symbol)
        self._notify(
            "risk_block",
            f"protective exit for {symbol}: {reason}",
            severity="warning",
            fields={"symbol": symbol, "rule": "protective_exit"},
        )
        logger.warning("protective exit for %s: %s", symbol, reason)

    def _remember_protective_levels(self, symbol: str, signal: Any) -> None:
        """Store the stop-loss / take-profit levels of a fresh position."""
        stop = signal.metadata.get("stop_loss")
        target = signal.metadata.get("take_profit")
        if stop is None and target is None:
            self._protective.pop(symbol, None)
            return
        levels: dict[str, float] = {}
        if stop is not None:
            levels["stop_loss"] = float(stop)
        if target is not None:
            levels["take_profit"] = float(target)
        self._protective[symbol] = levels

    def _apply_protective_adjustment(
        self, symbol: str, signal: Any, book: OrderBook | None = None
    ) -> None:
        """Apply an ``ADJUST_SL_TP`` proposal to the protective levels.

        The proposal was already screened (an open position, the correct side
        of the price and a tightening of the existing protection), so this only
        re-prices the levels: a level the proposal does not mention
        (``null``) stays as it is.  It never places an order.
        """
        position = self.portfolio.positions.get(symbol)
        if position is None or position.size == 0:
            logger.warning("adjustment for %s ignored: the position is closed", symbol)
            return

        price = book.mid if book is not None else None
        if price is None:
            price = signal.price
        if price is None:
            logger.warning("adjustment for %s ignored: no price is available", symbol)
            return

        proposed_stop = signal.metadata.get("stop_loss")
        proposed_target = signal.metadata.get("take_profit")
        long = position.size > 0
        if proposed_stop is not None:
            stop = Decimal(str(proposed_stop))
            if (long and stop >= price) or (not long and stop <= price):
                logger.warning(
                    "adjustment for %s ignored: stop loss %s is on the wrong side of %s",
                    symbol,
                    proposed_stop,
                    price,
                )
                return
        if proposed_target is not None:
            target = Decimal(str(proposed_target))
            if (long and target <= price) or (not long and target >= price):
                logger.warning(
                    "adjustment for %s ignored: take profit %s is on the wrong side of %s",
                    symbol,
                    proposed_target,
                    price,
                )
                return

        current = dict(self._protective.get(symbol, {}))
        levels = dict(current)
        if proposed_stop is not None:
            levels["stop_loss"] = float(proposed_stop)
        if proposed_target is not None:
            levels["take_profit"] = float(proposed_target)
        self._protective[symbol] = levels

        logger.info(
            "adjusted protective levels for %s: stop_loss %s -> %s, take_profit %s -> %s",
            symbol,
            current.get("stop_loss"),
            levels.get("stop_loss"),
            current.get("take_profit"),
            levels.get("take_profit"),
        )
        self._log_event(
            "protective_adjustment",
            f"protective levels adjusted for {symbol}",
            {"symbol": symbol, "previous": current, "current": levels},
        )
        self._notify(
            "decision",
            f"protective levels adjusted for {symbol}: stop {levels.get('stop_loss')}, "
            f"target {levels.get('take_profit')}",
            severity="info",
            fields={
                "symbol": symbol,
                "stop_loss": levels.get("stop_loss"),
                "take_profit": levels.get("take_profit"),
            },
        )

    def _mark_positions(self) -> None:
        """Mark the open positions to the current mid price."""
        if self.collector is None:
            return
        for symbol, position in self.portfolio.positions.items():
            book = self.collector.latest(symbol)
            if book is not None and book.mid is not None:
                position.last_mark = book.mid

    # -- audit & alerting ---------------------------------------------------
    def _audit_decision(self, outcome: DecisionOutcome, snapshot: MarketSnapshot) -> None:
        """Record a decision in the audit store."""
        self._decisions += 1
        if outcome.degraded:
            self._degraded += 1
            # A degraded decision is a system error, not just a HOLD: it must
            # be visible in the error window and raise an operator alert once
            # the threshold is reached.
            self.monitor.record_error(
                "grok_degraded",
                outcome.error or "the model did not return a usable proposal",
                symbol=outcome.symbol,
            )
        decision = outcome.decision
        self._remember_decision(outcome)
        # A model call that outlived the decision timeout may already have
        # reported its tokens (and a more precise reason): use them instead of
        # the zero counters of the timed-out round.
        late = self._late_usage.pop(outcome.decision_id, None)
        prompt_tokens = max(outcome.prompt_tokens, late[0] if late else 0)
        completion_tokens = max(outcome.completion_tokens, late[1] if late else 0)
        error = merge_reason(outcome.error, late[2] if late else "")
        try:
            self.audit.log_decision(
                AIDecisionLog(
                    decision_id=outcome.decision_id,
                    timestamp=time.time(),
                    symbol=outcome.symbol,
                    model_name=self.settings.grok.model,
                    prompt_version="v1",
                    input_summary=context_summary(snapshot.to_context()),
                    raw_response=json.dumps(decision.to_dict(), default=str) if decision else "",
                    action=decision.action.value if decision else "DEGRADED",
                    latency_s=outcome.latency_s,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    trace_id=outcome.decision_id,
                    error=error,
                )
            )
            # The conversation itself is recorded verbatim, so the operator can
            # read what the model was asked and what it answered.
            conversation = outcome.conversation or outcome.prompt_messages
            if conversation:
                self.audit.log_model_messages(outcome.decision_id, conversation, time.time())
        except Exception as exc:  # noqa: BLE001 - auditing must not break the loop
            logger.warning("could not audit decision: %s", exc)
        self._check_token_budget()

    def _record_late_usage(
        self,
        decision_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        error: str = "",
    ) -> None:
        """Record the result of a model call that outlived the decision timeout.

        The call keeps running after the decision layer gave up: it may still
        spend tokens and it may still fail with a more precise reason than
        "timeout".  Both are written back to the recorded decision, so the
        token totals do not under-report the round and the operator sees why
        the round actually failed.
        """
        usage = (
            int(prompt_tokens or 0),
            int(completion_tokens or 0),
            str(error or ""),
        )
        self._late_usage[decision_id] = usage
        # The pending map is bounded: a decision that is never written (the
        # loop died between the call and the audit) must not pile up.
        while len(self._late_usage) > 50:
            self._late_usage.pop(next(iter(self._late_usage)))
        try:
            updated = self.audit.update_decision_usage(
                decision_id, usage[0], usage[1], usage[2]
            )
        except Exception as exc:  # noqa: BLE001 - bookkeeping must not break the loop
            logger.warning("could not record the late model usage: %s", exc)
            return
        if updated:
            # The decision was written already, the correction is in place.
            self._late_usage.pop(decision_id, None)

    def _check_token_budget(self) -> None:
        """Warn when the daily token budget runs low.

        The decision engine degrades as soon as the budget is exhausted, so
        the operator is warned while there is still time to react (raise the
        budget or lower the trigger rate).  The warning is sent once.
        """
        if self.grok is None:
            return
        budget = int(self.settings.grok.daily_token_budget or 0)
        if budget <= 0:
            return
        used = int(self.grok.stats.get("total_tokens", 0))
        remaining = budget - used
        if remaining <= 0:
            if not self._budget_exhausted_reported:
                self._budget_exhausted_reported = True
                logger.error(
                    "the daily token budget is exhausted (%d/%d tokens): "
                    "further decisions will degrade",
                    used,
                    budget,
                )
                self._notify(
                    "budget",
                    "the daily token budget is exhausted; further decisions will degrade",
                    severity="critical",
                    fields={"tokens_used": used, "budget": budget},
                )
            return
        if remaining <= budget * BUDGET_WARN_RATIO and not self._budget_warned:
            self._budget_warned = True
            logger.warning(
                "the daily token budget is running low (%d/%d tokens left)",
                remaining,
                budget,
            )
            self._notify(
                "budget",
                f"the daily token budget is running low ({remaining} of {budget} tokens left)",
                severity="warning",
                fields={"tokens_remaining": remaining, "budget": budget},
            )

    def _remember_decision(self, outcome: DecisionOutcome) -> None:
        """Keep the latest proposals so the model can look back at them."""
        decision = outcome.decision
        signal = outcome.signal
        self._recent_decisions.append(
            {
                "symbol": outcome.symbol,
                "timestamp": time.time(),
                "action": decision.action.value if decision else "DEGRADED",
                "confidence": decision.confidence if decision else 0.0,
                "position_percent": decision.position_percent if decision else 0.0,
                "stop_loss": decision.stop_loss if decision else None,
                "take_profit": decision.take_profit if decision else None,
                "rationale": (decision.rationale if decision else "")[:400],
                "executed": bool(signal is not None and signal.is_actionable),
                "rejected_reason": outcome.rejected_reason,
                "degraded": outcome.degraded,
            }
        )

    def _audit_execution(self, outcome: DecisionOutcome, result: ExecutionResult) -> None:
        """Record the risk verdict and the order of an execution attempt."""
        order = result.order
        symbol = order.token_id if order else outcome.symbol
        try:
            self.audit.log_risk(
                RiskEvaluation(
                    decision_id=outcome.decision_id,
                    passed=bool(result.ok),
                    rejected_reasons=[] if result.ok else [result.rule or result.reason],
                    approved_qty=float(order.size) if order else 0.0,
                    approved_leverage=self.settings.risk.max_leverage,
                )
            )
            if order is not None:
                signal = outcome.signal
                self.audit.log_order(
                    OrderRecord(
                        client_order_id=order.client_order_id,
                        exchange_order_id=result.ack.exchange_order_id if result.ack else "",
                        symbol=symbol,
                        side=order.side.value,
                        order_type=order.order_type.value,
                        qty=float(order.size),
                        price=float(order.price),
                        status=result.ack.status.value if result.ack else "UNKNOWN",
                        filled_qty=float(result.filled_size),
                        avg_fill_price=float(result.ack.avg_price) if result.ack else 0.0,
                        decision_id=outcome.decision_id,
                        # The order came from the model, so the strategy is the
                        # one of the signal (``grok``).
                        strategy=str(getattr(signal, "strategy", "") or "grok"),
                        reason=str(getattr(signal, "reason", "") or ""),
                    )
                )
        except Exception as exc:  # noqa: BLE001 - auditing must not break the loop
            logger.warning("could not audit execution: %s", exc)

        if result.ok and result.fills:
            self._notify(
                "fill",
                f"{result.fills[0].side.value} {symbol} filled {result.filled_size}",
                fields={"symbol": symbol, "size": float(result.filled_size)},
            )

    def _notify(
        self,
        kind: str,
        message: str,
        *,
        severity: str = "info",
        fields: dict[str, Any] | None = None,
        title: str = "",
    ) -> None:
        """Send an operator alert (never raises)."""
        try:
            self.notifier.notify(kind, message, title=title or "grokbot", severity=severity, fields=fields)
        except Exception as exc:  # noqa: BLE001 - alerting must never break the loop
            logger.warning("alert delivery failed: %s", exc)

    def _log_event(self, kind: str, message: str, context: dict[str, Any] | None = None) -> None:
        """Record a system event in the audit store."""
        try:
            self.audit.log_event(
                SystemEvent(
                    event_id=f"{kind}-{time.time_ns()}",
                    timestamp=time.time(),
                    kind=kind,
                    message=message,
                    context=dict(context or {}),
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not audit system event: %s", exc)

    # -- kill switch --------------------------------------------------------
    def _check_kill_switch(self) -> bool:
        """Return ``True`` when the operator has engaged the kill switch."""
        state = read_kill_switch(self.settings.monitoring.kill_switch_path)
        if state.engaged and not self._kill_switch_engaged:
            self._kill_switch_engaged = True
            try:
                cancelled = self.engine.cancel_all_open()
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not cancel open orders: %s", exc)
                cancelled = 0
            logger.error("kill switch engaged (%s) - %d order(s) cancelled", state.reason, cancelled)
            self._log_event("kill_switch", state.reason or "kill switch engaged")
            self._notify(
                "kill_switch",
                f"kill switch engaged: {state.reason or 'no reason given'}",
                severity="critical",
            )
        elif not state.engaged and self._kill_switch_engaged:
            self._kill_switch_engaged = False
            logger.warning("kill switch released")
        return state.engaged

    # -- main loop ----------------------------------------------------------
    def _maybe_reset_budget(self) -> None:
        """Reset the LLM token budget when the trading day changes.

        Without this the daily cap would be consumed once and the model would
        stay degraded for the rest of the process lifetime.
        """
        today = datetime.now(timezone.utc).date()
        if today == self._budget_day:
            return
        self._budget_day = today
        # The alert flags belong to a trading day as well: without this reset
        # the "budget running low" warning and the "budget exhausted" alert
        # would fire on the first day only and stay silent on every later day.
        self._budget_warned = False
        self._budget_exhausted_reported = False
        if self.grok is None:
            return
        try:
            self.grok.reset_daily_budget()
        except Exception as exc:  # noqa: BLE001 - a failed reset must not kill the loop
            logger.warning("could not reset the daily token budget: %s", exc)
            return
        logger.info("daily token budget reset for %s", today)

    def run(self, duration_s: float | None = None, max_iterations: int | None = None) -> AppStatus:
        """Run the trading loop until the duration/iteration budget is used up."""
        symbols = [symbol.upper() for symbol in self.settings.symbols]
        if not symbols:
            raise GrokBotError("no symbols to trade: set 'symbols' in the configuration")
        collector = self.setup_collector(symbols)
        context_filter.set_context(mode=self.settings.mode, symbols=len(symbols))
        self._log_event(
            "startup",
            f"{self.settings.mode} trading started",
            {"symbols": symbols, "strategy": self.settings.strategy.name},
        )
        self._notify(
            "decision",
            f"grokbot started in {self.settings.mode} mode for {', '.join(symbols)}",
            fields={"mode": self.settings.mode, "symbols": symbols},
        )
        logger.info(
            "starting %s trading: %d symbol(s), model=%s, bankroll=%.2f",
            self.settings.mode,
            len(symbols),
            self.settings.grok.model if self.settings.grok.enabled else "disabled",
            self.settings.risk.bankroll,
        )
        deadline = time.time() + duration_s if duration_s else None
        iterations = 0
        if self.settings.web.enabled:
            try:
                self.start_web()
            except Exception as exc:  # noqa: BLE001 - the bot must run without the dashboard
                logger.warning("could not start the web dashboard: %s", exc)
        try:
            while not self._stop.is_set():
                if deadline is not None and time.time() >= deadline:
                    break
                if max_iterations is not None and iterations >= max_iterations:
                    break
                self._maybe_reset_budget()
                if self._check_kill_switch():
                    self._stop.wait(self.settings.market_data.poll_interval_s)
                    iterations += 1
                    continue
                try:
                    collector.poll_once()
                except GrokBotError as exc:
                    self._last_error = str(exc)
                    self.monitor.record_error("market_data", str(exc))
                    self._stop.wait(self.settings.market_data.poll_interval_s)
                    iterations += 1
                    continue
                try:
                    self.step()
                    self.monitor.record_success()
                except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the bot
                    self._last_error = str(exc)
                    self.monitor.record_error("trading_cycle", str(exc))
                    logger.exception("error during trading cycle")
                iterations += 1
                self._heartbeat()
                self._stop.wait(self.settings.market_data.poll_interval_s)
        except KeyboardInterrupt:
            logger.warning("interrupted - shutting down")
        finally:
            self.shutdown()
        return self.status()

    def _heartbeat(self) -> None:
        """Log a periodic status line."""
        interval = self.settings.monitoring.heartbeat_interval_s
        now = time.time()
        if interval <= 0 or (now - self._last_heartbeat) < interval:
            return
        self._last_heartbeat = now
        status = self.status()
        logger.info(
            "heartbeat: equity=%.2f cash=%.2f positions=%d decisions=%d (degraded %d) "
            "orders=%d blocked=%d",
            status.equity,
            status.cash,
            status.positions,
            status.decisions,
            status.degraded_decisions,
            status.orders_submitted,
            status.orders_blocked,
        )

    # -- web dashboard ------------------------------------------------------
    def start_web(self) -> str:
        """Start the local web dashboard and return its URL.

        The dashboard is optional (``web.enabled``) and read-only.  It runs in
        its own thread and reads the *live* portfolio of this process, so the
        positions it shows are the real ones and not a reconstruction.
        """
        if self._web is not None:
            return self._web.url
        web = self.settings.web
        dashboard = WebDashboard(
            AppDashboardState(self, candle_ttl_s=web.cache_ttl_s),
            host=web.host,
            port=web.port,
            refresh_interval_s=web.refresh_interval_s,
            candle_interval=web.candle_interval or self.settings.market_data.kline_interval,
            candle_limit=web.candle_limit,
            max_decisions=web.max_decisions,
        )
        dashboard.start()
        self._web = dashboard
        logger.info("web dashboard available at %s", dashboard.url)
        return dashboard.url

    def stop_web(self) -> None:
        """Stop the web dashboard (never raises)."""
        dashboard, self._web = self._web, None
        if dashboard is None:
            return
        try:
            dashboard.stop()
        except Exception:  # noqa: BLE001 - shutdown must not raise
            logger.exception("error while stopping the web dashboard")

    @property
    def web_url(self) -> str:
        """The URL of the running dashboard (empty when it is not running)."""
        return self._web.url if self._web is not None else ""

    def shutdown(self) -> None:
        """Cancel open orders and release resources."""
        # The dashboard reads the audit store, so it has to be stopped *before*
        # the store is closed - otherwise a request that arrives during the
        # shutdown works on a closed database.
        self.stop_web()
        try:
            cancelled = self.engine.cancel_all_open()
            if cancelled:
                logger.info("cancelled %d open order(s) on shutdown", cancelled)
        except Exception:  # noqa: BLE001 - shutdown must not raise
            logger.exception("error while cancelling open orders")
        self._log_event("shutdown", "trading loop stopped")
        if self.recorder is not None:
            self.recorder.close()
        try:
            self.audit.close()
        except Exception:  # noqa: BLE001
            logger.exception("error while closing the audit store")
        self.session.close()
        for session in self._owned_sessions:
            try:
                session.close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                logger.exception("error while closing an auxiliary session")

    def stop(self) -> None:
        """Ask the trading loop to stop."""
        self._stop.set()

    # -- status -------------------------------------------------------------
    def status(self) -> AppStatus:
        """Return a snapshot of the running system."""
        tokens = 0
        if self.grok is not None:
            tokens = int(self.grok.stats.get("total_tokens", 0))
        budget = int(self.settings.grok.daily_token_budget or 0)
        remaining = max(0, budget - tokens) if budget > 0 else 0
        return AppStatus(
            mode=self.settings.mode,
            symbols=list(self.settings.symbols),
            equity=float(self.portfolio.equity),
            cash=float(self.portfolio.cash),
            positions=len(self.portfolio.positions),
            orders_submitted=self.engine.stats["submitted"],
            orders_blocked=self.engine.stats["blocked"],
            risk_blocks=len(self.risk.blocks),
            open_orders=len(self.guards.open_orders),
            decisions=self._decisions,
            degraded_decisions=self._degraded,
            llm_tokens=tokens,
            llm_token_budget=budget,
            llm_tokens_remaining=remaining,
            intel_enabled=bool(self.settings.intel.enabled and self.settings.intel.feeds),
            intel_feeds=len(self.settings.intel.feeds or []),
            kill_switch=self._kill_switch_engaged,
            uptime_s=time.time() - self._started_at,
            last_error=self._last_error,
        )


def build_app(settings: Settings, **kwargs: Any) -> TradingApp:
    """Create and configure a :class:`TradingApp`."""
    configure_logging(
        level=settings.monitoring.log_level,
        log_file=settings.monitoring.log_file,
        json_logs=settings.monitoring.json_logs,
    )
    return TradingApp(settings, **kwargs)


def doctor(settings: Settings, *, check_network: bool = True) -> dict[str, Any]:
    """Check the environment and report problems (used by ``grokbot doctor``)."""
    report: dict[str, Any] = {"checks": [], "ok": True, "warnings": []}

    def add(name: str, ok: bool, detail: str, *, critical: bool = True) -> None:
        report["checks"].append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            if critical:
                report["ok"] = False
            else:
                # A non-critical problem is reported but must not fail the
                # whole environment check: one unreachable news feed does not
                # make the exchange, the model or the risk gateway unusable.
                report["warnings"].append(name)

    add("config", True, f"mode={settings.mode}, bankroll={settings.risk.bankroll}")
    try:
        settings.risk.validate()
        add("risk-limits", True, f"max_exposure={settings.risk.max_total_exposure}")
    except GrokBotError as exc:
        add("risk-limits", False, str(exc))

    add(
        "symbols",
        bool(settings.symbols),
        ", ".join(settings.symbols) if settings.symbols else "no symbols configured",
    )

    # The configured order floors are reported explicitly: an order that is
    # blocked because it is smaller than the floor must be traceable to the
    # configuration (and to the exchange filters below).
    add(
        "size-limits",
        True,
        f"min_order_size={settings.risk.min_order_size} (base asset), "
        f"size_quantum={settings.risk.size_quantum}, "
        f"min_order_notional={settings.risk.min_order_notional} (quote asset, 0 = off)",
    )

    budget = int(settings.grok.daily_token_budget or 0)
    add(
        "token-budget",
        True,
        f"{budget} tokens/day" if budget > 0 else "unlimited (daily_token_budget = 0)",
    )

    feeds = list(settings.intel.feeds or [])
    if settings.intel.enabled and feeds:
        add("intel", True, f"{len(feeds)} feed(s): news and sentiment are enabled")
    elif settings.intel.enabled:
        add(
            "intel",
            True,
            "enabled but no feeds configured: the model still sees no news "
            "and no sentiment (add intel.feeds to change this)",
        )
    else:
        add(
            "intel",
            True,
            "disabled: the model sees no news and no sentiment (intel.enabled = false)",
        )

    # The route of the feeds decides whether they can be fetched at all: a
    # "socks5://" proxy resolves the host name with the *local* resolver, so a
    # filtered or poisoned local DNS silently breaks every feed while the very
    # same site opens fine in a browser that resolves remotely.
    if settings.intel.enabled and feeds:
        route = news_route(settings)
        if uses_local_dns(route):
            add(
                "intel-route",
                False,
                "the feed route resolves host names locally (socks5://). Use "
                "socks5h:// so the proxy resolves them - a poisoned local DNS "
                "breaks every feed.",
                critical=False,
            )
        else:
            add(
                "intel-route",
                True,
                f"feed route: {redact_url(route) if route else 'direct'}",
            )

    if settings.grok.enabled:
        import os

        key = (os.environ.get(settings.grok.api_key_env) or "").strip()
        add(
            "grok-api-key",
            bool(key),
            f"environment variable '{settings.grok.api_key_env}' "
            + ("is set" if key else "is not set"),
        )
        add("grok-model", bool(settings.grok.model), f"model={settings.grok.model}")
    else:
        add("grok-api-key", True, "the Grok decision engine is disabled")

    # The connectivity probe must use the same transport as the trading loop,
    # otherwise the check bypasses a configured proxy and reports a false
    # "unreachable" for every proxied deployment.
    session: ResilientSession | None = None
    if check_network:
        session = ResilientSession(
            timeout_s=settings.network.request_timeout_s,
            max_retries=1,
            rate_limit_per_s=settings.network.rate_limit_per_s,
            proxy=resolve_proxy(settings.network.proxy),
        )
    client = BinanceClient(settings.network.exchange_host, session)
    if settings.is_live:
        add(
            "binance-credentials",
            client.has_credentials(),
            "BINANCE_API_KEY / BINANCE_API_SECRET are set"
            if client.has_credentials()
            else "missing BINANCE_API_KEY / BINANCE_API_SECRET",
        )

    # Probe every configured feed with the transport the trading loop uses for
    # the news, so a blocked or rate-limited source is visible here instead of
    # silently shrinking the model's context.
    if check_network and settings.intel.enabled and feeds:
        # The probe uses the very same transport as the trading loop: its own
        # route (``intel.proxy``), the intel timeout and a single attempt.
        news_session = build_news_session(settings)
        try:
            for index, url in enumerate(feeds):
                name = _feed_name(url, index)
                try:
                    response = news_session.get(url)
                    # The probe must use the *production* parser: a site that
                    # answers 200 with a challenge page (Cloudflare, a bot
                    # check) is reachable but useless, and reporting it as a
                    # healthy feed would hide an empty model context.
                    items = parse_rss(
                        response.text, source=name, symbols=list(settings.symbols)
                    )
                    if items:
                        add(
                            f"feed-{name}",
                            True,
                            f"HTTP {response.status_code}, {len(response.text)} bytes, "
                            f"{len(items)} item(s)",
                        )
                    else:
                        add(
                            f"feed-{name}",
                            False,
                            f"HTTP {response.status_code}, {len(response.text)} bytes, "
                            "but no parsable item (challenge page or empty feed)",
                            critical=False,
                        )
                except Exception as exc:  # noqa: BLE001 - a broken feed must not break doctor
                    add(
                        f"feed-{name}",
                        False,
                        f"{type(exc).__name__}: {str(exc)[:160]}",
                        critical=False,
                    )
        finally:
            news_session.close()

    state = read_kill_switch(settings.monitoring.kill_switch_path)
    add(
        "kill-switch",
        not state.engaged,
        "engaged" if state.engaged else "released",
    )

    if check_network:
        try:
            try:
                symbol = settings.symbols[0] if settings.symbols else "BTCUSDT"
                price = client.get_ticker_price(symbol)
                add("binance-api", True, f"reachable, {symbol} = {price}")
            except Exception as exc:  # noqa: BLE001 - doctor reports, never raises
                add("binance-api", False, f"unreachable: {exc}")
            for symbol in settings.symbols:
                try:
                    filters = client.symbol_filters(symbol)
                except Exception as exc:  # noqa: BLE001 - doctor reports, never raises
                    add(f"filters-{symbol}", False, f"could not read the exchange filters: {exc}")
                    continue
                add(
                    f"filters-{symbol}",
                    True,
                    f"tick={filters.get('tick_size')}, step={filters.get('step_size')}, "
                    f"min_qty={filters.get('min_qty')}, min_notional={filters.get('min_notional')}",
                )
        finally:
            if session is not None:
                session.close()
    return report


__all__ = ["TradingApp", "AppStatus", "build_app", "build_news_aggregator", "doctor"]
