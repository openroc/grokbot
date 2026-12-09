"""Tests for the feature layer: technical indicators computed from candles."""
from __future__ import annotations

import math

import pytest

from grokbot.features.indicators import (
    atr,
    compute_indicators,
    ema,
    macd,
    realized_volatility,
    rsi,
    sma,
    volume_zscore,
)


def test_sma_returns_mean_of_last_period():
    assert sma([1, 2, 3, 4, 5], 3) == pytest.approx(4.0)
    assert sma([1, 2], 3) is None
    assert sma([], 5) is None


def test_ema_seeds_with_sma_then_smooths():
    values = [1.0, 2.0, 3.0, 4.0, 5.0]
    # seed = SMA(1,2,3) = 2.0, alpha = 2/(3+1) = 0.5
    # 0.5*4 + 0.5*2.0 = 3.0 ; 0.5*5 + 0.5*3.0 = 4.0
    assert ema(values, 3) == pytest.approx(4.0)
    assert ema([1, 2], 3) is None


def test_rsi_of_monotonically_rising_series_is_100():
    closes = [float(value) for value in range(1, 30)]
    assert rsi(closes, 14) == pytest.approx(100.0)


def test_rsi_returns_none_without_enough_data():
    assert rsi([1.0, 2.0, 3.0], 14) is None


def test_macd_returns_expected_keys():
    closes = [float(value) for value in range(1, 80)]
    result = macd(closes)
    assert result is not None
    assert set(result) == {"macd", "signal", "histogram"}
    assert result["histogram"] == pytest.approx(result["macd"] - result["signal"])
    assert macd([1.0, 2.0, 3.0]) is None


def test_atr_on_constant_ranges():
    highs = [11.0] * 20
    lows = [9.0] * 20
    closes = [10.0] * 20
    assert atr(highs, lows, closes, 14) == pytest.approx(2.0)
    assert atr(highs[:5], lows[:5], closes[:5], 14) is None


def test_volume_zscore():
    volumes = [10.0] * 19 + [30.0]
    value = volume_zscore(volumes, 20)
    assert value is not None
    assert value > 2.0
    assert volume_zscore([10.0] * 20, 20) is None
    assert volume_zscore([1.0, 2.0], 20) is None


def test_realized_volatility():
    closes = [100.0 * (1.01 ** index) for index in range(25)]
    value = realized_volatility(closes, 20)
    assert value is not None
    assert value > 0.0
    assert realized_volatility([100.0, 101.0], 20) is None


def _candles(count: int = 60) -> list[dict[str, float]]:
    candles: list[dict[str, float]] = []
    for index in range(count):
        close = 100.0 + index * 0.5
        candles.append(
            {
                "open": close - 0.2,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 1000.0 + index * 10.0,
            }
        )
    return candles


def test_compute_indicators_returns_expected_keys():
    result = compute_indicators(_candles())
    expected = {
        "sma_20",
        "ema_20",
        "rsi_14",
        "macd",
        "macd_signal",
        "macd_hist",
        "atr_14",
        "volume_zscore",
        "realized_vol_20",
    }
    assert expected.issubset(set(result))
    assert math.isfinite(result["sma_20"])
    assert result["macd_hist"] == pytest.approx(result["macd"] - result["macd_signal"])


def test_compute_indicators_on_empty_and_short_input():
    assert compute_indicators([]) == {}
    short = compute_indicators(_candles(5))
    assert "sma_20" not in short
    assert "rsi_14" not in short
