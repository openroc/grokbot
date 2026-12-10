"""Kill switch state.

The kill switch is a *file* so that an operator can stop a running bot from
another shell (or from a chat message) without restarting it.  The trading
loop reads the file on every cycle, so engaging the switch takes effect
within one polling interval.

File format (JSON)::

    {"engaged": true, "reason": "manual stop", "timestamp": 1730000000.0}
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .logging_setup import get_logger

logger = get_logger("killswitch")

#: Default location of the kill-switch file.
DEFAULT_PATH = Path("data/kill_switch.json")


@dataclass
class KillSwitchState:
    """Contents of the kill-switch file."""

    engaged: bool = False
    reason: str = ""
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serialisable representation."""
        return {
            "engaged": self.engaged,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "KillSwitchState":
        """Build a state from a decoded JSON object.

        A malformed or missing timestamp falls back to ``0.0`` instead of
        raising: a broken timestamp must never take the trading loop down.
        """
        raw_timestamp = data.get("timestamp")
        try:
            timestamp = float(raw_timestamp) if raw_timestamp is not None else 0.0
        except (TypeError, ValueError):
            timestamp = 0.0
        return cls(
            engaged=bool(data.get("engaged", False)),
            reason=str(data.get("reason", "")),
            timestamp=timestamp,
        )


def read_state(path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Read the kill-switch file.

    A *missing* file means "not engaged" - the bot must still start when the
    file does not exist yet.  A file that exists but cannot be understood
    (invalid JSON, not an object, invalid values) means the opposite: the
    switch is engaged.  Failing open would silently resume trading while the
    operator believes the bot is stopped, so a broken file stops the bot.
    """
    file_path = Path(path)
    if not file_path.exists():
        return KillSwitchState()
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"expected a JSON object, got {type(data).__name__}")
        return KillSwitchState.from_dict(data)
    except (OSError, ValueError, TypeError) as exc:
        reason = f"kill switch file unreadable ({exc}); failing safe"
        logger.error("%s: %s", reason, file_path)
        return KillSwitchState(engaged=True, reason=reason, timestamp=time.time())


def write_state(state: KillSwitchState, path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Write the kill-switch file atomically.

    The payload is written to a temporary file in the same directory and then
    moved into place with :func:`os.replace`, so a crash mid-write can never
    leave a truncated (unparseable) file behind.
    """
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state.to_dict(), indent=2)
    handle, tmp_name = tempfile.mkstemp(
        dir=str(file_path.parent), prefix=f".{file_path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, file_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return state


def engage(reason: str = "manual stop", path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Engage the kill switch."""
    state = KillSwitchState(engaged=True, reason=reason, timestamp=time.time())
    write_state(state, path)
    logger.error("kill switch engaged: %s", reason)
    return state


def release(path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Release the kill switch."""
    state = KillSwitchState(engaged=False, reason="", timestamp=time.time())
    write_state(state, path)
    logger.warning("kill switch released")
    return state


def toggle(path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Toggle the kill switch and return the new state."""
    current = read_state(path)
    if current.engaged:
        return release(path)
    return engage("manual toggle", path)


__all__ = [
    "DEFAULT_PATH",
    "KillSwitchState",
    "engage",
    "read_state",
    "release",
    "toggle",
    "write_state",
]
