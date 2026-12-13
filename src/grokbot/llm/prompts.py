"""Prompt assembly for the Grok decision layer.

The model is asked to act as a *trade analyst*: it explains what it sees and
proposes an action, while deterministic risk code decides whether the
proposal may be executed.  The prompt therefore states the hard rules
(never place orders, always answer with one JSON object, stop-loss required
for directional actions, HOLD when uncertain).
"""
from __future__ import annotations

import json
from typing import Any

#: Maximum number of candles injected into the prompt.
MAX_CANDLES = 20

#: Maximum number of news items injected into the prompt.
MAX_NEWS = 10

#: Context keys that are copied into the prompt.
SUPPORTED_KEYS = (
    "symbol",
    "price",
    "bid",
    "ask",
    "spread_pct",
    "indicators",
    "position",
    "portfolio",
    "candles",
    "news",
    "sentiment",
    "recent_decisions",
)

#: Keys whose float values are rendered as strings (prices).
PRICE_KEYS = frozenset(
    {
        "price",
        "bid",
        "ask",
        "last",
        "open",
        "high",
        "low",
        "close",
        "entry_price",
        "avg_price",
        "mark_price",
        "stop_loss",
        "take_profit",
    }
)

DEFAULT_SYSTEM_PROMPT: str = (
    "You are the trade analyst of a risk-controlled trading bot.\n"
    "You never place, modify or cancel orders; deterministic risk code executes your proposals.\n"
    "Always answer with a single JSON object that matches the trading_decision schema "
    "(action, symbol, confidence, position_percent, stop_loss, take_profit, rationale, "
    "time_horizon) and nothing else.\n"
    "BUY, SELL and CLOSE proposals require a stop_loss; HOLD and ADJUST_SL_TP do not.\n"
    "ADJUST_SL_TP re-prices the protective levels of an OPEN position: write the new "
    "stop_loss and/or take_profit and leave a level you do not want to change at null "
    "(null means 'unchanged', never 'remove the protection'). The adjustment may only "
    "tighten the protection: never move the stop loss away from the price and never move "
    "the take profit further away.\n"
    "position_percent is the size of the position as a PERCENTAGE of the bankroll: "
    "write 3 for three percent, never 0.03 for three percent; the allowed range is 0 to 100.\n"
    "confidence is a FRACTION between 0 and 1: write 0.62 for 62 percent, never 62; "
    "the allowed range is 0 to 1.\n"
    "Be conservative: keep position_percent small (1 to 5 percent is typical), "
    "never exceed the supplied risk limits, and do not invent data that is missing from the "
    "context.\n"
    "When the signal is weak or the data is ambiguous, return HOLD with low confidence.\n"
    "Do not include markdown fences, comments or extra keys."
)


def _render_value(key: str, value: Any) -> Any:
    """Render a single value, turning prices into strings."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        if key in PRICE_KEYS:
            return repr(float(value))
        return value
    if isinstance(value, dict):
        # Keys are stringified so non-serialisable keys cannot break the dump.
        return {str(k): _render_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_render_value(key, item) for item in value]
    return value


def _truncate(items: list[Any], limit: int) -> list[Any]:
    """Keep at most the last ``limit`` items."""
    if len(items) <= limit:
        return list(items)
    return list(items[-limit:])


def _news_keys(item: Any) -> set[tuple[Any, ...]]:
    """Return the identity keys of one news item.

    Two items are the same when they share an ``id``, a ``url`` or a
    ``(source, title)`` pair.  Items without any of those fields fall back to
    their full content.
    """
    if not isinstance(item, dict):
        return {("content", json.dumps(item, sort_keys=True, default=str))}
    keys: set[tuple[Any, ...]] = set()
    if item.get("id") is not None:
        keys.add(("id", str(item["id"])))
    if item.get("url") is not None:
        keys.add(("url", str(item["url"])))
    source = item.get("source")
    title = item.get("title")
    if source is not None or title is not None:
        keys.add(("source_title", str(source), str(title)))
    if not keys:
        keys.add(("content", json.dumps(item, sort_keys=True, default=str)))
    return keys


def dedupe_news(items: list[Any]) -> list[Any]:
    """Drop duplicated news items while preserving the original order."""
    seen: set[tuple[Any, ...]] = set()
    unique: list[Any] = []
    for item in items:
        keys = _news_keys(item)
        if keys & seen:
            continue
        seen |= keys
        unique.append(item)
    return unique


def build_system_prompt(base: str, price_band_pct: float) -> str:
    """Append the stop-loss band constraint to ``base``.

    Args:
        base: The base system prompt; its content is kept intact.
        price_band_pct: Maximum stop-loss distance as a fraction of the price
            (``0.02`` means 2%).

    Returns:
        The base prompt with the band instruction appended.
    """
    percent = round(float(price_band_pct) * 100.0, 4)
    band = (
        f"The stop-loss distance must stay within {percent:g}% of the current price "
        f"(at most {percent:g}% away from the last price in either direction); "
        "never propose a stop-loss outside that band."
    )
    return f"{base.rstrip()}\n{band}"


def render_context(context: dict[str, Any]) -> str:
    """Serialise the market context compactly for the prompt.

    Only the supported keys are included, long lists are truncated and prices
    are rendered as strings so the model cannot lose precision.

    Args:
        context: Raw market/state context.

    Returns:
        A compact JSON string.
    """
    if not context:
        return "{}"
    payload: dict[str, Any] = {}
    for key in SUPPORTED_KEYS:
        if key not in context:
            continue
        value = context[key]
        if key == "candles" and isinstance(value, (list, tuple)):
            value = _truncate(list(value), MAX_CANDLES)
        elif key == "news" and isinstance(value, (list, tuple)):
            value = _truncate(list(value), MAX_NEWS)
        payload[key] = _render_value(key, value)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def build_messages(
    symbol: str,
    context: dict[str, Any],
    news: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Assemble the chat messages for a single decision request.

    Args:
        symbol: Market symbol under analysis.
        context: Market/state context.
        news: Optional news items merged into the context.

    Returns:
        A list of chat messages (system + user).
    """
    merged = dict(context or {})
    if news:
        items = list(merged.get("news") or []) + list(news)
        merged["news"] = _truncate(dedupe_news(items), MAX_NEWS)
    rendered = render_context(merged)
    user_content = f"Symbol: {symbol}\nMarket context:\n{rendered}"
    return [
        {"role": "system", "content": DEFAULT_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


__all__ = [
    "DEFAULT_SYSTEM_PROMPT",
    "MAX_CANDLES",
    "MAX_NEWS",
    "SUPPORTED_KEYS",
    "build_messages",
    "build_system_prompt",
    "dedupe_news",
    "render_context",
]
