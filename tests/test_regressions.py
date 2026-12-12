"""Regression tests for the fixes listed in ``CODE_REVIEW.md``.

Every test here pins down one behaviour that was broken before the fixes:
the risk gateway (daily budget, de-risking orders, gross exposure, position
sizing), the execution engine (size quantum, naked sells, the blocking fill
wait), the decision layer (take-profit direction) and the application layer
(protective exits, cooldown, degraded decisions, daily budget reset).
"""
from __future__ import annotations

import time
from datetime import timedelta
from decimal import Decimal

import pytest

from grokbot.app import TradingApp
from grokbot.audit import AuditStore
from grokbot.config import RiskConfig
from grokbot.decision import screen_decision, take_profit_on_correct_side
from grokbot.errors import RiskViolation
from grokbot.execution.broker import Broker, OrderAck, OrderState
from grokbot.execution.engine import ExecutionEngine, ExecutionResult
from grokbot.execution.paper import PaperBroker
from grokbot.intel.news import NewsItem
from grokbot.llm.schema import TradingDecision
from grokbot.models import Fill, MarketSnapshot, Order, OrderStatus, Portfolio, Side
from grokbot.monitoring import ErrorMonitor
from grokbot.risk.guards import GuardConfig, GuardSet
from grokbot.risk.manager import RiskManager
from grokbot.strategy.base import Action, Signal

