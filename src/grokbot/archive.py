"""Archive the audit database so that a new session starts with a clean history.

The audit store is the memory of the bot: every decision, every model message
and every order ever recorded lives in one SQLite file.  A fresh run that
should start from zero therefore has two jobs: keep the old file somewhere it
can still be inspected, and empty the file the bot is about to write to.

The archive is written with ``VACUUM INTO``, which produces a standalone
SQLite file that contains everything that was committed - including the pages
that still live in the WAL.  The live database is only emptied *after* the
archive has been written and its row counts have been verified against the
source, so a failed archive can never destroy recorded history.

Archive of a database that is still in use by another process is refused: the
running instance would keep writing into a file that is about to be emptied.
"""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .audit import AuditStore
from .errors import AuditDatabaseBusy, GrokBotError
from .logging_setup import get_logger

logger = get_logger("archive")

#: The audit tables that carry the interaction history between the model and
#: the trader.  They are emptied together so that a new session never shows a
#: decision without its risk verdict, or an order without its conversation.
HISTORY_TABLES = tuple(
    table for table in reversed(AuditStore.TABLES) if table != "system_events"
) + ("system_events",)


@dataclass(frozen=True)
class ArchiveResult:
    """Outcome of one archive attempt.

    Attributes:
        source_path: the database that was (or would have been) archived.
        archive_path: the written copy, or ``None`` when nothing was archived.
        counts: the number of rows per table that the archive contains.
        reason: a human readable explanation of what happened.
    """

    source_path: Path
    archive_path: Path | None = None
    counts: dict[str, int] = field(default_factory=dict)
    reason: str = ""

    @property
    def archived(self) -> bool:
        """True when a copy of the database was written."""
        return self.archive_path is not None

    @property
    def total_rows(self) -> int:
        """The number of rows that were archived in total."""
        return sum(self.counts.values())

    def summary(self) -> str:
        """A one line description for the command line."""
        if self.archive_path is None:
            return f"nothing archived: {self.reason}"
        parts = ", ".join(f"{count} {name}" for name, count in self.counts.items() if count)
        return f"archived {self.archive_path} ({parts or 'empty'})"


def archive_audit_database(
    path: str | Path,
    *,
    archive_dir: str | Path | None = None,
    now: float | None = None,
) -> ArchiveResult:
    """Archive the audit database at ``path`` and empty it.

    Args:
        path: the audit database to archive.
        archive_dir: where the copy is written; defaults to an ``archive``
            directory next to the database.
        now: timestamp used for the archive name (defaults to the wall clock).

    Returns:
        An :class:`ArchiveResult` describing what was archived.

    Raises:
        AuditDatabaseBusy: another process is using the database.
        GrokBotError: the database could not be archived; the live database
            is left untouched in that case.
    """
    source = Path(path)
    if not source.exists():
        return ArchiveResult(source, None, {}, f"no audit database at {source}")

    _ensure_not_in_use(source)

    conn = sqlite3.connect(source, isolation_level=None, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        counts = _table_counts(conn)
        if not any(counts.values()):
            return ArchiveResult(source, None, counts, "the audit database is already empty")
        target = _archive_target(source, archive_dir, now)
        conn.execute(f"VACUUM INTO '{_escape(target)}'")
    except sqlite3.Error as exc:
        raise GrokBotError(f"could not archive the audit database {source}: {exc}") from exc
    finally:
        conn.close()

    archived_counts = _counts_of_file(target)
    if archived_counts != counts:
        raise GrokBotError(
            f"the archive {target} does not match the source database "
            f"({archived_counts} vs {counts}); the source was left untouched"
        )

    _empty_database(source)
    logger.info("archived the audit database to %s", target)
    return ArchiveResult(source, target, counts, "archived")


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Return the number of rows per audit table."""
    present = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    counts: dict[str, int] = {}
    for table in HISTORY_TABLES:
        if table not in present:
            continue
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        counts[table] = int(row[0]) if row else 0
    return counts


def _counts_of_file(path: Path) -> dict[str, int]:
    """Return the row counts of an archived database file."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    try:
        return _table_counts(conn)
    finally:
        conn.close()


def _empty_database(path: Path) -> None:
    """Delete every history row from the database, in one transaction."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        present = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        for table in HISTORY_TABLES:
            if table in present:
                conn.execute(f"DELETE FROM {table}")
        conn.execute("COMMIT")
        try:
            conn.execute("VACUUM")
        except sqlite3.Error:  # pragma: no cover - reclaiming space is optional
            logger.debug("could not compact the audit database %s", path)
    except sqlite3.Error as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:  # pragma: no cover - there may be no open transaction
            logger.debug("could not roll back the cleanup of %s", path)
        raise GrokBotError(f"could not empty the audit database {path}: {exc}") from exc
    finally:
        conn.close()


def _archive_target(source: Path, archive_dir: str | Path | None, now: float | None) -> Path:
    """Return a free path for the archive of ``source``."""
    target_dir = Path(archive_dir) if archive_dir else source.parent / "archive"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now if now is not None else time.time()))
    candidate = target_dir / f"{source.stem}-{stamp}.sqlite"
    index = 1
    while candidate.exists():
        candidate = target_dir / f"{source.stem}-{stamp}-{index}.sqlite"
        index += 1
    return candidate


def _escape(path: Path) -> str:
    """Escape a path for a single quoted SQL literal."""
    return str(path).replace("'", "''")


def _ensure_not_in_use(source: Path) -> None:
    """Refuse to archive a database that another process still holds open."""
    if _is_open_by_another_process(source):
        raise AuditDatabaseBusy(
            f"the audit database {source} is in use by another process; "
            "stop the running grokbot instance before archiving it"
        )
    conn = sqlite3.connect(source, isolation_level=None, timeout=2.0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise AuditDatabaseBusy(
            f"the audit database {source} is locked by another process "
            f"({exc}); stop the running grokbot instance before archiving it"
        ) from exc
    finally:
        conn.close()


def _is_open_by_another_process(path: Path) -> bool:
    """Return True when another process holds the file open.

    On Windows a file that is open elsewhere cannot be opened without sharing,
    so an exclusive open is a reliable probe.  On other systems the write lock
    probe in :func:`_ensure_not_in_use` is enough.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes  # noqa: F401  (documents the dependency)

        create_file = ctypes.windll.kernel32.CreateFileW
        create_file.restype = wintypes.HANDLE
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        handle = create_file(
            str(path),
            0x80000000,  # GENERIC_READ
            0,  # no sharing: another holder makes this fail
            None,
            3,  # OPEN_EXISTING
            0x80,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        invalid = wintypes.HANDLE(-1).value
        if handle == invalid or handle is None:
            return True
        ctypes.windll.kernel32.CloseHandle(handle)
        return False
    except Exception:  # noqa: BLE001 - the probe must never break the caller
        logger.debug("could not probe %s for other holders", path, exc_info=True)
        return False


__all__ = ["ArchiveResult", "HISTORY_TABLES", "archive_audit_database"]
