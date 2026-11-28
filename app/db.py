"""SQLite persistence for the single-asset recall book.

All writes use ``BEGIN IMMEDIATE`` so that read-modify-write sequences such as
"check available shares, then settle a return" are atomic even when uvicorn
runs endpoint handlers concurrently.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DEFAULT_DATABASE_PATH = "./data/recall.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS book (
    id                INTEGER PRIMARY KEY CHECK (id = 1),
    symbol            TEXT    NOT NULL,
    on_hand_shares    INTEGER NOT NULL CHECK (on_hand_shares >= 0),
    available_shares  INTEGER NOT NULL CHECK (available_shares >= 0),
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS obligations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    due_date    TEXT    NOT NULL,
    shares      INTEGER NOT NULL CHECK (shares > 0),
    status      TEXT    NOT NULL CHECK (status IN ('open', 'settled')),
    created_at  TEXT    NOT NULL,
    settled_at  TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    borrower          TEXT    NOT NULL,
    shares            INTEGER NOT NULL CHECK (shares > 0),
    expected_arrival  TEXT    NOT NULL,
    recall_fee        INTEGER NOT NULL CHECK (recall_fee >= 0),
    status            TEXT    NOT NULL CHECK (status IN ('pending', 'recalled', 'arrived')),
    created_at        TEXT    NOT NULL,
    recalled_at       TEXT,
    arrived_at        TEXT
);

CREATE INDEX IF NOT EXISTS idx_obligations_status ON obligations(status);
CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status);
"""


def database_path() -> Path:
    return Path(os.environ.get("DATABASE_PATH", DEFAULT_DATABASE_PATH)).expanduser()


class BookInvariantError(Exception):
    """A requested book correction would make available shares negative."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = path or database_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        target,
        timeout=30,
        check_same_thread=False,
        isolation_level=None,  # explicit transaction control
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def init_db(path: Path | None = None) -> None:
    connection = connect(path)
    try:
        connection.executescript(SCHEMA)
    finally:
        connection.close()


@contextmanager
def read_connection() -> Iterator[sqlite3.Connection]:
    connection = connect()
    try:
        yield connection
    finally:
        connection.close()


@contextmanager
def read_transaction() -> Iterator[sqlite3.Connection]:
    """A consistent read snapshot across the book, obligations and batches."""
    connection = connect()
    try:
        connection.execute("BEGIN")
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    connection = connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def recompute_available(connection: sqlite3.Connection, on_hand_shares: int) -> int:
    arrived = connection.execute(
        "SELECT COALESCE(SUM(shares), 0) FROM batches WHERE status = 'arrived'"
    ).fetchone()[0]
    settled = connection.execute(
        "SELECT COALESCE(SUM(shares), 0) FROM obligations WHERE status = 'settled'"
    ).fetchone()[0]
    return on_hand_shares + arrived - settled


def upsert_book(connection: sqlite3.Connection, symbol: str, on_hand_shares: int) -> sqlite3.Row:
    """Create the book, or correct the on-hand figure and re-derive the book.

    ``on_hand_shares`` is the spot position before arrived loans and settled
    returns are applied.  Re-deriving keeps the live available figure
    consistent when a correction is made.
    """
    available = recompute_available(connection, on_hand_shares)
    if available < 0:
        raise BookInvariantError(
            "现券股数不足以覆盖已结清还券与已到账借出股票的轧差，可用股数为负"
        )
    timestamp = now_iso()
    existing = connection.execute("SELECT id, created_at FROM book WHERE id = 1").fetchone()
    if existing is None:
        connection.execute(
            """
            INSERT INTO book (id, symbol, on_hand_shares, available_shares, created_at, updated_at)
            VALUES (1, ?, ?, ?, ?, ?)
            """,
            (symbol, on_hand_shares, available, timestamp, timestamp),
        )
    else:
        connection.execute(
            """
            UPDATE book
               SET symbol = ?, on_hand_shares = ?, available_shares = ?, updated_at = ?
             WHERE id = 1
            """,
            (symbol, on_hand_shares, available, timestamp),
        )
    return get_book(connection)


def get_book(connection: sqlite3.Connection) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM book WHERE id = 1").fetchone()


def count_obligations(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT COUNT(*) FROM obligations").fetchone()[0]


def create_obligation(
    connection: sqlite3.Connection, due_date: str, shares: int
) -> sqlite3.Row:
    cursor = connection.execute(
        """
        INSERT INTO obligations (due_date, shares, status, created_at)
        VALUES (?, ?, 'open', ?)
        """,
        (due_date, shares, now_iso()),
    )
    return connection.execute(
        "SELECT * FROM obligations WHERE id = ?", (cursor.lastrowid,)
    ).fetchone()


def list_obligations(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM obligations ORDER BY due_date, id"
    ).fetchall()


def get_obligation(connection: sqlite3.Connection, obligation_id: int) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM obligations WHERE id = ?", (obligation_id,)
    ).fetchone()


def count_batches(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0]


def create_batch(
    connection: sqlite3.Connection,
    borrower: str,
    shares: int,
    expected_arrival: str,
    recall_fee: int,
) -> sqlite3.Row:
    cursor = connection.execute(
        """
        INSERT INTO batches
            (borrower, shares, expected_arrival, recall_fee, status, created_at)
        VALUES (?, ?, ?, ?, 'pending', ?)
        """,
        (borrower, shares, expected_arrival, recall_fee, now_iso()),
    )
    return connection.execute(
        "SELECT * FROM batches WHERE id = ?", (cursor.lastrowid,)
    ).fetchone()


def list_batches(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM batches ORDER BY expected_arrival, id"
    ).fetchall()


def get_batch(connection: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM batches WHERE id = ?", (batch_id,)
    ).fetchone()