from .conftest import make_book

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def risk_config(**overrides) -> RiskConfig:
    config = RiskConfig(
        bankroll=1000.0,
        risk_per_trade=0.02,
        max_position_per_market=0.25,
        max_total_exposure=0.60,
        max_daily_loss=0.10,
        max_drawdown=0.25,
        min_cash_reserve=0.10,
        max_price_deviation=0.05,
        min_order_size=5.0,
        max_order_size=500.0,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


@pytest.fixture()
def portfolio() -> Portfolio:
    return Portfolio(cash=Decimal("1000"))


def make_manager(portfolio: Portfolio, config: RiskConfig, clock=None) -> RiskManager:
    return RiskManager(config, portfolio, clock=clock or (lambda: 1_700_000_000.0))


def buy_fill(size: str, price: str = "0.50", token_id: str = "TOK") -> Fill:
    return Fill(
        order_client_id="1",
        token_id=token_id,
        side=Side.BUY,
        price=Decimal(price),
        size=Decimal(size),
    )


def sell_fill(size: str, price: str = "0.50", token_id: str = "TOK") -> Fill:
    return Fill(
        order_client_id="2",
        token_id=token_id,
        side=Side.SELL,
        price=Decimal(price),
        size=Decimal(size),
    )


# ---------------------------------------------------------------------------
# risk gateway
# ---------------------------------------------------------------------------


def test_total_exposure_is_gross_and_not_netted(portfolio):
    manager = make_manager(portfolio, risk_config())
    manager.apply_fill(buy_fill("10"))
    manager.apply_fill(sell_fill("10", token_id="OTHER"))

    # The two positions cancel each other out in the netted book value ...
    assert portfolio.market_value == Decimal("0")
    # ... but the gross exposure still counts both legs.
    assert manager.total_exposure == pytest.approx(0.01)


def test_partial_reduction_keeps_the_average_price(portfolio):
    manager = make_manager(portfolio, risk_config())
    manager.apply_fill(buy_fill("10", price="0.40"))
    manager.apply_fill(sell_fill("4", price="0.60"))

    position = portfolio.positions["TOK"]
    assert position.size == Decimal("6")
    assert position.avg_price == Decimal("0.40")
    assert position.realized_pnl == Decimal("0.8")


def test_sell_is_sized_to_the_whole_long_position(portfolio):
    manager = make_manager(portfolio, risk_config())
    manager.apply_fill(buy_fill("10"))
    size = manager.size_order(side=Side.SELL, price=Decimal("0.60"), token_id="TOK")
    assert size == Decimal("10.000")


def test_sell_without_a_position_is_sized_to_zero(portfolio):
    manager = make_manager(portfolio, risk_config())
    assert manager.size_order(side=Side.SELL, price=Decimal("0.60"), token_id="TOK") == Decimal("0")


def test_buy_size_is_the_smaller_of_target_and_risk_budget(portfolio):
    config = risk_config(max_position_per_market=1.0, max_order_size=5000.0)
    manager = make_manager(portfolio, config)

    # The risk budget supports 1000 * 0.02 / (0.05 * 0.50) = 800 shares.
    full = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK", weight=1.0)
    assert full == Decimal("800.000")

    # A 20% target asks for 1000 * 0.20 / 0.50 = 400 shares.
    small = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK", weight=0.2)
    assert small == Decimal("400.000")


def test_daily_budget_is_independent_of_the_minute_window(portfolio):
    clock = [1_700_000_000.0]
    config = risk_config(max_orders_per_minute=1, max_orders_per_day=5)
    manager = make_manager(portfolio, config, clock=lambda: clock[0])

    manager.register_order()
    assert manager.orders_today == 1
    assert manager.orders_last_minute == 1

    clock[0] += 120.0  # the minute window slides, the day does not
    assert manager.orders_last_minute == 0
    assert manager.orders_today == 1


def test_daily_limit_is_checked_before_the_minute_limit(portfolio):
    config = risk_config(max_orders_per_minute=1, max_orders_per_day=1)
    manager = make_manager(portfolio, config)
    manager.register_order()

    with pytest.raises(RiskViolation) as excinfo:
        manager.check_limits()
    assert excinfo.value.rule == "max_orders_per_day"


def test_de_risking_orders_stay_allowed_while_a_breaker_is_tripped(portfolio):
    config = risk_config(max_daily_loss=0.10)
    manager = make_manager(portfolio, config)
    portfolio.cash = Decimal("800")  # -20% of the day-start equity

    with pytest.raises(RiskViolation) as excinfo:
        manager.check_limits()
    assert excinfo.value.rule == "max_daily_loss"

    # Closing a position must never be blocked by the circuit breaker.
    manager.check_limits(reducing=True)


def test_sell_without_a_long_position_is_rejected(portfolio):
    manager = make_manager(portfolio, risk_config())
    decision = manager.evaluate(
        side=Side.SELL, price=Decimal("0.50"), token_id="TOK", size=Decimal("10")
    )
    assert not decision.approved
    assert decision.rule == "no_position_to_sell"


def test_sell_larger_than_the_position_is_rejected(portfolio):
    manager = make_manager(portfolio, risk_config())
    manager.apply_fill(buy_fill("10"))
    decision = manager.evaluate(
        side=Side.SELL, price=Decimal("0.50"), token_id="TOK", size=Decimal("20")
    )
    assert not decision.approved
    assert decision.rule == "sell_exceeds_position"


def test_max_leverage_caps_the_gross_notional(portfolio):
    config = risk_config(
        max_position_per_market=1.0,
        max_total_exposure=1.0,
        max_leverage=0.5,
        max_order_size=5000.0,
    )
    manager = make_manager(portfolio, config)
    # A hedged book keeps the net exposure at zero while the gross exposure
    # stays at 10 (5 + 5) - so the leverage limit is the one that bites.
    manager.apply_fill(buy_fill("10"))
    manager.apply_fill(sell_fill("10", token_id="OTHER"))

    decision = manager.evaluate(
        side=Side.BUY, price=Decimal("0.50"), token_id="TOK", size=Decimal("1000")
    )
    assert not decision.approved
    assert decision.rule == "max_leverage"


def test_stop_loss_signals_flag_a_losing_position(portfolio):
    config = risk_config(stop_loss_pct=0.005)
    manager = make_manager(portfolio, config)
    manager.apply_fill(buy_fill("100", price="0.50"))

    signals = manager.stop_loss_signals({"TOK": Decimal("0.40")})
    assert len(signals) == 1
    assert signals[0].action is Action.CLOSE
    assert signals[0].token_id == "TOK"

    # A position that is in profit is not stopped out.
    assert manager.stop_loss_signals({"TOK": Decimal("0.60")}) == []


# ---------------------------------------------------------------------------
# decision layer
# ---------------------------------------------------------------------------


def test_take_profit_has_to_be_on_the_correct_side():
    assert take_profit_on_correct_side(Action.BUY, Decimal("40"), 41.0) is True
    assert take_profit_on_correct_side(Action.BUY, Decimal("40"), 39.0) is False
    assert take_profit_on_correct_side(Action.SELL, Decimal("40"), 39.0) is True
    assert take_profit_on_correct_side(Action.SELL, Decimal("40"), 41.0) is False
    assert take_profit_on_correct_side(Action.BUY, Decimal("40"), None) is True


def test_unreachable_take_profit_becomes_a_hold():
    decision = TradingDecision.from_dict(
        {
            "action": "BUY",
            "symbol": "BTCUSDT",
            "confidence": 0.8,
            "position_percent": 10.0,
            "stop_loss": 39.0,
            "take_profit": 30.0,  # below the ask: unreachable for a buy
            "rationale": "breakout",
            "time_horizon": "4h",
        }
    )
    snapshot = MarketSnapshot(symbol="BTCUSDT")
    snapshot.bid = 40.0
    snapshot.ask = 41.0
    snapshot.price = 40.5

    signal = screen_decision(decision, snapshot, risk_config())
    assert signal.action is Action.HOLD
    assert "take profit" in signal.reason


# ---------------------------------------------------------------------------
# execution engine
# ---------------------------------------------------------------------------


class RestingBroker(Broker):
    """Broker that accepts an order but does not fill it."""

    name = "resting"

    def __init__(self) -> None:
        self.orders: list[Order] = []
        self.cancelled: list[str] = []
        self.fill: Fill | None = None

    def place_order(self, order: Order) -> OrderAck:
        self.orders.append(order)
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id="EX-1",
            status=OrderStatus.LIVE,
            filled_size=Decimal("0"),
            avg_price=Decimal("0"),
            accepted=True,
        )

    def cancel_order(self, client_order_id: str) -> bool:
        self.cancelled.append(client_order_id)
        return True

    def get_state(self, client_order_id: str) -> OrderState | None:
        return OrderState(
            client_order_id=client_order_id,
            status=OrderStatus.LIVE,
            fills=[self.fill] if self.fill is not None else [],
        )


