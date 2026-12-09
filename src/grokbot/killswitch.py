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
        """Build a state from a decoded JSON object."""
        return cls(
            engaged=bool(data.get("engaged", False)),
            reason=str(data.get("reason", "")),
            timestamp=float(data.get("timestamp") or 0.0),
        )


def read_state(path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Read the kill-switch file.

    A missing or unreadable file means "not engaged" - the bot must still
    start when the file does not exist yet.
    """
    file_path = Path(path)
    if not file_path.exists():
        return KillSwitchState()
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("could not read kill switch file %s: %s", file_path, exc)
        return KillSwitchState()
    if not isinstance(data, dict):
        return KillSwitchState()
    return KillSwitchState.from_dict(data)


def write_state(state: KillSwitchState, path: str | Path = DEFAULT_PATH) -> KillSwitchState:
    """Write the kill-switch file."""
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")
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
