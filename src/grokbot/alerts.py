"""Outbound operator alerting (Feishu/Lark, Telegram, Slack).

The notifier is deliberately defensive: alerting must never take the trading
bot down.  Every channel catches its own network errors, logs them and reports
failure through its return value.

``dry_run=True`` (the default) renders the message to the log and skips the
HTTP request entirely, which makes the whole module safe to use in tests and
in offline/simulation mode.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from .config import AlertConfig
from .http import ResilientSession, redact_url
from .logging_setup import get_logger

logger = get_logger("alerts")

SEVERITIES = ("info", "warning", "critical")

TELEGRAM_API = "https://api.telegram.org"


@dataclass
class AlertMessage:
    """A single outbound alert."""

    title: str
    body: str
    severity: str = "info"
    fields: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


class AlertChannel(Protocol):
    """Protocol implemented by every outbound channel."""

    name: str

    def send(self, message: AlertMessage) -> bool:
        """Deliver the message; return True when the channel accepted it."""
        ...


def render_alert(message: AlertMessage) -> str:
    """Render an :class:`AlertMessage` as plain text shared by all channels."""
    severity = message.severity if message.severity in SEVERITIES else "info"
    lines = [f"[{severity.upper()}]"]
    if message.title:
        lines.append(message.title)
    if message.body:
        lines.append(message.body)
    for key, value in (message.fields or {}).items():
        lines.append(f"{key}: {value}")
    return "\n".join(lines)


class _WebhookChannel:
    """Shared plumbing for the webhook-based channels."""

    name = "channel"

    def __init__(
        self,
        url: str,
        *,
        timeout_s: float = 5.0,
        dry_run: bool = True,
        session: ResilientSession | None = None,
    ) -> None:
        self.url = url
        self.timeout_s = timeout_s
        self.dry_run = dry_run
        self._session = session

    # -- helpers -----------------------------------------------------------
    def _get_session(self) -> ResilientSession:
        """Return the injected session, creating a default one on first use."""
        if self._session is None:
            self._session = ResilientSession(timeout_s=self.timeout_s)
        return self._session

    def _post(self, payload: dict[str, Any], text: str) -> bool:
        """Send the payload; never raises."""
        safe_url = redact_url(self.url)
        if self.dry_run:
            logger.info("[dry-run] %s alert -> %s: %s", self.name, safe_url, text)
            return True
        try:
            response = self._get_session().post(self.url, json=payload)
        except Exception as exc:  # pragma: no cover - defensive, network dependent
            logger.warning("%s alert delivery failed: %s", self.name, self._scrub(str(exc)))
            return False
        status = int(getattr(response, "status_code", 200))
        if status >= 400:
            logger.warning("%s alert delivery failed with HTTP %s", self.name, status)
            return False
        logger.info("%s alert delivered (HTTP %s)", self.name, status)
        return True

    def _scrub(self, text: str) -> str:
        """Replace the raw webhook URL (and secrets) inside ``text``."""
        if not text:
            return text
        scrubbed = text.replace(self.url, redact_url(self.url))
        token = getattr(self, "bot_token", "")
        if token:
            scrubbed = scrubbed.replace(token, "***")
        return scrubbed

    def send(self, message: AlertMessage) -> bool:
        """Deliver the message; never raises."""
        raise NotImplementedError


class FeishuChannel(_WebhookChannel):
    """Feishu/Lark custom-bot webhook.

    POSTs ``{"msg_type": "text", "content": {"text": ...}}`` to the webhook URL.
    """

    name: str = "feishu"

    def __init__(
        self,
        webhook: str,
        *,
        timeout_s: float = 5.0,
        dry_run: bool = True,
        session: ResilientSession | None = None,
    ) -> None:
        super().__init__(webhook, timeout_s=timeout_s, dry_run=dry_run, session=session)
        self.webhook = webhook

    def send(self, message: AlertMessage) -> bool:
        """Deliver the message to the Feishu bot; never raises."""
        text = render_alert(message)
        payload = {"msg_type": "text", "content": {"text": text}}
        return self._post(payload, text)


class TelegramChannel(_WebhookChannel):
    """Telegram bot channel.

    POSTs ``{"chat_id": ..., "text": ...}`` to
    ``https://api.telegram.org/bot<token>/sendMessage``.
    """

    name: str = "telegram"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        timeout_s: float = 5.0,
        dry_run: bool = True,
        session: ResilientSession | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        url = f"{TELEGRAM_API}/bot{bot_token}/sendMessage"
        super().__init__(url, timeout_s=timeout_s, dry_run=dry_run, session=session)

    def send(self, message: AlertMessage) -> bool:
        """Deliver the message to the Telegram chat; never raises."""
        text = render_alert(message)
        payload = {"chat_id": self.chat_id, "text": text}
        return self._post(payload, text)


class SlackChannel(_WebhookChannel):
    """Slack incoming-webhook channel.

    POSTs ``{"text": ...}`` to the webhook URL.
    """

    name: str = "slack"

    def __init__(
        self,
        webhook: str,
        *,
        timeout_s: float = 5.0,
        dry_run: bool = True,
        session: ResilientSession | None = None,
    ) -> None:
        super().__init__(webhook, timeout_s=timeout_s, dry_run=dry_run, session=session)
        self.webhook = webhook

    def send(self, message: AlertMessage) -> bool:
        """Deliver the message to Slack; never raises."""
        text = render_alert(message)
        payload = {"text": text}
        return self._post(payload, text)


class Notifier:
    """Fan an alert out to the configured channels.

    Args:
        channels: destinations to notify; failures are tolerated.
        notify_on: event kinds that are forwarded.  ``None`` forwards every kind.
        dry_run: kept for symmetry with the channels; channels carry their own
            ``dry_run`` flag, and :meth:`from_config` propagates this value.
    """

    def __init__(
        self,
        channels: Sequence[AlertChannel] | None = None,
        *,
        notify_on: Sequence[str] | None = None,
        dry_run: bool = True,
    ) -> None:
        self.channels: list[AlertChannel] = list(channels or [])
        self.notify_on: set[str] | None = set(notify_on) if notify_on is not None else None
        self.dry_run = dry_run
        self._sent = 0
        self._failed = 0

    # -- public API --------------------------------------------------------
    def notify(
        self,
        kind: str,
        message: str,
        *,
        title: str = "",
        severity: str = "info",
        fields: Mapping[str, Any] | None = None,
    ) -> bool:
        """Send an alert to every channel; True when at least one accepted it."""
        if self.notify_on is not None and kind not in self.notify_on:
            logger.debug("alert %r skipped (not in notify_on)", kind)
            return False
        if severity not in SEVERITIES:
            logger.debug("unknown severity %r, falling back to 'info'", severity)
            severity = "info"
        alert = AlertMessage(
            title=title,
            body=message,
            severity=severity,
            fields=dict(fields or {}),
        )
        delivered = False
        for channel in self.channels:
            try:
                ok = bool(channel.send(alert))
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("channel %s raised while sending alert: %s", channel, exc)
                ok = False
            if ok:
                self._sent += 1
                delivered = True
            else:
                self._failed += 1
        return delivered

    @classmethod
    def from_config(cls, config: AlertConfig, *, session: ResilientSession | None = None) -> "Notifier":
        """Build a notifier from the alert configuration."""
        channels: list[AlertChannel] = []
        if config.feishu_webhook:
            channels.append(
                FeishuChannel(
                    config.feishu_webhook,
                    timeout_s=config.timeout_s,
                    dry_run=config.dry_run,
                    session=session,
                )
            )
        if config.telegram_bot_token and config.telegram_chat_id:
            channels.append(
                TelegramChannel(
                    config.telegram_bot_token,
                    config.telegram_chat_id,
                    timeout_s=config.timeout_s,
                    dry_run=config.dry_run,
                    session=session,
                )
            )
        if config.slack_webhook:
            channels.append(
                SlackChannel(
                    config.slack_webhook,
                    timeout_s=config.timeout_s,
                    dry_run=config.dry_run,
                    session=session,
                )
            )
        return cls(channels, notify_on=config.notify_on, dry_run=config.dry_run)

    @property
    def sent(self) -> int:
        """Number of successful channel deliveries."""
        return self._sent

    @property
    def failed(self) -> int:
        """Number of failed channel deliveries."""
        return self._failed


__all__ = [
    "SEVERITIES",
    "AlertMessage",
    "AlertChannel",
    "FeishuChannel",
    "TelegramChannel",
    "SlackChannel",
    "Notifier",
    "render_alert",
]
