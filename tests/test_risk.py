"""Risk manager: sizing, exposure, loss limits and portfolio accounting."""
from __future__ import annotations

from decimal import Decimal

import pytest

from grokbot.config import RiskConfig
from grokbot.errors import RiskViolation
from grokbot.models import Fill, Portfolio, Side
from grokbot.risk.manager import RiskManager


@pytest.fixture()
def portfolio() -> Portfolio:
    return Portfolio(cash=Decimal("1000"))


@pytest.fixture()
def manager(portfolio) -> RiskManager:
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
    return RiskManager(config, portfolio, clock=lambda: 1_700_000_000.0)


def test_sizing_is_capped_by_position_limit(manager):
    size = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK")
    # 25% of 1000 = 250 of notional -> 500 shares at 0.50
    assert size == Decimal("500.00")


def test_sizing_respects_cash_reserve(manager, portfolio):
    portfolio.cash = Decimal("100")
    size = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK")
    # Equity is 100 now, so the 25% per-market cap (25) binds before the cash
    # reserve does: 25 / 0.50 = 50 shares.
    assert size == Decimal("50.00")


def test_sizing_is_limited_by_available_cash(manager, portfolio):
    portfolio.cash = Decimal("100")
    manager.config.max_position_per_market = 1.0  # remove the market cap
    manager.config.risk_per_trade = 0.5  # remove the fixed-fractional cap
    size = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK")
    # spendable = 100 - 10% reserve = 90 -> 180 shares
    assert size == Decimal("180.00")


def test_fixed_fractional_risk_model_bounds_the_size(manager, portfolio):
    portfolio.cash = Decimal("100")
    manager.config.max_position_per_market = 1.0
    size = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK")
    # equity 100 * risk 2% = 2 risked; stop distance = 5% of 0.50 = 0.025 -> 80 shares
    assert size == Decimal("80.00")


def test_sizing_scales_with_confidence_weight(manager):
    # The weight is the fraction of the bankroll the model asked for.  It
    # only binds while the target notional stays below the risk budget:
    # equity 1000, price 0.50, stop distance 5% -> the risk budget supports
    # 1000 * 0.02 / 0.025 = 800 shares, i.e. a weight of 0.4 and above.
    full = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK", weight=1.0)
    half = manager.size_order(side=Side.BUY, price=Decimal("0.50"), token_id="TOK", weight=0.1)
    assert half < full
    # weight 0.1 -> 1000 * 0.1 / 0.50 = 200 shares
    assert half == Decimal("200.000")
    # weight 1.0 -> capped by the 25% per-market limit (250 / 0.50 = 500)
    assert full == Decimal("500.000")


def test_evaluate_rejects_order_above_position_limit(manager, portfolio):
    portfolio.cash = Decimal("10000")
    manager.config.max_position_per_market = 0.10  # 1000 of notional
    decision = manager.evaluate(
        side=Side.BUY, price=Decimal("0.50"), token_id="TOK", size=Decimal("3000")
    )
    assert not decision.approved
    assert decision.rule == "max_position_per_market"


def test_evaluate_rejects_when_cash_reserve_would_be_broken(manager):
    decision = manager.evaluate(
        side=Side.BUY, price=Decimal("0.50"), token_id="TOK", size=Decimal("1500")
    )
    assert not decision.approved
    assert decision.rule in {"min_cash_reserve", "max_position_per_market"}


def test_daily_loss_limit_trips(manager, portfolio):
    portfolio.cash = Decimal("800")  # -20% of the day-start equity
    with pytest.raises(RiskViolation) as excinfo:
        manager.check_limits()
    assert excinfo.value.rule == "max_daily_loss"


def test_drawdown_limit_trips(manager, portfolio):
    # Peak equity is recorded on the first evaluation; then equity collapses.
    manager.check_limits()
    portfolio.cash = Decimal("500")
    with pytest.raises(RiskViolation) as excinfo:
        manager.check_limits()
    assert excinfo.value.rule in {"max_drawdown", "max_daily_loss"}


def test_order_rate_limit_trips(manager):
    manager.config.max_orders_per_minute = 2
    manager.register_order()
    manager.register_order()
    with pytest.raises(RiskViolation) as excinfo:
        manager.check_limits()
    assert excinfo.value.rule == "max_orders_per_minute"


def test_apply_fill_accounting_buy_then_sell(manager, portfolio):
    manager.apply_fill(
        Fill(order_client_id="1", token_id="TOK", side=Side.BUY, price=Decimal("0.50"), size=Decimal("10"))
    )
    position = portfolio.positions["TOK"]
    assert position.size == Decimal("10")
    assert position.avg_price == Decimal("0.50")
    assert portfolio.cash == Decimal("995.00")

    manager.apply_fill(
        Fill(order_client_id="2", token_id="TOK", side=Side.SELL, price=Decimal("0.60"), size=Decimal("10"))
    )
    position = portfolio.positions["TOK"]
    assert position.size == Decimal("0")
    assert portfolio.realized_pnl == Decimal("1.0")
    assert portfolio.cash == Decimal("1001.00")


def test_apply_fill_accounting_average_price(manager, portfolio):
    manager.apply_fill(
        Fill(order_client_id="1", token_id="TOK", side=Side.BUY, price=Decimal("0.40"), size=Decimal("10"))
    )
    manager.apply_fill(
        Fill(order_client_id="2", token_id="TOK", side=Side.BUY, price=Decimal("0.60"), size=Decimal("10"))
    )
    position = portfolio.positions["TOK"]
    assert position.size == Decimal("20")
    assert position.avg_price == Decimal("0.50")
    assert portfolio.cash == Decimal("990.00")


def test_short_cover_realises_pnl(manager, portfolio):
    manager.apply_fill(
        Fill(order_client_id="1", token_id="TOK", side=Side.SELL, price=Decimal("0.50"), size=Decimal("10"))
    )
    manager.apply_fill(
        Fill(order_client_id="2", token_id="TOK", side=Side.BUY, price=Decimal("0.40"), size=Decimal("10"))
    )
    assert portfolio.realized_pnl == Decimal("1.0")
    assert portfolio.positions["TOK"].size == Decimal("0")
