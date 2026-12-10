"""Deterministic technical indicators computed from OHLCV candles.

Pure standard-library implementation: no pandas, no numpy.  Every function
returns ``None`` when there is not enough data instead of raising, so callers
can treat "insufficient history" and "no value" uniformly.
"""
from __future__ import annotations

import math
import statistics
from typing import Mapping, Sequence

from ..logging_setup import get_logger

logger = get_logger("features")

__all__ = [
    "sma",
    "ema",
    "rsi",
    "macd",
    "atr",
    "volume_zscore",
    "realized_volatility",
    "compute_indicators",
]


def _floats(values: Sequence[float]) -> list[float]:
    """Coerce ``values`` to a list of floats."""
    return [float(value) for value in values]


def _number(value: object, fallback: float) -> float:
    """Coerce ``value`` to a float, falling back to ``fallback`` when unusable.

    Market data feeds regularly deliver ``None`` (or a string) for the
    high/low/volume of a candle.  Such a candle must not abort the whole
    indicator computation, so the caller supplies a sane fallback.
    """
    if value is None:
        return fallback
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback


def sma(values: Sequence[float], period: int) -> float | None:
    """Return the simple moving average of the last ``period`` values."""
    if period <= 0:
        return None
    data = _floats(values)
    if len(data) < period:
        return None
    return sum(data[-period:]) / period


def ema(values: Sequence[float], period: int) -> float | None:
    """Return the exponential moving average seeded with the SMA of ``period`` values."""
    if period <= 0:
        return None
    data = _floats(values)
    if len(data) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(data[:period]) / period
    for value in data[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def rsi(closes: Sequence[float], period: int = 14) -> float | None:
    """Return Wilder's RSI in ``[0, 100]`` for ``closes``."""
    if period <= 0:
        return None
    data = _floats(closes)
    if len(data) < period + 1:
        return None

    gains = 0.0
    losses = 0.0
    for index in range(1, period + 1):
        delta = data[index] - data[index - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period

    for index in range(period + 1, len(data)):
        delta = data[index] - data[index - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _ema_series(values: Sequence[float], period: int) -> list[float]:
    """Return the full EMA series seeded with the SMA of the first ``period`` values."""
    data = _floats(values)
    if len(data) < period or period <= 0:
        return []
    alpha = 2.0 / (period + 1.0)
    result = sum(data[:period]) / period
    series = [result]
    for value in data[period:]:
        result = alpha * value + (1.0 - alpha) * result
        series.append(result)
    return series


def macd(
    closes: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> dict[str, float] | None:
    """Return the MACD line, signal line and histogram."""
    if fast <= 0 or slow <= 0 or signal <= 0 or fast >= slow:
        return None
    data = _floats(closes)
    if len(data) < slow + signal:
        return None

    fast_series = _ema_series(data, fast)
    slow_series = _ema_series(data, slow)
    # Align the two series on their trailing values.
    macd_series = [
        fast_value - slow_value
        for fast_value, slow_value in zip(fast_series[len(fast_series) - len(slow_series):], slow_series)
    ]
    signal_value = ema(macd_series, signal)
    if signal_value is None:
        return None
    macd_value = macd_series[-1]
    return {
        "macd": macd_value,
        "signal": signal_value,
        "histogram": macd_value - signal_value,
    }


def atr(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    period: int = 14,
) -> float | None:
    """Return Wilder's average true range."""
    if period <= 0:
        return None
    high_values = _floats(highs)
    low_values = _floats(lows)
    close_values = _floats(closes)
    if not (len(high_values) == len(low_values) == len(close_values)):
        return None
    if len(high_values) < period + 1:
        return None

    true_ranges: list[float] = []
    for index in range(1, len(high_values)):
        prev_close = close_values[index - 1]
        true_ranges.append(
            max(
                high_values[index] - low_values[index],
                abs(high_values[index] - prev_close),
                abs(low_values[index] - prev_close),
            )
        )

    value = sum(true_ranges[:period]) / period
    for true_range in true_ranges[period:]:
        value = (value * (period - 1) + true_range) / period
    return value


def volume_zscore(volumes: Sequence[float], window: int = 20) -> float | None:
    """Return the z-score of the last volume against the trailing ``window``."""
    if window <= 0:
        return None
    data = _floats(volumes)
    if len(data) < window:
        return None
    recent = data[-window:]
    stdev = statistics.pstdev(recent)
    if stdev == 0:
        return None
    mean = sum(recent) / window
    return (data[-1] - mean) / stdev


def realized_volatility(closes: Sequence[float], period: int = 20) -> float | None:
    """Return the stdev of the last ``period`` log returns scaled by ``sqrt(period)``."""
    if period <= 1:
        return None
    data = _floats(closes)
    if len(data) < period + 1:
        return None
    returns: list[float] = []
    for index in range(len(data) - period, len(data)):
        previous = data[index - 1]
        current = data[index]
        if previous <= 0 or current <= 0:
            return None
        returns.append(math.log(current / previous))
    if len(returns) < 2:
        return None
    return statistics.stdev(returns) * math.sqrt(period)


def compute_indicators(candles: Sequence[Mapping[str, float]]) -> dict[str, float]:
    """Compute the standard indicator set from a list of OHLCV candle mappings.

    Values that could not be computed are omitted from the result.  Short or
    empty input yields an empty dict rather than raising.
    """
    closes: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    volumes: list[float] = []
    for candle in candles:
        try:
            close_value = float(candle["close"])
        except (KeyError, TypeError, ValueError):
            continue
        closes.append(close_value)
        highs.append(_number(candle.get("high"), close_value))
        lows.append(_number(candle.get("low"), close_value))
        volumes.append(_number(candle.get("volume"), 0.0))

    result: dict[str, float] = {}
    if not closes:
        logger.debug("compute_indicators: no usable candles")
        return result

    sma_20 = sma(closes, 20)
    if sma_20 is not None:
        result["sma_20"] = sma_20
    ema_20 = ema(closes, 20)
    if ema_20 is not None:
        result["ema_20"] = ema_20
    rsi_14 = rsi(closes, 14)
    if rsi_14 is not None:
        result["rsi_14"] = rsi_14
    macd_values = macd(closes)
    if macd_values is not None:
        result["macd"] = macd_values["macd"]
        result["macd_signal"] = macd_values["signal"]
        result["macd_hist"] = macd_values["histogram"]
    atr_14 = atr(highs, lows, closes, 14)
    if atr_14 is not None:
        result["atr_14"] = atr_14
    zscore = volume_zscore(volumes, 20)
    if zscore is not None:
        result["volume_zscore"] = zscore
    realized = realized_volatility(closes, 20)
    if realized is not None:
        result["realized_vol_20"] = realized
    return result
