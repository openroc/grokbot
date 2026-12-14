"""The local web dashboard of grokbot.

The package contains three pieces:

* :mod:`grokbot.web.state` - the providers of the dashboard data (a running
  trading application or a read-only view on the audit database).
* :mod:`grokbot.web.server` - the HTTP server (standard library only).
* ``static/index.html`` - the page itself (no third-party JavaScript).
"""
from __future__ import annotations

from .server import WebDashboard
from .state import (
    AppDashboardState,
    AuditDashboardState,
    CandleProvider,
    DashboardState,
)

__all__ = [
    "AppDashboardState",
    "AuditDashboardState",
    "CandleProvider",
    "DashboardState",
    "WebDashboard",
]
