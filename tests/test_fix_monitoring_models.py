"""Regression tests for the low-severity fixes.

Covered defects:

* **Low 1** - the audit store must be usable from several threads.
* **Low 2** - an error storm must raise a single alert, not one per error.
* **Low 3** - an unmarked position must not be worth zero.
"""
from __future__ import annotations

import threading
from decimal import Decimal

from grokbot.audit import AuditStore, SystemEvent
from grokbot.models import Position
from grokbot.monitoring import ALERT_KIND_ERROR_RATE, ErrorMonitor


# ---------------------------------------------------------------------------
# Low 1 - thread safety of the audit store
# ---------------------------------------------------------------------------
def test_audit_store_accepts_writes_from_several_threads(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))

    def worker(index: int) -> None:
        for step in range(10):
            store.log_event(
                SystemEvent(event_id=f"e{index}-{step}", kind="tick", message="heartbeat")
            )

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert store.counts()["system_events"] == 40
    store.close()


# ---------------------------------------------------------------------------
# Low 2 - one alert per error storm
# ---------------------------------------------------------------------------
def test_error_storm_raises_exactly_one_alert():
    alerts = []
    monitor = ErrorMonitor(threshold=10, window_s=60, on_alert=alerts.append)
    for index in range(10):
        monitor.record_error("api", str(index))
    assert len(alerts) == 1
    assert alerts[0].kind == ALERT_KIND_ERROR_RATE


def test_more_errors_in_the_same_window_do_not_alert_again():
    alerts = []
    monitor = ErrorMonitor(threshold=3, window_s=60, on_alert=alerts.append)
    for index in range(25):
        monitor.record_error("api", str(index))
    assert len(alerts) == 1


def test_a_new_alert_is_raised_after_the_window_slides(monkeypatch):
    import grokbot.monitoring as monitoring_module

    clock = {"t": 1000.0}
    monkeypatch.setattr(monitoring_module.time, "time", lambda: clock["t"])
    alerts = []
    monitor = ErrorMonitor(threshold=2, window_s=10, on_alert=alerts.append)
    monitor.record_error("api", "1")
    monitor.record_error("api", "2")
    assert len(alerts) == 1

    clock["t"] += 100  # the storm leaves the sliding window
    monitor.record_error("api", "3")
    assert len(alerts) == 1
    monitor.record_error("api", "4")
    assert len(alerts) == 2


def test_record_success_resets_the_alert_deduplication():
    alerts = []
    monitor = ErrorMonitor(threshold=2, window_s=60, on_alert=alerts.append)
    monitor.record_error("api", "1")
    monitor.record_error("api", "2")
    assert len(alerts) == 1
    monitor.record_success()
    monitor.record_error("api", "3")
    monitor.record_error("api", "4")
    assert len(alerts) == 2


# ---------------------------------------------------------------------------
# Low 3 - an unmarked position is not worth zero
# ---------------------------------------------------------------------------
def test_unmarked_position_is_valued_at_the_entry_price():
    position = Position(token_id="TOK", size=Decimal("2"), avg_price=Decimal("10"))
    assert position.last_mark is None
    assert position.market_value == Decimal("20")


def test_marked_position_uses_the_mark():
    position = Position(token_id="TOK", size=Decimal("2"), avg_price=Decimal("10"))
    position.last_mark = Decimal("12")
    assert position.market_value == Decimal("24")
