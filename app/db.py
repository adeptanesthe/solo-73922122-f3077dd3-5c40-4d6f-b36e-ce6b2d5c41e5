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
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    due_date       TEXT    NOT NULL,
    shares         INTEGER NOT NULL CHECK (shares > 0),
    lender         TEXT,
    offset_shares  INTEGER NOT NULL DEFAULT 0 CHECK (offset_shares >= 0),
    status         TEXT    NOT NULL CHECK (status IN ('open', 'settled')),
    created_at     TEXT    NOT NULL,
    settled_at     TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    borrower          TEXT    NOT NULL,
    shares            INTEGER NOT NULL CHECK (shares > 0),
    expected_arrival  TEXT    NOT NULL,
    recall_fee        INTEGER NOT NULL CHECK (recall_fee >= 0),
    offset_shares     INTEGER NOT NULL DEFAULT 0 CHECK (offset_shares >= 0),
    status            TEXT    NOT NULL CHECK (status IN ('pending', 'recalled', 'arrived')),
    created_at        TEXT    NOT NULL,
    recalled_at       TEXT,
    arrived_at        TEXT
);

-- Each bilateral set-off is archived under the mutually confirmed receipt
-- number; receipts are unique so a re-submitted receipt is an idempotent
-- replay rather than a second booking.
CREATE TABLE IF NOT EXISTS set_offs (
    id                         INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no                 TEXT    NOT NULL UNIQUE,
    batch_id                   INTEGER NOT NULL REFERENCES batches(id),
    obligation_id              INTEGER NOT NULL REFERENCES obligations(id),
    counterparty               TEXT    NOT NULL,
    offset_shares              INTEGER NOT NULL CHECK (offset_shares > 0),
    batch_original_shares      INTEGER NOT NULL,
    obligation_original_shares INTEGER NOT NULL,
    batch_remaining_shares     INTEGER NOT NULL CHECK (batch_remaining_shares >= 0),
    obligation_remaining_shares INTEGER NOT NULL CHECK (obligation_remaining_shares >= 0),
    created_at                 TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_obligations_status ON obligations(status);
CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status);
CREATE INDEX IF NOT EXISTS idx_set_offs_receipt ON set_offs(receipt_no);
"""

# Columns added after the first release; applied lazily so databases created
# by an earlier image keep working after the container is restarted.
_ADDED_COLUMNS = {
    "obligations": {
        "lender": "ALTER TABLE obligations ADD COLUMN lender TEXT",
        "offset_shares": (
            "ALTER TABLE obligations ADD COLUMN offset_shares INTEGER NOT NULL DEFAULT 0"
        ),
    },
    "batches": {
        "offset_shares": (
            "ALTER TABLE batches ADD COLUMN offset_shares INTEGER NOT NULL DEFAULT 0"
        ),
    },
}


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
        _migrate(connection)
    finally:
        connection.close()


def _migrate(connection: sqlite3.Connection) -> None:
    """Add columns introduced after the first release, if they are missing."""
    for table, columns in _ADDED_COLUMNS.items():
        existing = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for column, statement in columns.items():
            if column not in existing:
                connection.execute(statement)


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
    # Available stock follows physical movements only: set-off bookings net
    # the two legs against each other and never touch this figure.  Arrived
    # batches contribute their *unsettled remainder* (the part that was not
    # already offset before arrival), and settled returns deduct the remainder
    # that was physically handed back.
    arrived = connection.execute(
        """
        SELECT COALESCE(SUM(shares - offset_shares), 0)
          FROM batches
         WHERE status = 'arrived'
        """
    ).fetchone()[0]
    settled = connection.execute(
        """
        SELECT COALESCE(SUM(shares - offset_shares), 0)
          FROM obligations
         WHERE status = 'settled'
        """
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
    connection: sqlite3.Connection,
    due_date: str,
    shares: int,
    lender: str | None = None,
) -> sqlite3.Row:
    cursor = connection.execute(
        """
        INSERT INTO obligations (due_date, shares, lender, status, created_at)
        VALUES (?, ?, ?, 'open', ?)
        """,
        (due_date, shares, lender, now_iso()),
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


def get_set_off_by_receipt(
    connection: sqlite3.Connection, receipt_no: str
) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM set_offs WHERE receipt_no = ?", (receipt_no,)
    ).fetchone()


def list_set_offs(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM set_offs ORDER BY id"
    ).fetchall()


def book_set_off(
    connection: sqlite3.Connection,
    *,
    receipt_no: str,
    batch: sqlite3.Row,
    obligation: sqlite3.Row,
    offset_shares: int,
) -> sqlite3.Row:
    """Apply one bilateral set-off and archive the original share figures.

    Both legs are reduced inside the same ``BEGIN IMMEDIATE`` transaction so
    the book can never show one side moved without the other.
    """
    batch_remaining = batch["shares"] - batch["offset_shares"] - offset_shares
    obligation_remaining = (
        obligation["shares"] - obligation["offset_shares"] - offset_shares
    )
    timestamp = now_iso()
    connection.execute(
        "UPDATE batches SET offset_shares = offset_shares + ? WHERE id = ?",
        (offset_shares, batch["id"]),
    )
    connection.execute(
        "UPDATE obligations SET offset_shares = offset_shares + ? WHERE id = ?",
        (offset_shares, obligation["id"]),
    )
    cursor = connection.execute(
        """
        INSERT INTO set_offs (
            receipt_no, batch_id, obligation_id, counterparty, offset_shares,
            batch_original_shares, obligation_original_shares,
            batch_remaining_shares, obligation_remaining_shares, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            receipt_no,
            batch["id"],
            obligation["id"],
            batch["borrower"],
            offset_shares,
            batch["shares"],
            obligation["shares"],
            batch_remaining,
            obligation_remaining,
            timestamp,
        ),
    )
    connection.execute("UPDATE book SET updated_at = ? WHERE id = 1", (timestamp,))
    return connection.execute(
        "SELECT * FROM set_offs WHERE id = ?", (cursor.lastrowid,)
    ).fetchone()
