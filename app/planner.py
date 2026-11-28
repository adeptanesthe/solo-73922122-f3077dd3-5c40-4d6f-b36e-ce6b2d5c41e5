"""Pure planning logic for the recall decision.

The planner is deliberately kept free of FastAPI / SQLite so that its
worst-case and fee-minimisation rules can be tested in isolation.

Key semantics
-------------
* ``available_shares`` is the latest book: stock on hand plus every batch
  already confirmed as arrived, less every return already settled.
* A batch in status ``recalled`` is already committed: its expected shares
  count towards the projection and its fee is *not* charged again.
* A batch in status ``pending`` is optional.  Selecting it models sending a
  new recall letter and charges its whole-batch fee.
* A batch in status ``arrived`` is already inside ``available_shares`` and is
  never counted a second time.
* A batch contributes on its expected arrival date itself and on every later
  due date.
* Robustness: for every single borrower, all of that borrower's *unarrived*
  batches may fail together, and the cumulative available stock must still
  meet every cumulative return deadline.  Only one borrower can be in that
  state at a time.  For a fixed date the binding scenario is therefore the
  borrower with the largest unarrived contribution on that date, so
  feasibility is one ``base - max_contribution >= required`` test per date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Iterable, Sequence


@dataclass(frozen=True)
class PlanObligation:
    """An open return obligation (settled rows must be filtered out)."""

    id: int
    due_date: date
    shares: int


@dataclass(frozen=True)
class PlanBatch:
    id: int
    borrower: str
    shares: int
    expected_arrival: date
    recall_fee: int
    status: str  # pending | recalled | arrived


@dataclass(frozen=True)
class _Candidate:
    """A pending batch that may receive a new letter."""

    batch_id: int
    shares: int
    recall_fee: int
    borrower_index: int
    start_index: int


def _requirements(
    obligations: Iterable[PlanObligation],
) -> tuple[list[date], list[int], int]:
    by_date: dict[date, int] = {}
    for obligation in obligations:
        by_date[obligation.due_date] = (
            by_date.get(obligation.due_date, 0) + obligation.shares
        )
    dates = sorted(by_date)
    cumulative: list[int] = []
    running = 0
    for due_date in dates:
        running += by_date[due_date]
        cumulative.append(running)
    return dates, cumulative, running


def _worst_contribution(values: Sequence[int], borrowers: Sequence[str]) -> tuple[int, str | None]:
    if not borrowers:
        return 0, None
    maximum = max(values)
    if maximum == 0:
        return 0, None
    failed = min(
        borrowers[index] for index, value in enumerate(values) if value == maximum
    )
    return maximum, failed


class _SelectionState:
    """Incrementally maintained projection for a subset of pending batches."""

    def __init__(
        self,
        *,
        dates: Sequence[date],
        available_shares: int,
        fixed_batches: Sequence[PlanBatch],
        borrowers: Sequence[str],
    ) -> None:
        self.dates = dates
        self.borrowers = borrowers
        self.borrower_index = {name: index for index, name in enumerate(borrowers)}
        # base[i]: cumulative shares from the book plus all committed recalls
        #          on due date i.
        self.base: list[int] = [available_shares] * len(dates)
        # contributions[i][b]: unarrived shares from borrower b by date i.
        self.contributions: list[list[int]] = [[0] * len(borrowers) for _ in dates]
        for batch in fixed_batches:
            self.add_fixed(batch)
        # Later deadlines carry the largest cumulative requirement and are
        # usually the binding ones; checking them first speeds up the
        # exhaustive subset scan without changing the result.
        self.check_order = list(range(len(dates) - 1, -1, -1))
        self.cost = 0

    def add_fixed(self, batch: PlanBatch) -> None:
        index = self.borrower_index[batch.borrower]
        for date_index, due_date in enumerate(self.dates):
            if batch.expected_arrival <= due_date:
                self.base[date_index] += batch.shares
                self.contributions[date_index][index] += batch.shares

    def apply(self, candidate: _Candidate, sign: int) -> None:
        self.cost += sign * candidate.recall_fee
        for date_index in range(candidate.start_index, len(self.dates)):
            delta = sign * candidate.shares
            self.base[date_index] += delta
            self.contributions[date_index][candidate.borrower_index] += delta

    def feasible(self, required: Sequence[int]) -> bool:
        for date_index in self.check_order:
            contributions = self.contributions[date_index]
            if self.base[date_index] - max(contributions, default=0) < required[date_index]:
                return False
        return True

    def projection_rows(self, required: Sequence[int]) -> list[dict]:
        rows: list[dict] = []
        for date_index, due_date in enumerate(self.dates):
            worst, failed = _worst_contribution(
                self.contributions[date_index], self.borrowers
            )
            worst_available = self.base[date_index] - worst
            rows.append(
                {
                    "due_date": due_date,
                    "required_cumulative": required[date_index],
                    "all_batches_available_cumulative": self.base[date_index],
                    "worst_case_available_cumulative": worst_available,
                    "worst_case_failed_borrower": failed,
                    "buffer": worst_available - required[date_index],
                }
            )
        return rows


def _candidate_for(
    batch: PlanBatch, dates: Sequence[date], borrower_index: dict[str, int]
) -> _Candidate:
    start = len(dates)
    for index, due_date in enumerate(dates):
        if batch.expected_arrival <= due_date:
            start = index
            break
    return _Candidate(
        batch_id=batch.id,
        shares=batch.shares,
        recall_fee=batch.recall_fee,
        borrower_index=borrower_index[batch.borrower],
        start_index=start,
    )


def _selected_ids(mask: int, candidates: Sequence[_Candidate]) -> tuple[int, ...]:
    return tuple(
        sorted(
            candidate.batch_id
            for index, candidate in enumerate(candidates)
            if mask & (1 << index)
        )
    )


def build_plan(
    *,
    available_shares: int,
    obligations: Sequence[PlanObligation],
    batches: Sequence[PlanBatch],
) -> dict:
    """Return the cheapest set of new recall letters, or the worst gaps.

    ``obligations`` must contain open obligations only.
    """

    dates, required, open_requirement = _requirements(obligations)
    fixed_batches = [batch for batch in batches if batch.status == "recalled"]
    pending_batches = [batch for batch in batches if batch.status == "pending"]
    fixed_ids = sorted(batch.id for batch in fixed_batches)
    # "Letter every remaining batch" is the no-solution report's scenario.  It
    # includes pending batches that arrive too late to help any deadline,
    # because the trader would still have sent those letters.
    all_pending_fee = sum(batch.recall_fee for batch in pending_batches)

    if not dates:
        return {
            "feasible": True,
            "current_available_shares": available_shares,
            "open_requirement_shares": 0,
            "new_recalls": [],
            "new_recall_letters": [],
            "new_recall_shares": 0,
            "new_fee_total": 0,
            "already_recalled": fixed_ids,
            "projection": [],
            "no_solution": None,
        }

    borrowers = sorted({batch.borrower for batch in fixed_batches + pending_batches})
    state = _SelectionState(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=fixed_batches,
        borrowers=borrowers,
    )
    # A letter whose stock cannot arrive by the last due date can never help
    # any deadline and only adds fee, so it is not a candidate at all.
    candidates = [
        candidate
        for candidate in (
            _candidate_for(batch, dates, state.borrower_index)
            for batch in pending_batches
        )
        if candidate.start_index < len(dates)
    ]
    candidate_by_id = {candidate.batch_id: candidate for candidate in candidates}
    all_mask = (1 << len(candidates)) - 1

    def result(mask: int, fee: int) -> dict:
        ids = _selected_ids(mask, candidates)
        return {
            "feasible": True,
            "current_available_shares": available_shares,
            "open_requirement_shares": open_requirement,
            "new_recalls": list(ids),
            "new_recall_letters": [],
            "new_recall_shares": sum(candidate_by_id[i].shares for i in ids),
            "new_fee_total": fee,
            "already_recalled": fixed_ids,
            "projection": state.projection_rows(required),
            "no_solution": None,
        }

    if not candidates:
        if state.feasible(required):
            return result(0, 0)
        return _no_solution_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            required=required,
            state=state,
            fixed_ids=fixed_ids,
            pending_fee=all_pending_fee,
        )

    # Feasibility is monotone in the selected set.  If even every pending
    # letter is not enough, no subset can be, so report the requested
    # all-letters worst gaps without enumerating subsets.
    for candidate in candidates:
        state.apply(candidate, 1)
    if not state.feasible(required):
        return _no_solution_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            required=required,
            state=state,
            fixed_ids=fixed_ids,
            pending_fee=all_pending_fee,
        )

    # A greedy pass over the full set yields a cheap, feasible upper bound:
    # drop the most expensive letters first whenever robustness is retained.
    best_key: tuple[int, int, tuple[int, ...]] = (
        state.cost,
        len(candidates),
        _selected_ids(all_mask, candidates),
    )
    best_mask = all_mask
    kept = [True] * len(candidates)
    for index in sorted(
        range(len(candidates)),
        key=lambda i: (-candidates[i].recall_fee, -candidates[i].shares, candidates[i].batch_id),
    ):
        state.apply(candidates[index], -1)
        if state.feasible(required):
            kept[index] = False
        else:
            state.apply(candidates[index], 1)
    greedy_mask = sum(1 << index for index, keep in enumerate(kept) if keep)
    greedy_ids = _selected_ids(greedy_mask, candidates)
    greedy_key = (state.cost, len(greedy_ids), greedy_ids)
    if greedy_key < best_key:
        best_key, best_mask = greedy_key, greedy_mask

    # Exhaustive Gray-code enumeration of every subset.  Each step changes
    # one batch, so the projection updates in O(number of due dates).  Costs
    # are non-negative: any subset already at or above the best fee cannot
    # win, but equal-fee subsets still need the count/id tie-breaks.
    for index in range(len(candidates)):
        if kept[index]:
            state.apply(candidates[index], -1)
    previous_mask = 0
    if state.feasible(required):
        best_key, best_mask = (0, 0, ()), 0
    for gray in range(1, 1 << len(candidates)):
        if best_key[0] == 0 and best_key[1] == 0:
            # Empty (or fee-free, letter-free) plan: nothing can beat it.
            break
        mask = gray ^ (gray >> 1)
        changed = mask ^ previous_mask
        changed_index = (changed & -changed).bit_length() - 1
        state.apply(candidates[changed_index], 1 if mask & changed else -1)
        previous_mask = mask
        if state.cost > best_key[0] or not state.feasible(required):
            continue
        ids = _selected_ids(mask, candidates)
        key = (state.cost, len(ids), ids)
        if key < best_key:
            best_key, best_mask = key, mask

    # Rebuild the winning projection from the book.
    final_state = _SelectionState(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=fixed_batches,
        borrowers=borrowers,
    )
    for index, candidate in enumerate(candidates):
        if best_mask & (1 << index):
            final_state.apply(candidate, 1)
    state = final_state
    return result(best_mask, best_key[0])


def _no_solution_result(
    *,
    available_shares: int,
    open_requirement: int,
    required: Sequence[int],
    state: _SelectionState,
    fixed_ids: Sequence[int],
    pending_fee: int,
) -> dict:
    rows: list[dict] = []
    for date_index, due_date in enumerate(state.dates):
        worst, failed = _worst_contribution(
            state.contributions[date_index], state.borrowers
        )
        all_available = state.base[date_index]
        worst_available = all_available - worst
        rows.append(
            {
                "due_date": due_date,
                "required_cumulative": required[date_index],
                "all_batches_available_cumulative": all_available,
                "worst_case_available_cumulative": worst_available,
                "worst_case_failed_borrower": failed,
                "gap": max(0, required[date_index] - worst_available),
                "all_batches_gap": max(0, required[date_index] - all_available),
            }
        )
    return {
        "feasible": False,
        "current_available_shares": available_shares,
        "open_requirement_shares": open_requirement,
        "new_recalls": [],
        "new_recall_letters": [],
        "new_recall_shares": 0,
        "new_fee_total": 0,
        "already_recalled": list(fixed_ids),
        "projection": [],
        "no_solution": {
            "reason": (
                "即使对所有剩余批次发函，在任一借券方的全部未到账批次都落空时，"
                "仍无法满足各到期日的累计还券要求"
            ),
            "all_batches_new_fee_total": pending_fee,
            "dates": rows,
            "worst_gap_total": sum(row["gap"] for row in rows),
        },
    }
