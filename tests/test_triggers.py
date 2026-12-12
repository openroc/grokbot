"""Trigger gate: when is the model allowed to think?"""
from __future__ import annotations

from grokbot.config import TriggerConfig
from grokbot.triggers import TriggerGate


def make_gate(**overrides) -> TriggerGate:
    config = TriggerConfig(
        interval_s=60.0,
        event_price_move_pct=0.03,
        event_atr_spike=2.0,
        event_news=True,
        min_eval_interval_s=10.0,
        max_evaluations_per_hour=5,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    clock = {"t": 1000.0}
    gate = TriggerGate(config, clock=lambda: clock["t"])
    gate.clock_state = clock  # type: ignore[attr-defined]
    return gate


def test_first_evaluation_triggers():
    gate = make_gate()
    verdict = gate.should_evaluate("BTCUSDT", price=100.0)
    assert verdict.triggered
    assert verdict.family == "timer"


def test_debounce_suppresses_a_second_evaluation():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT")
    verdict = gate.should_evaluate("BTCUSDT", price=100.0)
    assert not verdict.triggered
    assert "debounce" in verdict.reason


def test_price_move_triggers_after_the_debounce():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT")
    gate.note_price("BTCUSDT", 100.0)
    gate.clock_state["t"] += 11  # type: ignore[attr-defined]
    verdict = gate.should_evaluate("BTCUSDT", price=105.0)
    assert verdict.triggered
    assert verdict.family == "price"


def test_news_triggers_an_evaluation():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT")
    gate.note_price("BTCUSDT", 100.0)
    gate.clock_state["t"] += 11  # type: ignore[attr-defined]
    verdict = gate.should_evaluate("BTCUSDT", price=100.0, news_keys=["https://news.test/a"])
    assert verdict.triggered
    assert verdict.family == "news"


def test_an_already_seen_news_item_does_not_trigger_again():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT", news_keys=["https://news.test/a"])
    gate.note_price("BTCUSDT", 100.0)
    gate.clock_state["t"] += 11  # type: ignore[attr-defined]
    verdict = gate.should_evaluate("BTCUSDT", price=100.0, news_keys=["https://news.test/a"])
    assert not verdict.triggered


def test_hourly_budget_is_enforced():
    gate = make_gate(max_evaluations_per_hour=2)
    for _ in range(2):
        assert gate.should_evaluate("BTCUSDT", price=100.0).triggered
        gate.mark_evaluated("BTCUSDT")
        gate.clock_state["t"] += 61  # type: ignore[attr-defined]
    verdict = gate.should_evaluate("BTCUSDT", price=100.0)
    assert not verdict.triggered
    assert "budget" in verdict.reason


def test_disabled_gate_never_triggers():
    gate = make_gate(enabled=False)
    assert not gate.should_evaluate("BTCUSDT", price=100.0).triggered


def test_stats_count_evaluations_and_suppressions():
    gate = make_gate()
    gate.should_evaluate("BTCUSDT", price=100.0)
    gate.mark_evaluated("BTCUSDT")
    gate.should_evaluate("BTCUSDT", price=100.0)  # debounced
    stats = gate.stats()
    assert stats["total_evaluations"] == 1
    assert stats["total_suppressed"] == 1
    assert stats["symbols"]["BTCUSDT"]["evaluations"] == 1
