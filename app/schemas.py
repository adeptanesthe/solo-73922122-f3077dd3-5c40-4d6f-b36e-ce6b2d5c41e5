"""Request / response schemas."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

MAX_OBLIGATIONS = 12
MAX_BATCHES = 18


def _non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("不能为空")
    return stripped


class BookUpsert(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    on_hand_shares: int = Field(ge=0)

    @field_validator("symbol")
    @classmethod
    def symbol_not_blank(cls, value: str) -> str:
        return _non_blank(value)


class BookOut(BaseModel):
    symbol: str
    on_hand_shares: int
    available_shares: int
    created_at: str
    updated_at: str


class ObligationCreate(BaseModel):
    due_date: date
    shares: int = Field(gt=0)
    lender: str | None = Field(
        default=None,
        max_length=64,
        description="出借方；登记后该还券单才可与同一对手方的借出批次抵销",
    )

    @field_validator("lender")
    @classmethod
    def lender_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _non_blank(value)


class ObligationOut(BaseModel):
    id: int
    due_date: date
    shares: int
    lender: str | None
    offset_shares: int
    remaining_shares: int
    status: Literal["open", "settled"]
    created_at: str
    settled_at: str | None


class BatchCreate(BaseModel):
    borrower: str = Field(min_length=1, max_length=64)
    shares: int = Field(gt=0)
    expected_arrival: date
    recall_fee: int = Field(ge=0, description="整批召回费，非负整数")

    @field_validator("borrower")
    @classmethod
    def borrower_not_blank(cls, value: str) -> str:
        return _non_blank(value)


class BatchOut(BaseModel):
    id: int
    borrower: str
    shares: int
    expected_arrival: date
    recall_fee: int
    offset_shares: int
    remaining_shares: int
    status: Literal["pending", "recalled", "arrived"]
    created_at: str
    recalled_at: str | None
    arrived_at: str | None


class ExpectedArrivalUpdate(BaseModel):
    expected_arrival: date


class RecallRequest(BaseModel):
    batch_ids: list[int] = Field(min_length=1, max_length=MAX_BATCHES)


class SettleRequest(BaseModel):
    shares: int = Field(gt=0, description="本次实物交收股数，必须为正整数且等于该还券单的未交收余量")


class SettleResult(BaseModel):
    obligation: ObligationOut
    settled_shares: int
    available_shares_before: int
    available_shares_after: int


class SetOffRequest(BaseModel):
    receipt_no: str = Field(min_length=1, max_length=64, description="双方确认的抵销回单号")
    batch_id: int = Field(gt=0)
    obligation_id: int = Field(gt=0)
    offset_shares: int = Field(gt=0, description="抵销股数，正整数")

    @field_validator("receipt_no")
    @classmethod
    def receipt_not_blank(cls, value: str) -> str:
        return _non_blank(value)


class SetOffOut(BaseModel):
    id: int
    receipt_no: str
    batch_id: int
    obligation_id: int
    counterparty: str
    offset_shares: int
    batch_original_shares: int
    obligation_original_shares: int
    batch_remaining_shares: int
    obligation_remaining_shares: int
    created_at: str


class ProjectionRow(BaseModel):
    due_date: date
    required_cumulative: int
    all_batches_available_cumulative: int
    worst_case_available_cumulative: int
    worst_case_failed_borrower: str | None
    buffer: int


class GapRow(BaseModel):
    due_date: date
    required_cumulative: int
    all_batches_available_cumulative: int
    worst_case_available_cumulative: int
    worst_case_failed_borrower: str | None
    gap: int
    all_batches_gap: int


class NoSolutionOut(BaseModel):
    reason: str
    all_batches_new_fee_total: int
    dates: list[GapRow]
    worst_gap_total: int


class RecallLetter(BaseModel):
    batch_id: int
    borrower: str
    shares: int
    expected_arrival: date
    recall_fee: int


class PlanOut(BaseModel):
    feasible: bool
    current_available_shares: int
    open_requirement_shares: int
    new_recalls: list[int]
    new_recall_letters: list[RecallLetter]
    new_recall_shares: int
    new_fee_total: int
    already_recalled: list[int]
    projection: list[ProjectionRow]
    no_solution: NoSolutionOut | None


class StateOut(BaseModel):
    book: BookOut | None
    obligations: list[ObligationOut]
    batches: list[BatchOut]
    set_offs: list[SetOffOut]
