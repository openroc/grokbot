"""Kill switch: the operator's emergency stop."""
from __future__ import annotations

import json

from grokbot.killswitch import engage, read_state, release, toggle, write_state


def test_default_state_is_released(tmp_path):
    state = read_state(tmp_path / "kill_switch.json")
    assert state.engaged is False


def test_engage_and_release(tmp_path):
    path = tmp_path / "kill_switch.json"
    state = engage("broker outage", path)
    assert state.engaged is True
    assert state.reason == "broker outage"

    state = read_state(path)
    assert state.engaged is True

    state = release(path)
    assert state.engaged is False


def test_toggle_flips_the_state(tmp_path):
    path = tmp_path / "kill_switch.json"
    assert toggle(path).engaged is True
    assert toggle(path).engaged is False


def test_state_is_persisted_as_json(tmp_path):
    path = tmp_path / "kill_switch.json"
    engage("test", path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["engaged"] is True
    assert payload["reason"] == "test"


def test_missing_file_is_not_an_error(tmp_path):
    state = read_state(tmp_path / "does_not_exist.json")
    assert state.engaged is False
    assert state.reason == ""


def test_write_state_roundtrip(tmp_path):
    path = tmp_path / "kill_switch.json"
    state = engage("x", path)
    written = write_state(state, path)
    assert written.engaged is True
    assert read_state(path).engaged is True