def build_engine(broker, settings, *, wait_for_fills: bool = True) -> ExecutionEngine:
    portfolio = Portfolio(cash=Decimal(str(settings.risk.bankroll)))
    risk = RiskManager(settings.risk, portfolio, clock=lambda: 1_700_000_000.0)
    guards = GuardSet(
        GuardConfig(
            tick_size=Decimal(str(settings.execution.price_tick)),
            min_size=Decimal(str(settings.risk.min_order_size)),
            max_size=Decimal(str(settings.risk.max_order_size)),
            max_price_deviation=Decimal(str(settings.risk.max_price_deviation)),
            duplicate_window_s=settings.execution.duplicate_window_s,
        ),
        clock=lambda: 1_700_000_000.0,
    )
    return ExecutionEngine(
        broker,
        risk,
        guards,
        ErrorMonitor(),
        settings,
        sleep=lambda _s: None,
        wait_for_fills=wait_for_fills,
    )


def buy_signal(price: str = "0.51") -> Signal:
    return Signal(
        action=Action.BUY,
        token_id="TOK",
        price=Decimal(price),
        confidence=0.8,
        size_weight=1.0,
        reason="test",
        strategy="test",
    )


def test_resting_order_never_blocks_the_trading_loop(settings):
    broker = RestingBroker()
    engine = build_engine(broker, settings)

    started = time.monotonic()
    result = engine.execute(buy_signal(), book=make_book())
    elapsed = time.monotonic() - started

    assert not result.ok
    assert result.rule == "order_resting"
    # The old implementation polled for 30 seconds here.
    assert elapsed < 1.0
    assert engine.guards.open_orders, "a resting order stays open"


def test_paper_mode_pulls_a_resting_order_immediately(settings):
    broker = RestingBroker()
    engine = build_engine(broker, settings, wait_for_fills=False)

    result = engine.execute(buy_signal(), book=make_book())
    assert result.rule == "order_resting"
    assert broker.cancelled == [broker.orders[0].client_order_id]
    assert not engine.guards.open_orders


def test_resting_order_is_pulled_after_the_timeout(settings):
    broker = RestingBroker()
    engine = build_engine(broker, settings)
    engine.execute(buy_signal(), book=make_book())

    client_order_id = broker.orders[0].client_order_id
    engine._resting_since[client_order_id] = time.monotonic() - (
        settings.execution.order_timeout_s + 1.0
    )
    engine.poll_open_fills()

    assert client_order_id in broker.cancelled
    assert not engine.guards.open_orders


