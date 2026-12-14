"""Command-line interface.

Commands
--------
``doctor``        check the environment, credentials and connectivity
``symbols``       list the trading symbols configured on the exchange
``book``          print the order book of a symbol
``decide``        ask Grok for one proposal and show the screened result
``simulate``      run a reproducible simulation over synthetic market data
``backtest``      replay recorded market data with a deterministic strategy
``replay``        replay *recorded model decisions* through the risk chain
``paper``         paper-trade against live market data
``live``          live trade (requires credentials and an explicit confirmation)
``web``           serve the local web dashboard (read-only) from the audit database
``alerts-test``   send a test alert through the configured channels
``kill-switch``   engage / release / show the kill switch

``paper``, ``live`` and ``web`` accept ``--new``: the recorded decisions,
conversations and orders are archived and the new run starts with an empty
history.
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from .config import Settings
from .errors import GrokBotError
from .logging_setup import configure_logging, get_logger
from .simulation.backtest import BacktestEngine
from .simulation.synthetic import SCENARIOS, SyntheticConfig, SyntheticMarketGenerator, scenario_config
from .strategy.strategies import create_strategy

logger = get_logger("cli")


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _settings(args: argparse.Namespace) -> Settings:
    settings = Settings.load(args.config)
    if getattr(args, "mode", None):
        settings.mode = args.mode
    if getattr(args, "bankroll", None):
        settings.risk.bankroll = float(args.bankroll)
    if getattr(args, "symbols", None):
        settings.symbols = [symbol.strip().upper() for symbol in args.symbols.split(",") if symbol.strip()]
    return settings.validate()


def _archive_previous_session(settings: Settings, enabled: bool) -> None:
    """Archive the recorded history so that the new session starts empty.

    The archive is a standalone copy of the audit database; the database the
    bot is about to use is emptied afterwards, so the dashboard of the new
    run does not show the interactions of the previous one.
    """
    if not enabled:
        return
    from .archive import archive_audit_database

    result = archive_audit_database(settings.monitoring.audit_db_path)
    print(f"grokbot: {result.summary()}", file=sys.stderr)


def _session(settings: Settings):
    from .http import build_session

    return build_session(settings)


def _grok_session(settings: Settings):
    """Session for model calls: ``grok.proxy`` may differ from ``network.proxy``."""
    from .http import build_session

    raw = settings.grok.proxy if settings.grok.proxy else settings.network.proxy
    return build_session(settings, proxy=raw)


def _news_session(settings: Settings):
    """Session for the news feeds: own route (``intel.proxy``), own timeout and retries."""
    from .app import build_news_session

    return build_news_session(settings)


# -- commands ---------------------------------------------------------------
def cmd_doctor(args: argparse.Namespace) -> int:
    from .app import doctor

    settings = _settings(args)
    report = doctor(settings, check_network=not args.offline)
    _print_json(report)
    return 0 if report["ok"] or args.offline else 1


def cmd_symbols(args: argparse.Namespace) -> int:
    """List the symbols the bot may trade."""
    from .clients.binance import BinanceClient

    settings = _settings(args)
    client = BinanceClient(settings.network.exchange_host, _session(settings))
    try:
        info = client.exchange_info()
    finally:
        client.session.close()
    rows = []
    for entry in info.get("symbols", []):
        if entry.get("status") != "TRADING":
            continue
        rows.append(
            {
                "symbol": entry.get("symbol"),
                "base": entry.get("baseAsset"),
                "quote": entry.get("quoteAsset"),
                "tick_size": str(
                    next(
                        (
                            f.get("tickSize")
                            for f in entry.get("filters", [])
                            if f.get("filterType") == "PRICE_FILTER"
                        ),
                        "",
                    )
                ),
            }
        )
    payload = {"count": len(rows), "symbols": rows}
    if args.symbol:
        wanted = args.symbol.upper()
        payload["symbols"] = [row for row in rows if row["symbol"] == wanted]
    _print_json(payload)
    return 0


def cmd_book(args: argparse.Namespace) -> int:
    from .clients.binance import BinanceClient

    settings = _settings(args)
    client = BinanceClient(settings.network.exchange_host, _session(settings))
    try:
        book = client.get_book(args.symbol.upper(), depth=args.depth)
    finally:
        client.session.close()
    _print_json(
        {
            "symbol": book.token_id,
            "mid": str(book.mid) if book.mid else None,
            "best_bid": str(book.best_bid) if book.best_bid else None,
            "best_ask": str(book.best_ask) if book.best_ask else None,
            "spread": str(book.spread) if book.spread else None,
            "imbalance": book.imbalance(),
            "bids": [{"price": str(level.price), "size": str(level.size)} for level in book.bids[:10]],
            "asks": [{"price": str(level.price), "size": str(level.size)} for level in book.asks[:10]],
        }
    )
    return 0


def _news_digest(settings: Settings, session: Any):
    """Collect the news digest once (empty when the intel feed is off).

    Returns the aggregator and the collected items; the aggregator is needed
    to select the items that are relevant for a symbol.
    """
    from .app import build_news_aggregator

    aggregator = build_news_aggregator(settings, session)
    if not settings.intel.enabled or not settings.intel.feeds:
        return aggregator, []
    try:
        return aggregator, list(aggregator.collect())
    except Exception as exc:  # noqa: BLE001 - news must never break the command
        logger.warning("news collection failed: %s", exc)
        return aggregator, []


def _news_payload(aggregator: Any, items: list[Any], symbol: str, settings: Settings) -> list[dict[str, Any]]:
    """Return the news items of ``symbol`` in the shape the model expects."""
    if not items:
        return []
    relevant = aggregator.relevant(items, symbol)
    return [
        {
            "title": item.title,
            "source": item.source,
            "url": item.url,
            "published_at": item.published_at,
            "score": round(item.score, 3),
        }
        for item in relevant[: settings.intel.max_items]
    ]


def cmd_decide(args: argparse.Namespace) -> int:
    """Ask the model for a single proposal and show the screened result."""
    from .clients.binance import BinanceClient
    from .decision import DecisionEngine, SnapshotBuilder
    from .intel.sentiment import SentimentAggregator
    from .llm.grok import GrokClient
    from .models import Portfolio

    settings = _settings(args)
    symbol = args.symbol.upper()
    client = BinanceClient(settings.network.exchange_host, _session(settings))
    news_session = _news_session(settings)
    try:
        book = client.get_book(symbol, depth=settings.market_data.book_depth)
        # The model can only reason about the market when the snapshot really
        # carries it: candles (and therefore the indicators), news and the
        # sentiment summary are collected here exactly like in the trading
        # loop.  Without them the model answers "insufficient market data".
        aggregator, news_items = _news_digest(settings, news_session)
        sentiment = SentimentAggregator()
        builder = SnapshotBuilder(
            candles_provider=lambda s: client.get_klines(
                s,
                interval=settings.market_data.kline_interval,
                limit=settings.market_data.kline_limit,
            ),
            news_provider=lambda s: _news_payload(aggregator, news_items, s, settings),
            sentiment_provider=lambda s: sentiment.summarise(news_items, s)
            if news_items
            else {},
            candle_limit=settings.market_data.kline_limit,
        )
        portfolio = Portfolio(cash=Decimal(str(settings.risk.bankroll)))
        snapshot = builder.build(symbol, book, portfolio)
    finally:
        client.session.close()
        news_session.close()

    engine = DecisionEngine(
        GrokClient(settings.grok, _grok_session(settings)),
        settings.risk,
        timeout_s=settings.grok.timeout_s,
    )
    outcome = engine.decide(symbol, snapshot, portfolio)
    _print_json(
        {
            "symbol": symbol,
            "degraded": outcome.degraded,
            "error": outcome.error,
            "latency_s": outcome.latency_s,
            "decision": outcome.decision.to_dict() if outcome.decision else None,
            "signal": outcome.signal.describe() if outcome.signal else None,
            "context": {
                "candles": len(snapshot.candles),
                "indicators": sorted(snapshot.indicators),
                "news": len(snapshot.news),
                "sentiment": bool(snapshot.sentiment),
            },
            "tokens": {
                "prompt": outcome.prompt_tokens,
                "completion": outcome.completion_tokens,
            },
        }
    )
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    settings = _settings(args)
    if args.scenario in SCENARIOS:
        config = scenario_config(args.scenario, seed=args.seed, steps=args.steps)
    else:
        config = SyntheticConfig(seed=args.seed, steps=args.steps)
    market = SyntheticMarketGenerator(config).generate()
    strategy = create_strategy(args.strategy, json.loads(args.params) if args.params else {})
    engine = BacktestEngine(
        settings,
        strategy,
        seed=args.seed,
        rejection_rate=args.rejection_rate,
        fill_ratio=args.fill_ratio,
        start_equity=args.bankroll or settings.risk.bankroll,
    )
    result = engine.run(market.books)
    summary = result.summary()
    summary["scenario"] = args.scenario
    summary["events"] = len(market.events)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        print(f"wrote {args.out}")
    _print_json(summary)
    return 0


def cmd_backtest(args: argparse.Namespace) -> int:
    from .marketdata.recorder import MarketDataRecorder

    settings = _settings(args)
    recorder = MarketDataRecorder(args.db)
    try:
        books = list(recorder.iter_snapshots(args.symbol))
    finally:
        recorder.close()
    if not books:
        print("no recorded snapshots found", file=sys.stderr)
        return 2
    strategy = create_strategy(args.strategy, json.loads(args.params) if args.params else {})
    engine = BacktestEngine(
        settings, strategy, seed=args.seed, start_equity=args.bankroll or settings.risk.bankroll
    )
    result = engine.run(books)
    _print_json(result.summary())
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """Replay recorded model decisions through the deterministic risk chain."""
    from .marketdata.recorder import MarketDataRecorder
    from .simulation.replay import replay_decisions

    settings = _settings(args)

    # -- decisions ---------------------------------------------------------
    decisions: list[dict[str, Any]] = []
    if args.decisions:
        raw = json.loads(Path(args.decisions).read_text(encoding="utf-8"))
        entries = raw.get("decisions", raw) if isinstance(raw, dict) else raw
        decisions = [entry for entry in (entries or []) if isinstance(entry, dict)]
    else:
        from .audit import AuditStore

        audit = AuditStore(settings.monitoring.audit_db_path)
        try:
            decisions = audit.decisions(symbol=args.symbol, limit=args.limit)
        finally:
            audit.close()
    if not decisions:
        print("no recorded decisions found", file=sys.stderr)
        return 2

    # -- books -------------------------------------------------------------
    if args.db:
        recorder = MarketDataRecorder(args.db)
        try:
            books = list(recorder.iter_snapshots(args.symbol))
        finally:
            recorder.close()
    else:
        from .clients.binance import BinanceClient

        client = BinanceClient(settings.network.exchange_host, _session(settings))
        try:
            books = list(client.get_books(settings.symbols or [args.symbol or "BTCUSDT"]).values())
        finally:
            client.session.close()
    if not books:
        print("no order books available for the replay", file=sys.stderr)
        return 2

    result = replay_decisions(
        settings,
        books,
        decisions,
        symbol=args.symbol,
        seed=args.seed,
        start_equity=args.bankroll or settings.risk.bankroll,
    )
    summary = result.summary()
    summary["replay"] = {
        "decisions": len(decisions),
        "books": len(books),
        "replayed": result.config.get("replayed_decisions"),
        "consumed": result.config.get("consumed_decisions"),
        "remaining": result.config.get("remaining_decisions"),
    }
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        print(f"wrote {args.out}")
    _print_json(summary)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    """Serve the local web dashboard from the audit database.

    The bot does not have to run: the dashboard reads the recorded decisions,
    conversations and fills.  The positions it shows are *derived* from the
    order log and are labelled as such on the page.
    """
    import time

    from .audit import AuditStore
    from .clients.binance import BinanceClient
    from .web.server import WebDashboard
    from .web.state import AuditDashboardState, CandleProvider

    settings = _settings(args)
    web = settings.web
    if args.host:
        web.host = args.host
    if args.port:
        web.port = int(args.port)

    _archive_previous_session(settings, getattr(args, "new", False))

    audit = AuditStore(settings.monitoring.audit_db_path, read_only=True)
    client = BinanceClient(settings.network.exchange_host, _session(settings))
    state = AuditDashboardState(
        audit,
        CandleProvider(client, ttl_s=web.cache_ttl_s),
        symbols=list(settings.symbols),
        mode="audit",
    )
    dashboard = WebDashboard(
        state,
        host=web.host,
        port=web.port,
        refresh_interval_s=web.refresh_interval_s,
        candle_interval=web.candle_interval or settings.market_data.kline_interval,
        candle_limit=web.candle_limit,
        max_decisions=web.max_decisions,
    )
    try:
        dashboard.start()
    except GrokBotError:
        audit.close()
        client.session.close()
        raise
    print(f"grokbot dashboard: {dashboard.url}  (Ctrl+C to stop)")
    deadline = time.time() + args.duration if args.duration else None
    try:
        while deadline is None or time.time() < deadline:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nstopping the dashboard", file=sys.stderr)
    finally:
        dashboard.stop()
        client.session.close()
        audit.close()
    return 0


def cmd_paper(args: argparse.Namespace) -> int:
    from .app import build_app

    settings = _settings(args)
    settings.mode = "paper"
    if args.web:
        settings.web.enabled = True
    _archive_previous_session(settings, getattr(args, "new", False))
    app = build_app(settings)
    status = app.run(duration_s=args.duration, max_iterations=args.iterations)
    _print_json(status.__dict__)
    return 0


def cmd_live(args: argparse.Namespace) -> int:
    from .app import build_app

    settings = _settings(args)
    settings.mode = "live"
    if args.web:
        settings.web.enabled = True
    if not args.yes:
        print(
            "Live trading moves real money. Re-run with --yes to confirm, after a successful "
            "paper-trading run. See docs/OPERATIONS.md.",
            file=sys.stderr,
        )
        return 3
    _archive_previous_session(settings, getattr(args, "new", False))
    app = build_app(settings)
    status = app.run(duration_s=args.duration, max_iterations=args.iterations)
    _print_json(status.__dict__)
    return 0


def cmd_alerts_test(args: argparse.Namespace) -> int:
    """Send a test alert through the configured channels."""
    from .alerts import Notifier

    settings = _settings(args)
    notifier = Notifier.from_config(settings.alerts, session=_session(settings))
    ok = notifier.notify(
        args.kind,
        args.message or f"grokbot test alert ({settings.mode})",
        title="grokbot test",
        severity=args.severity,
        fields={"mode": settings.mode, "symbols": settings.symbols},
    )
    _print_json(
        {
            "delivered": bool(ok),
            "dry_run": settings.alerts.dry_run,
            "sent": notifier.sent,
            "failed": notifier.failed,
            "kind": args.kind,
        }
    )
    # In dry-run mode nothing is actually sent, which is not a failure.
    return 0 if (ok or settings.alerts.dry_run) else 1


def cmd_kill_switch(args: argparse.Namespace) -> int:
    from .killswitch import engage, read_state, release, toggle

    settings = _settings(args)
    path = settings.monitoring.kill_switch_path
    if args.action == "engage":
        state = engage(args.reason or "manual stop", path)
    elif args.action == "release":
        state = release(path)
    elif args.action == "toggle":
        state = toggle(path)
    else:
        state = read_state(path)
    _print_json({"action": args.action, "path": path, **state.to_dict()})
    return 0


def cmd_decisions(args: argparse.Namespace) -> int:
    """Show the recorded decisions from the audit store."""
    from .audit import AuditStore

    settings = _settings(args)
    audit = AuditStore(settings.monitoring.audit_db_path)
    try:
        rows = audit.decisions(symbol=args.symbol, limit=args.limit)
        payload = {
            "count": len(rows),
            "decisions": [
                {
                    "timestamp": row.get("timestamp"),
                    "symbol": row.get("symbol"),
                    "action": row.get("action"),
                    "model": row.get("model_name"),
                    "latency_s": row.get("latency_s"),
                    "prompt_tokens": row.get("prompt_tokens"),
                    "completion_tokens": row.get("completion_tokens"),
                    "raw_response": row.get("raw_response"),
                }
                for row in rows
            ],
        }
    finally:
        audit.close()
    _print_json(payload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grokbot", description="Grok-driven automated trading system")
    parser.add_argument("--config", help="path to the YAML configuration file")
    parser.add_argument("--mode", choices=["paper", "live", "backtest", "simulation"])
    parser.add_argument("--bankroll", type=float)
    parser.add_argument("--symbols", help="comma separated list of trading symbols")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="check environment and connectivity")
    p_doctor.add_argument("--offline", action="store_true", help="skip the network check")
    p_doctor.set_defaults(func=cmd_doctor)

    p_symbols = sub.add_parser("symbols", help="list tradable symbols")
    p_symbols.add_argument("--symbol", help="filter by a single symbol")
    p_symbols.set_defaults(func=cmd_symbols)

    p_book = sub.add_parser("book", help="print an order book")
    p_book.add_argument("--symbol", required=True)
    p_book.add_argument("--depth", type=int, default=20)
    p_book.set_defaults(func=cmd_book)

    p_decide = sub.add_parser("decide", help="ask the model for one proposal")
    p_decide.add_argument("--symbol", required=True)
    p_decide.set_defaults(func=cmd_decide)

    p_sim = sub.add_parser("simulate", help="run a simulation over synthetic data")
    p_sim.add_argument("--scenario", default="calm", choices=sorted(SCENARIOS) + ["custom"])
    p_sim.add_argument("--seed", type=int, default=42)
    p_sim.add_argument("--steps", type=int, default=500)
    p_sim.add_argument("--strategy", default="order_book_imbalance")
    p_sim.add_argument("--params", default="", help="JSON object of strategy parameters")
    p_sim.add_argument("--rejection-rate", type=float, default=0.0)
    p_sim.add_argument("--fill-ratio", type=float, default=1.0)
    p_sim.add_argument("--out", help="write the summary as JSON to this path")
    p_sim.set_defaults(func=cmd_simulate)

    p_bt = sub.add_parser("backtest", help="replay recorded market data")
    p_bt.add_argument("--db", required=True)
    p_bt.add_argument("--symbol")
    p_bt.add_argument("--seed", type=int, default=7)
    p_bt.add_argument("--strategy", default="order_book_imbalance")
    p_bt.add_argument("--params", default="")
    p_bt.set_defaults(func=cmd_backtest)

    p_replay = sub.add_parser("replay", help="replay recorded model decisions")
    p_replay.add_argument("--decisions", help="JSON file with recorded decisions")
    p_replay.add_argument("--db", help="market-data recorder database with recorded books")
    p_replay.add_argument("--symbol")
    p_replay.add_argument("--limit", type=int, default=500, help="max decisions to read from the audit store")
    p_replay.add_argument("--seed", type=int, default=7)
    p_replay.add_argument("--out", help="write the summary as JSON to this path")
    p_replay.set_defaults(func=cmd_replay)

    p_paper = sub.add_parser("paper", help="paper trade against live market data")
    p_paper.add_argument("--duration", type=float, default=300.0)
    p_paper.add_argument("--iterations", type=int)
    p_paper.add_argument("--web", action="store_true", help="serve the local web dashboard")
    p_paper.add_argument(
        "--new",
        action="store_true",
        help="archive the previous decisions, conversations and orders and start with an empty history",
    )
    p_paper.set_defaults(func=cmd_paper)

    p_live = sub.add_parser("live", help="live trade (real money)")
    p_live.add_argument("--duration", type=float, default=3600.0)
    p_live.add_argument("--iterations", type=int)
    p_live.add_argument("--yes", action="store_true", help="confirm live trading")
    p_live.add_argument("--web", action="store_true", help="serve the local web dashboard")
    p_live.add_argument(
        "--new",
        action="store_true",
        help="archive the previous decisions, conversations and orders and start with an empty history",
    )
    p_live.set_defaults(func=cmd_live)

    p_web = sub.add_parser("web", help="serve the local web dashboard from the audit database")
    p_web.add_argument("--host", help="interface to bind (default: 127.0.0.1)")
    p_web.add_argument("--port", type=int, help="TCP port (default: 8787)")
    p_web.add_argument("--duration", type=float, default=0.0, help="stop after N seconds (0 = run until Ctrl+C)")
    p_web.add_argument(
        "--new",
        action="store_true",
        help="archive the previous decisions, conversations and orders and start with an empty history",
    )
    p_web.set_defaults(func=cmd_web)

    p_alerts = sub.add_parser("alerts-test", help="send a test alert")
    p_alerts.add_argument("--kind", default="decision")
    p_alerts.add_argument("--message", default="")
    p_alerts.add_argument("--severity", default="info", choices=["info", "warning", "critical"])
    p_alerts.set_defaults(func=cmd_alerts_test)

    p_kill = sub.add_parser("kill-switch", help="engage / release the kill switch")
    p_kill.add_argument("action", choices=["status", "engage", "release", "toggle"], nargs="?", default="status")
    p_kill.add_argument("--reason", default="")
    p_kill.set_defaults(func=cmd_kill_switch)

    p_decisions = sub.add_parser("decisions", help="show recorded model decisions")
    p_decisions.add_argument("--symbol")
    p_decisions.add_argument("--limit", type=int, default=20)
    p_decisions.set_defaults(func=cmd_decisions)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(level="INFO")
    try:
        return int(args.func(args))
    except GrokBotError as exc:
        logger.error("%s", exc)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
