"""Regression tests for the notional-based minimum order size.

The minimum order used to be expressed as a *base-asset quantity*
(``min_order_size = 0.001`` BTC ~ 48 USDT), which is ~4.8% of a 1000 USDT
bankroll.  A model proposal for a 1%-3% BTC position was therefore blocked
before it ever reached the exchange, even though the exchange would have
accepted it.

The bot now uses the **notional** denominator: the base-quantity floors are
set to the exchange's own ``stepSize`` level and the effective floor is the
stricter of ``risk.min_order_notional`` (quote asset) and the exchange's
``MIN_NOTIONAL`` filter.
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from grokbot.config import RiskConfig, Settings
from grokbot.errors import RiskViolation
from grokbot.execution.broker import Broker, OrderAck
from grokbot.execution.engine import ExecutionEngine
from grokbot.models import Order, OrderStatus, Portfolio, Side
from grokbot.monitoring import ErrorMonitor
from grokbot.risk.guards import GuardConfig, GuardSet
from grokbot.risk.manager import RiskManager
from grokbot.strategy.base import Action, Signal

from .conftest import make_book

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIPPED_CONFIG = REPO_ROOT / "config" / "config.yaml"

BTC_PRICE = Decimal("47660")
#: The filters Binance reports for BTCUSDT (measured with ``grokbot doctor``).
BTC_STEP = Decimal("0.00001")
BTC_MIN_QTY = Decimal("0.00001")
BTC_MIN_NOTIONAL = Decimal("5")


def _settings() -> RiskConfig:
    """The shipped risk configuration."""
    return Settings.load(SHIPPED_CONFIG).risk


def _portfolio() -> Portfolio:
    return Portfolio(cash=Decimal("1000"))


def _manager(config: RiskConfig) -> RiskManager:
    manager = RiskManager(config, _portfolio())
    manager.set_step_size("BTCUSDT", BTC_STEP)
    return manager


def _guards(config: RiskConfig) -> GuardSet:
    guards = GuardSet(
        GuardConfig(
            tick_size=Decimal("0.01"),
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal(str(config.max_order_size)),
            max_price_deviation=Decimal(str(config.max_price_deviation)),
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    guards.set_min_order("BTCUSDT", BTC_MIN_QTY, BTC_MIN_NOTIONAL)
    return guards


# -- the shipped configuration ----------------------------------------------
def test_shipped_config_uses_the_notional_denominator():
    risk = _settings()
    assert risk.min_order_size == 0.00001
    assert risk.size_quantum == 0.00001
    assert risk.min_order_notional == 5.0
    risk.validate()


def test_the_defaults_match_the_shipped_configuration():
    defaults = RiskConfig()
    shipped = _settings()
    assert defaults.min_order_size == shipped.min_order_size
    assert defaults.size_quantum == shipped.size_quantum
    assert defaults.min_order_notional == shipped.min_order_notional


# -- a 1% BTC proposal is tradeable now ------------------------------------
def test_a_one_percent_btc_proposal_survives_the_sizing():
    config = _settings()
    manager = _manager(config)

    size = manager.size_order(
        side=Side.BUY,
        price=BTC_PRICE,
        token_id="BTCUSDT",
        weight=0.01,
    )

    assert size > 0
    # 10 USDT of BTC at 47660 is 0.00020986, quantised down to the exchange
    # step of 0.00001 -> 0.00020 (~9.53 USDT).
    assert size == Decimal("0.00020")
    assert size * BTC_PRICE >= config.min_order_notional


def test_the_small_btc_proposal_passes_the_guards():
    config = _settings()
    guards = _guards(config)
    order = Order(
        token_id="BTCUSDT",
        side=Side.BUY,
        price=BTC_PRICE,
        size=Decimal("0.00021"),
    )

    guards.check_size(order)  # must not raise


def test_the_old_base_quantity_floor_would_have_blocked_it():
    # The previous default would have rejected this order before it was sent.
    old = RiskConfig(min_order_size=0.001, size_quantum=0.001)
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(old.min_order_size)),
            max_size=Decimal(str(old.max_order_size)),
            min_notional=Decimal("0"),
        )
    )
    order = Order(
        token_id="BTCUSDT",
        side=Side.BUY,
        price=BTC_PRICE,
        size=Decimal("0.00021"),
    )

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)

    assert excinfo.value.rule == "min_order_size"


# -- the notional floor still bites -----------------------------------------
def test_an_order_below_the_notional_floor_is_rejected():
    config = _settings()
    guards = _guards(config)
    order = Order(
        token_id="BTCUSDT",
        side=Side.BUY,
        price=BTC_PRICE,
        size=Decimal("0.00005"),  # ~2.4 USDT
    )

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)

    assert excinfo.value.rule == "min_order_notional"


def test_the_stricter_of_config_and_exchange_floor_applies():
    config = _settings()
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal(str(config.max_order_size)),
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    # The exchange reports a higher floor than the configuration.
    guards.set_min_order("BTCUSDT", BTC_MIN_QTY, Decimal("50"))
    order = Order(
        token_id="BTCUSDT",
        side=Side.BUY,
        price=BTC_PRICE,
        size=Decimal("0.00021"),  # ~10 USDT
    )

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)

    assert excinfo.value.rule == "min_order_notional"


def test_the_configured_floor_applies_when_the_exchange_reports_none():
    config = _settings()
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal(str(config.max_order_size)),
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    order = Order(
        token_id="BTCUSDT",
        side=Side.BUY,
        price=BTC_PRICE,
        size=Decimal("0.00005"),  # ~2.4 USDT
    )

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order)

    assert excinfo.value.rule == "min_order_notional"


# -- reducing orders: a position must always be closable --------------------
class _RecordingBroker(Broker):
    """Broker double that records the orders it received."""

    name = "recording"

    def __init__(self) -> None:
        self.calls: list[Order] = []

    def place_order(self, order: Order) -> OrderAck:
        self.calls.append(order)
        return OrderAck(
            client_order_id=order.client_order_id,
            exchange_order_id="EX-1",
            status=OrderStatus.MATCHED,
            filled_size=order.size,
            avg_price=order.price,
            accepted=True,
            error="",
        )

    def cancel_order(self, client_order_id: str) -> bool:
        return True

    def get_state(self, client_order_id: str):
        return None


def _engine(settings, portfolio: Portfolio) -> tuple[ExecutionEngine, _RecordingBroker]:
    risk = RiskManager(settings.risk, portfolio, clock=lambda: 1_700_000_000.0)
    guards = GuardSet(
        GuardConfig(
            tick_size=Decimal(str(settings.execution.price_tick)),
            min_size=Decimal(str(settings.risk.min_order_size)),
            max_size=Decimal(str(settings.risk.max_order_size)),
            max_price_deviation=Decimal(str(settings.risk.max_price_deviation)),
            min_notional=Decimal(str(settings.risk.min_order_notional)),
        ),
        clock=lambda: 1_700_000_000.0,
    )
    broker = _RecordingBroker()
    engine = ExecutionEngine(
        broker,
        risk,
        guards,
        ErrorMonitor(),
        settings,
        sleep=lambda _s: None,
    )
    return engine, broker


def test_a_reducing_order_ignores_the_configured_notional_floor():
    config = _settings()
    # Only the *configured* policy floor is set here: the exchange floor is
    # covered by its own test below.
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal(str(config.max_order_size)),
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    order = Order(
        token_id="BTCUSDT",
        side=Side.SELL,
        price=BTC_PRICE,
        size=Decimal("0.00005"),  # ~2.4 USDT
    )

    guards.check_size(order, reducing=True)  # must not raise


def test_a_reducing_order_ignores_the_configured_size_floor():
    old = RiskConfig(min_order_size=0.001, size_quantum=0.001)
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(old.min_order_size)),
            max_size=Decimal(str(old.max_order_size)),
            min_notional=Decimal(str(old.min_order_notional)),
        )
    )
    order = Order(
        token_id="BTCUSDT",
        side=Side.SELL,
        price=BTC_PRICE,
        size=Decimal("0.00005"),
    )

    guards.check_size(order, reducing=True)  # must not raise


def test_a_reducing_order_ignores_the_per_order_size_cap():
    config = _settings()
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal("1"),  # a single unit cap
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    order = Order(
        token_id="BTCUSDT",
        side=Side.SELL,
        price=BTC_PRICE,
        size=Decimal("3"),
    )

    guards.check_size(order, reducing=True)  # must not raise


def test_a_reducing_order_still_obeys_the_exchange_notional_floor():
    config = _settings()
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal(str(config.max_order_size)),
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    # The exchange reports a higher floor than the configuration.
    guards.set_min_order("BTCUSDT", BTC_MIN_QTY, Decimal("50"))
    order = Order(
        token_id="BTCUSDT",
        side=Side.SELL,
        price=BTC_PRICE,
        size=Decimal("0.00021"),  # ~10 USDT
    )

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order, reducing=True)

    assert excinfo.value.rule == "min_order_notional"


def test_a_reducing_order_still_obeys_the_exchange_min_quantity():
    config = _settings()
    guards = GuardSet(
        GuardConfig(
            min_size=Decimal(str(config.min_order_size)),
            max_size=Decimal(str(config.max_order_size)),
            min_notional=Decimal(str(config.min_order_notional)),
        )
    )
    guards.set_min_order("BTCUSDT", Decimal("0.001"), BTC_MIN_NOTIONAL)
    order = Order(
        token_id="BTCUSDT",
        side=Side.SELL,
        price=BTC_PRICE,
        size=Decimal("0.0005"),
    )

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_size(order, reducing=True)

    assert excinfo.value.rule == "min_order_size"


def test_the_engine_closes_a_position_that_is_below_the_notional_floor(settings):
    settings.risk.min_order_size = 0.00001
    settings.risk.size_quantum = 0.00001
    portfolio = Portfolio(cash=Decimal("1000"))
    position = portfolio.position("BTCUSDT")
    position.size = Decimal("0.00005")
    position.avg_price = BTC_PRICE

    engine, broker = _engine(settings, portfolio)
    result = engine.execute(
        Signal(
            action=Action.CLOSE,
            token_id="BTCUSDT",
            price=BTC_PRICE,
            reason="stop loss",
            strategy="test",
        ),
        book=make_book("BTCUSDT", bid=str(BTC_PRICE), ask=str(BTC_PRICE)),
    )

    assert result.ok, result.reason
    assert len(broker.calls) == 1
    assert broker.calls[0].side is Side.SELL
    assert broker.calls[0].size == Decimal("0.00005")


def test_the_engine_still_blocks_an_opening_order_below_the_notional_floor(settings):
    settings.risk.min_order_size = 0.00001
    settings.risk.size_quantum = 0.00001
    portfolio = Portfolio(cash=Decimal("1000"))

    engine, broker = _engine(settings, portfolio)
    result = engine.execute(
        Signal(
            action=Action.BUY,
            token_id="BTCUSDT",
            price=BTC_PRICE,
            size_weight=0.001,  # ~1 USDT
            reason="test",
            strategy="test",
        ),
        book=make_book("BTCUSDT", bid=str(BTC_PRICE), ask=str(BTC_PRICE)),
    )

    assert not result.ok
    assert result.rule == "min_order_notional"
    assert not broker.calls