def test_poll_open_fills_applies_every_fill_exactly_once(settings):
    broker = RestingBroker()
    engine = build_engine(broker, settings)
    engine.execute(buy_signal(), book=make_book())
    client_order_id = broker.orders[0].client_order_id

    broker.fill = Fill(
        order_client_id=client_order_id,
        token_id="TOK",
        side=Side.BUY,
        price=Decimal("0.51"),
        size=Decimal("10"),
    )
    fills = engine.poll_open_fills()
    assert len(fills) == 1
    assert engine.risk.portfolio.positions["TOK"].size == Decimal("10")

    # A second poll must not apply the same fill again.
    assert engine.poll_open_fills() == []
    assert engine.risk.portfolio.positions["TOK"].size == Decimal("10")


def test_sell_without_a_position_is_blocked(settings):
    broker = RestingBroker()
    engine = build_engine(broker, settings)
    signal = Signal(
        action=Action.SELL,
        token_id="TOK",
        price=Decimal("0.49"),
        confidence=0.8,
        size_weight=1.0,
        reason="test",
        strategy="test",
    )
    result = engine.execute(signal, book=make_book())
    assert not result.ok
    assert result.rule == "no_position_to_sell"
    assert broker.orders == []


def test_order_size_keeps_the_configured_quantum(settings):
    # A size below 0.01 must survive: rounding to two decimals would turn it
    # into 0.00 and make the order unsendable.
    settings.risk.bankroll = 1.0
    settings.risk.min_order_size = 0.001
    settings.risk.max_order_size = 500.0
    settings.risk.max_position_per_market = 1.0
    settings.risk.size_quantum = 0.001
    broker = RestingBroker()
    engine = build_engine(broker, settings)

    engine.execute(buy_signal(), book=make_book())
    assert broker.orders[0].size == Decimal("0.392")


# ---------------------------------------------------------------------------
# application layer
# ---------------------------------------------------------------------------


class FakeBinanceClient:
    """Exchange client double that serves deterministic books."""

    def __init__(self, books: list):
        self.books = books
        self.index = 0

    def get_books(self, symbols, depth: int = 20):
        self.index += 1
        book = self.books[(self.index - 1) % len(self.books)]
        return {symbol: book for symbol in symbols}

    def symbol_filters(self, symbol: str):
        return {"tick_size": Decimal("0.01"), "step_size": Decimal("0.001")}

    def get_klines(self, symbol: str, interval: str = "15m", limit: int = 100):
        return []

    def has_credentials(self) -> bool:
        return False


class FakeDecisionEngine:
    """Decision engine double that always degrades."""

    def decide(self, symbol, snapshot, portfolio=None):
        from grokbot.decision import DecisionOutcome

        return DecisionOutcome(
            symbol=symbol,
            degraded=True,
            error="model unavailable",
            signal=Signal(
                action=Action.HOLD, token_id=symbol, reason="model unavailable", strategy="grok"
            ),
        )


@pytest.fixture()
def app_settings(settings, tmp_path):
    settings.mode = "paper"
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    return settings


def build_app(settings) -> TradingApp:
    book = make_book("BTCUSDT", bid="0.37", ask="0.38", bid_size="500", ask_size="500")
    broker = PaperBroker(lambda symbol: book)
    return TradingApp(
        settings,
        client=FakeBinanceClient([book]),
        broker=broker,
        decision_engine=FakeDecisionEngine(),
    )


def test_failed_protective_exit_keeps_the_protective_level(app_settings):
    app = build_app(app_settings)
    position = app.portfolio.position("BTCUSDT")
    position.size = Decimal("10")
    position.avg_price = Decimal("0.40")
    app._protective["BTCUSDT"] = {"stop_loss": 0.39}

    def blocked(*_args, **_kwargs):
        return ExecutionResult(
            ok=False, reason="blocked by the daily-loss breaker", rule="max_daily_loss"
        )

    app.engine.execute = blocked  # type: ignore[method-assign]
    books = {"BTCUSDT": make_book("BTCUSDT", bid="0.37", ask="0.38", bid_size="500", ask_size="500")}

    results = app._protective_exits(books)
    assert results and not results[0].ok
    # The level is kept, so the exit is retried on the next cycle.
    assert "BTCUSDT" in app._protective
    assert app.portfolio.positions["BTCUSDT"].size == Decimal("10")


