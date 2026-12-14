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
        "model_messages": 0,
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
    assert store.counts()["model_messages"] == 0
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


def test_the_model_messages_round_trip(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_model_messages(
        "d1",
        [
            {"role": "system", "content": "be a trader"},
            {"role": "user", "content": "the price is 100"},
            {"role": "assistant", "content": "{\"action\": \"BUY\"}"},
        ],
        timestamp=10.0,
    )
    messages = store.model_messages("d1")
    assert [message["role"] for message in messages] == ["system", "user", "assistant"]
    assert messages[1]["content"] == "the price is 100"
    assert store.model_messages("") == []
    store.close()


def test_the_orders_can_be_filtered_by_symbol(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_order(OrderRecord(client_order_id="c1", symbol="BTCUSDT", side="BUY"))
    store.log_order(OrderRecord(client_order_id="c2", symbol="ETHUSDT", side="BUY"))
    assert len(store.orders(limit=10, symbol="BTCUSDT")) == 1
    assert len(store.orders(limit=10)) == 2
    store.close()


def test_an_order_remembers_its_decision(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_order(OrderRecord(client_order_id="c1", symbol="BTCUSDT", decision_id="d1"))
    assert store.orders(limit=1)[0]["decision_id"] == "d1"
    store.close()


def test_an_old_database_gains_the_decision_column(tmp_path):
    import sqlite3

    path = tmp_path / "audit.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE orders (client_order_id TEXT PRIMARY KEY, symbol TEXT, side TEXT,"
        " qty REAL, filled_qty REAL)"
    )
    conn.commit()
    conn.close()

    store = AuditStore(str(path))
    assert "decision_id" in [row[1] for row in store._conn.execute("PRAGMA table_info(orders)")]
    store.close()


def test_the_risk_verdicts_can_be_read_by_decision_id(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_risk(RiskEvaluation(decision_id="d1", passed=True))
    store.log_risk(RiskEvaluation(decision_id="d2", passed=False, rejected_reasons=["x"]))
    verdicts = store.risk_for(["d1", "d2"])
    assert verdicts["d1"]["passed"] == 1
    assert verdicts["d2"]["passed"] == 0
    assert store.risk_for([]) == {}
    store.close()