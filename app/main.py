"""FastAPI application for the single-asset recall decision book."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import date

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import __version__, db
from .planner import PlanBatch, PlanObligation, build_plan
from .schemas import (
    MAX_BATCHES,
    MAX_OBLIGATIONS,
    BatchCreate,
    BatchOut,
    BookOut,
    BookUpsert,
    ExpectedArrivalUpdate,
    ObligationCreate,
    ObligationOut,
    PlanOut,
    RecallRequest,
    SettleResult,
    StateOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="还券召回决策 API",
    version=__version__,
    description=(
        "单标的离线还券召回试算。录入现券、还券期限和借出批次，"
        "求出费用最低的新增召回清单；支持发函、改预计日、整批到账与还券结清。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(db.BookInvariantError)
async def book_invariant_handler(_: Request, exc: db.BookInvariantError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


def _book_out(row: sqlite3.Row) -> BookOut:
    return BookOut(
        symbol=row["symbol"],
        on_hand_shares=row["on_hand_shares"],
        available_shares=row["available_shares"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _obligation_out(row: sqlite3.Row) -> ObligationOut:
    return ObligationOut(
        id=row["id"],
        due_date=row["due_date"],
        shares=row["shares"],
        status=row["status"],
        created_at=row["created_at"],
        settled_at=row["settled_at"],
    )


def _batch_out(row: sqlite3.Row) -> BatchOut:
    return BatchOut(
        id=row["id"],
        borrower=row["borrower"],
        shares=row["shares"],
        expected_arrival=row["expected_arrival"],
        recall_fee=row["recall_fee"],
        status=row["status"],
        created_at=row["created_at"],
        recalled_at=row["recalled_at"],
        arrived_at=row["arrived_at"],
    )


def _require_book(connection: sqlite3.Connection) -> sqlite3.Row:
    book = db.get_book(connection)
    if book is None:
        raise HTTPException(status_code=404, detail="尚未录入现券，请先 PUT /api/book")
    return book


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/api/state", response_model=StateOut)
def get_state() -> StateOut:
    with db.read_transaction() as connection:
        book = db.get_book(connection)
        return StateOut(
            book=_book_out(book) if book else None,
            obligations=[_obligation_out(row) for row in db.list_obligations(connection)],
            batches=[_batch_out(row) for row in db.list_batches(connection)],
        )


@app.put("/api/book", response_model=BookOut)
def put_book(payload: BookUpsert) -> BookOut:
    with db.write_transaction() as connection:
        return _book_out(
            db.upsert_book(connection, payload.symbol, payload.on_hand_shares)
        )


@app.post("/api/obligations", response_model=ObligationOut, status_code=201)
def add_obligation(payload: ObligationCreate) -> ObligationOut:
    with db.write_transaction() as connection:
        _require_book(connection)
        existing = db.count_obligations(connection)
        if existing >= MAX_OBLIGATIONS:
            raise HTTPException(
                status_code=409,
                detail=f"还券记录至多 {MAX_OBLIGATIONS} 笔，已达到上限",
            )
        row = db.create_obligation(connection, payload.due_date.isoformat(), payload.shares)
        return _obligation_out(row)


@app.post("/api/batches", response_model=BatchOut, status_code=201)
def add_batch(payload: BatchCreate) -> BatchOut:
    with db.write_transaction() as connection:
        _require_book(connection)
        existing = db.count_batches(connection)
        if existing >= MAX_BATCHES:
            raise HTTPException(
                status_code=409,
                detail=f"借出批次至多 {MAX_BATCHES} 批，已达到上限",
            )
        row = db.create_batch(
            connection,
            payload.borrower,
            payload.shares,
            payload.expected_arrival.isoformat(),
            payload.recall_fee,
        )
        return _batch_out(row)


def _plan_dict(connection: sqlite3.Connection) -> dict:
    book = _require_book(connection)
    obligations = [
        PlanObligation(
            id=row["id"],
            due_date=date.fromisoformat(row["due_date"]),
            shares=row["shares"],
        )
        for row in db.list_obligations(connection)
        if row["status"] == "open"
    ]
    batches = [
        PlanBatch(
            id=row["id"],
            borrower=row["borrower"],
            shares=row["shares"],
            expected_arrival=date.fromisoformat(row["expected_arrival"]),
            recall_fee=row["recall_fee"],
            status=row["status"],
        )
        for row in db.list_batches(connection)
        if row["status"] != "arrived"
    ]
    plan = build_plan(
        available_shares=book["available_shares"],
        obligations=obligations,
        batches=batches,
    )
    by_id = {batch.id: batch for batch in batches}
    plan["new_recall_letters"] = [
        {
            "batch_id": batch_id,
            "borrower": by_id[batch_id].borrower,
            "shares": by_id[batch_id].shares,
            "expected_arrival": by_id[batch_id].expected_arrival,
            "recall_fee": by_id[batch_id].recall_fee,
        }
        for batch_id in plan["new_recalls"]
    ]
    return plan


@app.get("/api/plan", response_model=PlanOut)
def get_plan() -> PlanOut:
    with db.read_transaction() as connection:
        return PlanOut.model_validate(_plan_dict(connection))


@app.post("/api/recalls", response_model=PlanOut)
def send_recalls(payload: RecallRequest) -> PlanOut:
    """Commit the chosen letters.  Re-sending an already committed letter is a no-op."""
    batch_ids = list(dict.fromkeys(payload.batch_ids))
    with db.write_transaction() as connection:
        _require_book(connection)
        rows = [_get_batch_or_404(connection, batch_id) for batch_id in batch_ids]
        for row in rows:
            if row["status"] == "arrived":
                raise HTTPException(
                    status_code=409,
                    detail=f"批次 {row['id']} 已到账，无需也不能再发召回函",
                )
        timestamp = db.now_iso()
        for row in rows:
            if row["status"] == "pending":
                connection.execute(
                    """
                    UPDATE batches
                       SET status = 'recalled', recalled_at = ?
                     WHERE id = ? AND status = 'pending'
                    """,
                    (timestamp, row["id"]),
                )
        connection.execute("UPDATE book SET updated_at = ? WHERE id = 1", (db.now_iso(),))
        return PlanOut.model_validate(_plan_dict(connection))


def _get_batch_or_404(connection: sqlite3.Connection, batch_id: int) -> sqlite3.Row:
    row = db.get_batch(connection, batch_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"借出批次 {batch_id} 不存在")
    return row


def _get_obligation_or_404(connection: sqlite3.Connection, obligation_id: int) -> sqlite3.Row:
    row = db.get_obligation(connection, obligation_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"还券记录 {obligation_id} 不存在")
    return row


@app.patch("/api/batches/{batch_id}/expected-arrival", response_model=BatchOut)
def update_expected_arrival(batch_id: int, payload: ExpectedArrivalUpdate) -> BatchOut:
    with db.write_transaction() as connection:
        _require_book(connection)
        row = _get_batch_or_404(connection, batch_id)
        if row["status"] == "arrived":
            raise HTTPException(
                status_code=409,
                detail=f"批次 {batch_id} 已整批到账，不能再改预计到账日",
            )
        connection.execute(
            "UPDATE batches SET expected_arrival = ? WHERE id = ?",
            (payload.expected_arrival.isoformat(), batch_id),
        )
        connection.execute("UPDATE book SET updated_at = ? WHERE id = 1", (db.now_iso(),))
        return _batch_out(_get_batch_or_404(connection, batch_id))


@app.post("/api/batches/{batch_id}/arrive", response_model=BatchOut)
def confirm_arrival(batch_id: int) -> BatchOut:
    """Confirm the whole batch arrived; the book is credited exactly once."""
    with db.write_transaction() as connection:
        _require_book(connection)
        row = _get_batch_or_404(connection, batch_id)
        if row["status"] == "arrived":
            # Idempotent retry: no second credit.
            return _batch_out(row)
        if row["status"] == "pending":
            raise HTTPException(
                status_code=409,
                detail=f"批次 {batch_id} 尚未发函，不能确认到账",
            )
        timestamp = db.now_iso()
        updated = connection.execute(
            """
            UPDATE batches
               SET status = 'arrived', arrived_at = ?
             WHERE id = ? AND status = 'recalled'
            """,
            (timestamp, batch_id),
        )
        if updated.rowcount != 1:
            # Lost a race despite BEGIN IMMEDIATE; re-read and do not credit twice.
            return _batch_out(_get_batch_or_404(connection, batch_id))
        connection.execute(
            "UPDATE book SET available_shares = available_shares + ?, updated_at = ? WHERE id = 1",
            (row["shares"], timestamp),
        )
        return _batch_out(_get_batch_or_404(connection, batch_id))


@app.post("/api/obligations/{obligation_id}/settle", response_model=SettleResult)
def settle_obligation(obligation_id: int) -> SettleResult:
    """Settle one open obligation in full if the book has enough available stock."""
    with db.write_transaction() as connection:
        book = _require_book(connection)
        row = _get_obligation_or_404(connection, obligation_id)
        if row["status"] == "settled":
            raise HTTPException(
                status_code=409, detail=f"还券记录 {obligation_id} 已结清，不能重复结清"
            )
        before = book["available_shares"]
        if before < row["shares"]:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"可用券不足：需 {row['shares']} 股，当前可用 {before} 股，账面不变"
                ),
            )
        timestamp = db.now_iso()
        connection.execute(
            "UPDATE obligations SET status = 'settled', settled_at = ? WHERE id = ?",
            (timestamp, obligation_id),
        )
        connection.execute(
            "UPDATE book SET available_shares = available_shares - ?, updated_at = ? WHERE id = 1",
            (row["shares"], timestamp),
        )
        return SettleResult(
            obligation=_obligation_out(_get_obligation_or_404(connection, obligation_id)),
            available_shares_before=before,
            available_shares_after=before - row["shares"],
        )
