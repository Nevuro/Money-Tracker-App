"""Schema migrations for the SQLite database.

``PRAGMA user_version`` holds the version this file is at, and ``migrate()`` is
called on import (right after the models have created any missing table), so an
installation that has been in use is upgraded in place instead of being asked to
throw its data away.

Version 1 - accounts, and money in integer piastres
---------------------------------------------------
* ``users`` only had an ``id``. It gains ``username`` (unique), ``password_hash``,
  ``is_active`` and ``created_at``; the columns are nullable so an old row cannot
  block the change, and rows that predate accounts are adopted by the first
  account that is created (``main._adopt_legacy_rows``).
* ``transactions.amount`` and ``budgets.amount`` were FLOAT pounds. They become
  ``amount_c`` INTEGER piastres (1 EGP = 100): a float amount drifts the moment
  it is summed, and a budget total that is a piastre off is a bug the user can
  see.

Each table is rebuilt because SQLite cannot drop or retype a column in place.
The rows are copied with the amount converted once, half up, and the row counts
are compared before the transaction commits. The whole file is copied to
``database/backups/pre-v0-<timestamp>.db`` before anything is touched.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

LATEST_VERSION = 1

log = logging.getLogger("money_tracker.migrations")

_TRANSACTIONS_V1 = """
CREATE TABLE transactions_v1 (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    type VARCHAR(20) NOT NULL,
    account VARCHAR(20) NOT NULL,
    amount_c INTEGER NOT NULL,
    category VARCHAR(100) NOT NULL,
    date DATETIME NOT NULL,
    note TEXT,
    created_at DATETIME,
    updated_at DATETIME,
    PRIMARY KEY (id)
)
"""

_BUDGETS_V1 = """
CREATE TABLE budgets_v1 (
    id VARCHAR(36) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    category_id VARCHAR(36) NOT NULL,
    amount_c INTEGER NOT NULL,
    period VARCHAR(20),
    start_date DATETIME NOT NULL,
    end_date DATETIME,
    alert_threshold INTEGER,
    created_at DATETIME,
    PRIMARY KEY (id),
    FOREIGN KEY(category_id) REFERENCES categories (id)
)
"""


def to_piastres(value) -> int:
    """Pounds to whole piastres, rounded half up once."""
    if value is None or value == "":
        return 0
    return int((Decimal(str(value)) * Decimal("100")).quantize(Decimal("1"), ROUND_HALF_UP))


def _version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _backup(conn: sqlite3.Connection) -> str | None:
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if not path or not os.path.exists(path):
        return None
    target_dir = os.path.join(os.path.dirname(path), "backups")
    os.makedirs(target_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    target = os.path.join(target_dir, "pre-v%d-%s.db" % (_version(conn), stamp))
    shutil.copy2(path, target)
    return target


def migrate(engine) -> None:
    """Bring the database up to LATEST_VERSION. Safe to call on every start."""
    path = getattr(engine.url, "database", None)
    if not path or not os.path.exists(path):
        # A brand-new file (or a non-file database): the models just created the
        # current schema, so there is nothing to convert.
        if path and path != ":memory:":
            conn = sqlite3.connect(path)
            try:
                conn.execute("PRAGMA user_version = %d" % LATEST_VERSION)
                conn.commit()
            finally:
                conn.close()
        return

    conn = sqlite3.connect(path)
    try:
        version = _version(conn)
        if version >= LATEST_VERSION:
            return
        backup = _backup(conn)
        if backup:
            log.info("database copied to %s before migrating", backup)
        if version < 1:
            _to_v1(conn)
        conn.execute("PRAGMA user_version = %d" % LATEST_VERSION)
        conn.commit()
    finally:
        conn.close()


def _to_v1(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        _users_v1(conn)
        _money_to_piastres(conn, "transactions", "amount", _TRANSACTIONS_V1)
        _money_to_piastres(conn, "budgets", "amount", _BUDGETS_V1)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")

    broken = conn.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        raise RuntimeError("migration left broken foreign keys: %r" % (broken[:5],))


def _users_v1(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "users"):
        return
    columns = _columns(conn, "users")
    additions = (
        ("username", "VARCHAR(64)"),
        ("password_hash", "VARCHAR(255)"),
        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("created_at", "DATETIME"),
    )
    for name, ddl in additions:
        if name not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN %s %s" % (name, ddl))
    if "username" not in columns:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username)")


def _money_to_piastres(conn: sqlite3.Connection, table: str, column: str, create_sql: str) -> None:
    """Rebuild one table with `column` (pounds) replaced by `column_c` (piastres)."""
    if not _table_exists(conn, table):
        return
    columns = _columns(conn, table)
    if column + "_c" in columns:
        return  # already converted, or created fresh from the models
    if column not in columns:
        return

    before = conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
    rows = conn.execute("SELECT * FROM %s" % table).fetchall()
    names = [d[0] for d in conn.execute("SELECT * FROM %s LIMIT 0" % table).description]

    conn.execute("DROP TABLE IF EXISTS %s_v1" % table)
    conn.execute(create_sql)

    converted = []
    for row in rows:
        record = dict(zip(names, row))
        record[column + "_c"] = to_piastres(record.pop(column, 0))
        converted.append(record)

    if converted:
        target_columns = [d[0] for d in conn.execute("SELECT * FROM %s_v1 LIMIT 0" % table).description]
        placeholders = ", ".join("?" for _ in target_columns)
        conn.executemany(
            "INSERT INTO %s_v1 (%s) VALUES (%s)" % (table, ", ".join(target_columns), placeholders),
            [tuple(record.get(name) for name in target_columns) for record in converted],
        )

    after = conn.execute("SELECT COUNT(*) FROM %s_v1" % table).fetchone()[0]
    if before != after:
        raise RuntimeError(
            "migration copied the wrong number of %s rows: %d -> %d" % (table, before, after)
        )

    conn.execute("DROP TABLE %s" % table)
    conn.execute("ALTER TABLE %s_v1 RENAME TO %s" % (table, table))
