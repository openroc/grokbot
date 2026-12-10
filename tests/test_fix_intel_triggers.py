"""Regression tests for the indicator, news, trigger and backtest fixes.

Covered defects:

* **H7** - a candle whose ``high``/``low``/``volume`` is ``None`` must not
  abort the whole indicator computation.
* **H8** - the news relevance of a *real trading pair* (``BTCUSDT``) must not
  be stuck at zero.
* **M7** - the price-move trigger must compare the current price with the
  price of roughly 60 seconds ago, not with the previous cycle.
* **M9** - the backtest report must distinguish strategy signals from
  protective exits and must report a real ``exposure_ratio``.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from grokbot.config import TriggerConfig
from grokbot.features.indicators import compute_indicators
from grokbot.intel.news import NewsItem, relevance
from grokbot.models import BookLevel, OrderBook
from grokbot.simulation.backtest import BacktestEngine
from grokbot.strategy.base import Action, Signal, Strategy
from grokbot.triggers import TriggerGate


# ---------------------------------------------------------------------------
# H7 - indicators with missing high/low/volume
# ---------------------------------------------------------------------------
def _candles(count: int = 30, *, missing_fields: bool = False) -> list[dict[str, float | None]]:
    """Build a candle series, optionally with ``None`` high/low/volume."""
    candles: list[dict[str, float | None]] = []
    for index in range(count):
        close = 100.0 + index
        candle: dict[str, float | None] = {"close": close}
        if missing_fields:
            candle["high"] = None
            candle["low"] = None
            candle["volume"] = None
        else:
            candle["high"] = close + 1.0
            candle["low"] = close - 1.0
            candle["volume"] = 100.0 + index
        candles.append(candle)
    return candles


def test_indicators_survive_none_high_low_and_volume():
    """A ``None`` high/low/volume must not raise and must not empty the result."""
    result = compute_indicators(_candles(30, missing_fields=True))
    assert result, "the indicator set must not be empty"
    # The fallback is the close price, so the averages stay usable.
    assert result["sma_20"] == pytest.approx(119.5)
    assert result["ema_20"] == pytest.approx(119.5, abs=3.0)
    # high == low == close: the true range is the close-to-close change.
    assert result["atr_14"] == pytest.approx(1.0)
    assert 0.0 <= result["rsi_14"] <= 100.0


def test_indicators_match_the_complete_candles():
    """The same series with real OHLCV values still computes normally."""
    result = compute_indicators(_candles(30))
    assert result["sma_20"] == pytest.approx(119.5)
    assert result["atr_14"] == pytest.approx(2.0)


def test_indicators_tolerate_a_single_broken_candle():
    """One broken candle must not abort the whole computation."""
    candles = _candles(30)
    candles[10]["high"] = None
    candles[10]["low"] = "not-a-number"
    candles[10]["volume"] = None
    result = compute_indicators(candles)
    assert result["sma_20"] == pytest.approx(119.5)


# ---------------------------------------------------------------------------
# H8 - news relevance for real trading pairs
# ---------------------------------------------------------------------------
def test_news_relevance_matches_the_base_ticker_of_a_pair():
    item = NewsItem(id="n1", title="Bitcoin surges past its previous high")
    assert relevance(item, ["BTCUSDT"]) > 0.0
    assert relevance(item, ["BTC"]) > 0.0
    assert relevance(item, ["ETHUSDT"]) == 0.0


def test_news_relevance_handles_several_quote_currencies():
    item = NewsItem(id="n2", title="Ethereum network activity is rising")
    for symbol in ("ETHUSDT", "ETHBUSD", "ETHUSDC", "ETHUSD"):
        assert relevance(item, [symbol]) > 0.0, symbol


def test_news_relevance_keeps_unrelated_items_at_zero():
    item = NewsItem(id="n3", title="Local council approves a new parking garage")
    assert relevance(item, ["BTCUSDT"]) == 0.0


# ---------------------------------------------------------------------------
# M7 - price-move trigger uses the ~60 s baseline
# ---------------------------------------------------------------------------
def _gate(clock: dict[str, float]) -> TriggerGate:
    return TriggerGate(
        TriggerConfig(
            interval_s=3600.0,  # the timer family must not interfere
            event_price_move_pct=0.03,
            min_eval_interval_s=10.0,
        ),
        clock=lambda: clock["t"],
    )


def test_price_move_is_measured_against_the_sixty_second_baseline():
    clock = {"t": 1000.0}
    gate = _gate(clock)
    symbol = "BTCUSDT"

    gate.note_price(symbol, 100.0)
    first = gate.should_evaluate(symbol, price=100.0)
    assert first.triggered and first.family == "timer"
    gate.mark_evaluated(symbol)

    clock["t"] = 1010.0
    gate.note_price(symbol, 100.0)  # the sample the baseline is taken from
    clock["t"] = 1060.0
    gate.note_price(symbol, 103.5)  # the newest sample: 0 % against the last price
    clock["t"] = 1070.0

    verdict = gate.should_evaluate(symbol, price=103.5)
    assert verdict.triggered
    assert verdict.family == "price"
    assert "3.50%" in verdict.reason


def test_small_move_inside_the_window_does_not_trigger():
    clock = {"t": 1000.0}
    gate = _gate(clock)
    symbol = "BTCUSDT"

    gate.note_price(symbol, 100.0)
    gate.should_evaluate(symbol, price=100.0)
    gate.mark_evaluated(symbol)

    clock["t"] = 1010.0
    gate.note_price(symbol, 100.0)
    clock["t"] = 1070.0

    verdict = gate.should_evaluate(symbol, price=101.0)
    assert not verdict.triggered


def test_price_history_keeps_every_sample():
    clock = {"t": 1000.0}
    gate = _gate(clock)
    gate.note_price("BTCUSDT", 100.0)
    clock["t"] = 1001.0
    gate.note_price("BTCUSDT", 100.5)
    state = gate.state("BTCUSDT")
    assert len(state.price_history) == 2
    assert state.last_price == 100.5


# ---------------------------------------------------------------------------
# M9 - the backtest report has the right meaning
# ---------------------------------------------------------------------------
class _OneShotBuyStrategy(Strategy):
    """Buys once at the first book and stays flat afterwards."""

    name = "one_shot_buy"

    def on_book(self, context):  # noqa: ANN001 - strategy hook
        position = context.portfolio.positions.get(context.book.token_id)
        if position is not None and position.size > 0:
            return Signal(
                action=Action.HOLD,
                token_id=context.book.token_id,
                reason="already in the market",
            )
        return Signal(
            action=Action.BUY,
            token_id=context.book.token_id,
            price=context.book.best_ask,
            confidence=1.0,
            reason="test entry",
            strategy="one_shot_buy",
        )


def _locked_book(price: str, token_id: str = "TOK") -> OrderBook:
    """Build a book whose best bid and best ask are the same price.

    A locked book lets both sides fill at the mid price, which is what the
    synthetic scenario below needs.
    """
    book = OrderBook(token_id=token_id)
    level_price = Decimal(price)
    for level in range(5):
        book.bids.append(
            BookLevel(price=level_price - Decimal("0.01") * level, size=Decimal("500"))
        )
        book.asks.append(
            BookLevel(price=level_price + Decimal("0.01") * level, size=Decimal("500"))
        )
    return book


def test_backtest_report_separates_strategy_signals_from_protective_exits(settings):
    """One filled strategy signal, one stop-loss exit, and a real exposure."""
    books = [_locked_book("10.00"), _locked_book("8.50")]
    result = BacktestEngine(settings, _OneShotBuyStrategy(), seed=3).run(books)

    assert result.books_processed == 2

    # The strategy produced exactly one actionable signal and it filled.
    assert result.strategy_signals == 1
    assert result.strategy_signals_actionable == 1

    # The legacy names carry the same (correct) meaning.
    assert result.signals_generated == result.strategy_signals
    assert result.signals_actionable == result.strategy_signals_actionable

    # The stop-loss exit is counted separately - it is not a strategy signal.
    assert result.protective_exits == 1
    assert result.signals_actionable == 1
    assert len(result.orders) == 2
    assert result.orders[-1].ok, "the protective exit must have been filled"

    # The protective exit really closed the position at a loss.
    assert len(result.trades) == 1
    assert result.trades[0].pnl == pytest.approx(-30.0)
    assert result.equity_curve[-1] == pytest.approx(970.0)

    # The exposure is a ratio of gross position value to equity.
    assert 0.0 < result.metrics.exposure_ratio < 1.0
    assert result.metrics.exposure_ratio == pytest.approx(0.1, rel=0.05)

    summary = result.summary()
    assert summary["strategy_signals"] == 1
    assert summary["strategy_signals_actionable"] == 1
    assert summary["protective_exits"] == 1
    assert summary["signals_actionable"] == 1


def test_backtest_exposure_reflects_the_open_position(settings):
    """The exposure ratio follows the position that is actually open."""
    books = [_locked_book("10.00")]
    result = BacktestEngine(settings, _OneShotBuyStrategy(), seed=3).run(books)
    assert result.strategy_signals == 1
    assert result.strategy_signals_actionable == 1
    assert result.protective_exits == 0
    assert result.metrics.exposure_ratio == pytest.approx(0.2, rel=0.05)
