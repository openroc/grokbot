"""Audit store: writes, reads, filtering and persistence."""
from __future__ import annotations

from grokbot.audit import (
    AIDecisionLog,
    AuditStore,
    OrderRecord,
    RiskEvaluation,
    SystemEvent,
)


def test_entries_round_trip(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_decision(
        AIDecisionLog(
            decision_id="d1",
            timestamp=1000.0,
            symbol="BTCUSDT",
            model_name="grok-4.7",
            prompt_version="v2",
            input_summary="summary",
            raw_response="raw",
            action="BUY",
            latency_s=1.25,
            prompt_tokens=10,
            completion_tokens=20,
            trace_id="t1",
        )
    )
    store.log_risk(
        RiskEvaluation(
            decision_id="d1",
            passed=False,
            rejected_reasons=["max_position", "min_confidence"],
            approved_qty=0.5,
            approved_leverage=2.0,
            timestamp=1001.0,
        )
    )
    store.log_order(
        OrderRecord(
            client_order_id="c1",
            exchange_order_id="e1",
            symbol="BTCUSDT",
            side="BUY",
            order_type="LIMIT",
            qty=0.5,
            price=100.0,
            status="FILLED",
            filled_qty=0.5,
            avg_fill_price=99.5,
            pnl=1.5,
            timestamp=1002.0,
        )
    )
    store.log_event(
        SystemEvent(
            event_id="ev1",
            timestamp=1003.0,
            kind="startup",
            message="bot started",
            context={"mode": "paper"},
        )
    )

    decisions = store.decisions()
    assert len(decisions) == 1
    assert decisions[0]["decision_id"] == "d1"
    assert decisions[0]["symbol"] == "BTCUSDT"
    assert decisions[0]["action"] == "BUY"
    assert decisions[0]["model_name"] == "grok-4.7"
    assert decisions[0]["prompt_tokens"] == 10

    risks = store.risk_evaluations()
    assert len(risks) == 1
    assert risks[0]["decision_id"] == "d1"
    assert risks[0]["passed"] == 0
    assert "max_position" in risks[0]["rejected_reasons"]

    orders = store.orders()
    assert len(orders) == 1
    assert orders[0]["client_order_id"] == "c1"
    assert orders[0]["status"] == "FILLED"
    assert orders[0]["qty"] == 0.5

    events = store.events()
    assert len(events) == 1
    assert events[0]["event_id"] == "ev1"
    assert events[0]["kind"] == "startup"

    store.close()


def test_counts_reflect_inserted_rows(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    assert store.counts() == {
        "decisions": 0,
        "risk_evaluations": 0,
        "orders": 0,
        "system_events": 0,
    }
    store.log_decision(
        AIDecisionLog(decision_id="d1", timestamp=1.0, symbol="BTCUSDT", model_name="grok")
    )
    store.log_decision(
        AIDecisionLog(decision_id="d2", timestamp=2.0, symbol="ETHUSDT", model_name="grok")
    )
    store.log_order(OrderRecord(client_order_id="c1"))
    assert store.counts()["decisions"] == 2
    assert store.counts()["orders"] == 1
    assert store.counts()["risk_evaluations"] == 0
    assert store.counts()["system_events"] == 0
    store.close()


def test_decisions_filter_by_symbol_and_order_by_timestamp(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_decision(
        AIDecisionLog(decision_id="d1", timestamp=100.0, symbol="BTCUSDT", model_name="grok")
    )
    store.log_decision(
        AIDecisionLog(decision_id="d2", timestamp=200.0, symbol="ETHUSDT", model_name="grok")
    )
    store.log_decision(
        AIDecisionLog(decision_id="d3", timestamp=300.0, symbol="BTCUSDT", model_name="grok")
    )
    filtered = store.decisions(symbol="BTCUSDT")
    assert [row["decision_id"] for row in filtered] == ["d3", "d1"]
    assert all(row["symbol"] == "BTCUSDT" for row in filtered)
    assert len(store.decisions()) == 3
    assert len(store.decisions(limit=1)) == 1
    store.close()


def test_store_survives_reopening(tmp_path):
    path = str(tmp_path / "nested" / "dir" / "audit.sqlite")
    store = AuditStore(path)
    store.log_decision(
        AIDecisionLog(decision_id="d1", timestamp=1.0, symbol="BTCUSDT", model_name="grok")
    )
    store.close()

    reopened = AuditStore(path)
    rows = reopened.decisions()
    assert len(rows) == 1
    assert rows[0]["decision_id"] == "d1"
    reopened.close()


def test_rows_are_plain_dicts(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_order(OrderRecord(client_order_id="c1", symbol="BTCUSDT"))
    row = store.orders()[0]
    assert type(row) is dict
    store.close()
