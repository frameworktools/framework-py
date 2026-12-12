"""The project database, ``framework.db``.

The schema comes from the R package's ``init.sql``, so R and Python read and
write the same tables. Values follow what R stores:

- Timestamps in the ``data``, ``cache``, and ``meta`` tables are seconds since
  the Unix epoch, stored as REAL. RSQLite writes R's date-times that way.
- Booleans are stored as 0 and 1.

Readers accept both epoch seconds and date strings, because older rows and
the ``results`` table hold strings.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

from framework._files import recover_files
from framework.project import find_settings_file

DB_NAME = "framework.db"
# Parallel workers share framework.db: wait up to 30 s for another writer, as R does
BUSY_TIMEOUT = 30.0


def _schema_statements() -> dict[str, str]:
    """CREATE TABLE statements from init.sql, keyed by table name."""
    sql = resources.files("framework").joinpath("_assets/init.sql").read_text(encoding="utf-8")
    statements: dict[str, str] = {}
    for statement in sql.split(";"):
        statement = statement.strip()
        match = re.match(r"CREATE TABLE\s+(\w+)", statement, re.IGNORECASE)
        if match:
            statements[match.group(1)] = re.sub(
                r"^CREATE TABLE\s+", "CREATE TABLE IF NOT EXISTS ", statement, flags=re.IGNORECASE
            )
    return statements


def db_path(root: str | Path | None = None) -> Path:
    """Where framework.db is: the project root, or the current folder outside a project."""
    if root is not None:
        return Path(root) / DB_NAME
    found = find_settings_file()
    return (found.parent if found else Path.cwd()) / DB_NAME


def ensure_db(root: str | Path | None = None) -> Path:
    """Create framework.db, or add any tables it is missing. Returns its path."""
    path = db_path(root)
    connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT)
    try:
        existing = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table, statement in _schema_statements().items():
            if table not in existing:
                connection.execute(statement)
        connection.commit()
    finally:
        connection.close()
    return path


@contextmanager
def connect(
    root: str | Path | None = None, *, write: bool = False, files: tuple[Path, ...] = ()
) -> Iterator[sqlite3.Connection]:
    """A connection to framework.db that commits on success and always closes.

    With ``write``, the block is one ``BEGIN IMMEDIATE`` transaction: it takes the write
    lock first, so a row check and the insert that follows can't interleave with another
    process. Files replaced during this transaction can be included in rollback
    by passing their paths in files. Either way, wait for locks for up to 30 seconds.
    """
    path = ensure_db(root)
    connection = (
        sqlite3.connect(path, timeout=BUSY_TIMEOUT, isolation_level=None)
        if write
        else sqlite3.connect(path, timeout=BUSY_TIMEOUT)
    )
    connection.row_factory = sqlite3.Row
    try:
        if write:
            connection.execute("BEGIN IMMEDIATE")
            try:
                with recover_files(files) if files else nullcontext():
                    yield connection
                    connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        else:
            with connection:
                yield connection
    finally:
        connection.close()


def timestamp() -> float:
    """The current time as R stores it: seconds since the Unix epoch."""
    return time.time()


def parse_timestamp(value: object) -> datetime | None:
    """A stored timestamp as an aware datetime in local time, or None.

    Accepts epoch seconds and the date strings R and Python have written.
    """
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, tz=UTC).astimezone()
    text = str(value)
    try:
        return datetime.fromtimestamp(float(text), tz=UTC).astimezone()
    except ValueError:
        pass
    for pattern in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S%z"):
        try:
            return datetime.strptime(text, pattern).astimezone()
        except ValueError:
            continue
    try:
        # A string without an offset is local time, as R writes it.
        return datetime.fromisoformat(text).astimezone()
    except ValueError:
        return None


# The data table -------------------------------------------------------------


@dataclass(frozen=True)
class DataRecord:
    """A row of the ``data`` table: what Framework knows about one data file."""

    name: str
    path: str | None
    type: str | None
    delimiter: str | None
    locked: bool
    hash: str | None
    last_read_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None


def get_data_record(
    name: str, root: str | Path | None = None, *, path: str | None = None
) -> DataRecord | None:
    """The ``data`` row for ``name``, or, with ``path``, the newest row for that file."""
    with connect(root) as connection:
        row = connection.execute(
            "SELECT name, path, type, delimiter, locked, hash, last_read_at, created_at, "
            "updated_at FROM data WHERE name = ?",
            (name,),
        ).fetchone()
        if row is None and path is not None:
            row = connection.execute(
                "SELECT name, path, type, delimiter, locked, hash, last_read_at, created_at, "
                "updated_at FROM data WHERE path = ? AND hash IS NOT NULL AND hash != '' "
                "ORDER BY updated_at DESC LIMIT 1",
                (path,),
            ).fetchone()
    if row is None:
        return None
    return DataRecord(
        name=row["name"],
        path=row["path"],
        type=row["type"],
        delimiter=row["delimiter"],
        locked=bool(row["locked"]),
        hash=row["hash"],
        last_read_at=parse_timestamp(row["last_read_at"]),
        created_at=parse_timestamp(row["created_at"]),
        updated_at=parse_timestamp(row["updated_at"]),
    )


def set_data_record(
    name: str,
    *,
    path: str | None,
    type: str | None,
    delimiter: str | None,
    locked: bool,
    hash: str | None,
    root: str | Path | None = None,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Insert or update a ``data`` row, as R's ``.set_data()`` does."""
    now = timestamp()
    with nullcontext(connection) if connection is not None else connect(root, write=True) as writer:
        exists = writer.execute("SELECT 1 FROM data WHERE name = ?", (name,)).fetchone()
        if exists:
            writer.execute(
                "UPDATE data SET path = ?, type = ?, delimiter = ?, locked = ?, hash = ?, "
                "last_read_at = ?, updated_at = ? WHERE name = ?",
                (path, type, delimiter, int(locked), hash, now, now, name),
            )
        else:
            writer.execute(
                "INSERT INTO data (name, path, type, delimiter, locked, hash, last_read_at, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, path, type, delimiter, int(locked), hash, now, now, now),
            )


def locked_data_records(root: str | Path | None = None) -> list[tuple[str, str]]:
    """Name and path of each ``data`` row marked locked; none without framework.db."""
    if not db_path(root).is_file():
        return []
    with connect(root) as connection:
        rows = connection.execute("SELECT name, path FROM data WHERE locked").fetchall()
    return [(row["name"], row["path"]) for row in rows if row["path"]]


def update_data_hash(name: str, hash: str, root: str | Path | None = None) -> None:
    """Record a new hash for a data file, as R's ``.update_data_with_hash()`` does."""
    now = timestamp()
    with connect(root, write=True) as connection:
        exists = connection.execute("SELECT 1 FROM data WHERE name = ?", (name,)).fetchone()
        if exists:
            connection.execute(
                "UPDATE data SET hash = ?, last_read_at = ?, updated_at = ? WHERE name = ?",
                (hash, now, now, name),
            )
        else:
            connection.execute(
                "INSERT INTO data (name, hash, last_read_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, hash, now, now, now),
            )


# The meta table -------------------------------------------------------------


def get_meta(key: str, root: str | Path | None = None) -> str | None:
    with connect(root) as connection:
        row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_meta(key: str, value: str, root: str | Path | None = None) -> None:
    now = timestamp()
    with connect(root, write=True) as connection:
        exists = connection.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone()
        if exists:
            connection.execute(
                "UPDATE meta SET value = ?, updated_at = ? WHERE key = ?", (value, now, key)
            )
        else:
            connection.execute(
                "INSERT INTO meta (key, value, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (key, value, now, now),
            )
