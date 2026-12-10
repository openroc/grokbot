"""Regression tests for the kill-switch file (H4).

The kill switch must fail *closed*: a file that exists but cannot be parsed
has to stop the bot, and writes must be atomic so a crash cannot leave a
truncated file behind.
"""
from __future__ import annotations

import json

from grokbot.killswitch import KillSwitchState, engage, read_state, release, write_state


def test_missing_file_is_not_engaged(tmp_path):
    state = read_state(tmp_path / "kill_switch.json")
    assert state.engaged is False
    assert state.reason == ""


def test_malformed_timestamp_does_not_raise(tmp_path):
    path = tmp_path / "kill_switch.json"
    path.write_text(json.dumps({"engaged": True, "timestamp": "2026-12-10"}), encoding="utf-8")
    state = read_state(path)
    # The timestamp is unusable, but the switch must still be readable.
    assert state.engaged is True
    assert state.timestamp == 0.0


def test_invalid_json_fails_closed(tmp_path):
    path = tmp_path / "kill_switch.json"
    path.write_text("{not json", encoding="utf-8")
    state = read_state(path)
    assert state.engaged is True
    assert "unreadable" in state.reason


def test_non_object_json_fails_closed(tmp_path):
    path = tmp_path / "kill_switch.json"
    path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    state = read_state(path)
    assert state.engaged is True
    assert "unreadable" in state.reason


def test_truncated_json_fails_closed(tmp_path):
    """A crash during a non-atomic write leaves a truncated file."""
    path = tmp_path / "kill_switch.json"
    path.write_text('{"engaged": true, "reason": "manual st', encoding="utf-8")
    state = read_state(path)
    assert state.engaged is True


def test_write_state_roundtrips_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "kill_switch.json"
    state = write_state(KillSwitchState(engaged=True, reason="x", timestamp=1.0), path)
    assert state.engaged is True
    assert read_state(path).engaged is True
    assert read_state(path).reason == "x"
    # The atomic write must not leave a temporary file behind.
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != path.name]
    assert leftovers == []


def test_engage_and_release_are_atomic(tmp_path):
    path = tmp_path / "kill_switch.json"
    engage("broker outage", path)
    assert read_state(path).engaged is True
    release(path)
    assert read_state(path).engaged is False
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != path.name]
    assert leftovers == []