def test_successful_stop_loss_exit_sets_a_cooldown(app_settings):
    app_settings.risk.cooldown_after_stop_s = 600.0
    app = build_app(app_settings)
    position = app.portfolio.position("BTCUSDT")
    position.size = Decimal("10")
    position.avg_price = Decimal("0.40")
    app._protective["BTCUSDT"] = {"stop_loss": 0.39}

    books = {"BTCUSDT": make_book("BTCUSDT", bid="0.37", ask="0.38", bid_size="500", ask_size="500")}
    results = app._protective_exits(books)

    assert results and results[0].ok
    assert app.portfolio.positions["BTCUSDT"].size == Decimal("0")
    assert "BTCUSDT" not in app._protective
    assert app._cooldown_until.get("BTCUSDT", 0.0) > time.monotonic()


def test_cooldown_blocks_new_proposals(app_settings):
    app = build_app(app_settings)
    app._start_cooldown("BTCUSDT")
    snapshot = MarketSnapshot(symbol="BTCUSDT")
    snapshot.price = 40.0
    assert app._should_evaluate("BTCUSDT", snapshot) is False


def test_degraded_decision_is_counted_as_an_error(app_settings):
    app = build_app(app_settings)
    outcome = app.decision_engine.decide("BTCUSDT", MarketSnapshot(symbol="BTCUSDT"))
    snapshot = MarketSnapshot(symbol="BTCUSDT")
    app._audit_decision(outcome, snapshot)

    assert app.monitor.counters["grok_degraded"] == 1


def test_daily_token_budget_is_reset_on_a_new_day(app_settings):
    class FakeGrok:
        def __init__(self):
            self.resets = 0

        def reset_daily_budget(self):
            self.resets += 1

    app = build_app(app_settings)
    grok = FakeGrok()
    app.grok = grok
    app._budget_day = app._budget_day - timedelta(days=1)

    app._maybe_reset_budget()
    assert grok.resets == 1


def test_the_budget_alerts_are_armed_again_on_a_new_day(app_settings):
    """The budget warning must not stay silent after the first trading day.

    The two alert flags belong to a trading day: without a reset the
    "running low" warning and the "exhausted" alert fire on day one only
    and every later day is silent.
    """

    class FakeGrok:
        def __init__(self):
            self.resets = 0
            self.stats = {"total_tokens": 0}

        def reset_daily_budget(self):
            self.resets += 1

    app = build_app(app_settings)
    app.grok = FakeGrok()
    # Both alerts already fired on the previous day.
    app._budget_warned = True
    app._budget_exhausted_reported = True
    app._budget_day = app._budget_day - timedelta(days=1)

    app._maybe_reset_budget()

    assert app._budget_warned is False
    assert app._budget_exhausted_reported is False


def test_the_budget_warning_fires_again_on_the_second_day(app_settings):
    """A low budget on the second day must warn again, not stay silent."""

    class FakeGrok:
        def __init__(self):
            self.resets = 0
            self.stats = {"total_tokens": 0}

        def reset_daily_budget(self):
            self.resets += 1

    app = build_app(app_settings)
    app.grok = FakeGrok()
    app_settings.grok.daily_token_budget = 1000
    warnings: list[str] = []
    app._notify = lambda kind, message, **kwargs: warnings.append(message)  # type: ignore[method-assign]

    # Day one: the budget runs low and the operator is warned once.
    app.grok.stats["total_tokens"] = 900
    app._check_token_budget()
    assert len(warnings) == 1
    assert app._budget_warned is True

    # Day two: the very same state must warn again.
    app._budget_day = app._budget_day - timedelta(days=1)
    app._maybe_reset_budget()
    app._check_token_budget()
    assert len(warnings) == 2


def test_grok_sentiment_falls_back_to_the_local_scorer(app_settings):
    class BrokenGrok:
        def sentiment_summary(self, items, symbol):
            raise RuntimeError("model unavailable")

    app = build_app(app_settings)
    app.grok = BrokenGrok()
    app_settings.intel.use_grok_sentiment = True
    item = NewsItem(
        id="n1",
        title="BTC surges on record demand",
        source="feed",
        symbols=("BTCUSDT",),
        summary="Bitcoin rally continues",
    )
    app._refresh_news = lambda: [item]  # type: ignore[method-assign]

    summary = app._sentiment_for("BTCUSDT")
    assert summary
    assert "label" in summary


def test_audit_store_is_written_next_to_the_app(app_settings):
    app = build_app(app_settings)
    app._log_event("test", "hello")
    store = AuditStore(app_settings.monitoring.audit_db_path)
    try:
        events = store.events()
        assert events
        assert events[-1]["kind"] == "test"
    finally:
        store.close()
