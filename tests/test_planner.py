"""Planner unit tests: fee minimisation, arrival clamping and worst cases.

The robustness rule is deliberately strict: for *each* borrower, all of that
borrower's unarrived batches are allowed to fail together, and the remaining
cumulative stock must still cover every due date.  Consequently any plan that
depends on one borrower alone fails the stress test.
"""

from datetime import date, timedelta

from app.planner import PlanBatch, PlanObligation, build_plan

D0 = date(2026, 12, 1)


def day(offset: int) -> date:
    return D0 + timedelta(days=offset)


def batch(
    batch_id: int,
    borrower: str,
    shares: int,
    arrival: int,
    fee: int,
    status: str = "pending",
) -> PlanBatch:
    return PlanBatch(batch_id, borrower, shares, day(arrival), fee, status)


def obligation(obligation_id: int, due: int, shares: int) -> PlanObligation:
    return PlanObligation(obligation_id, day(due), shares)


def test_no_requirement_needs_no_letter():
    result = build_plan(
        available_shares=100,
        obligations=[],
        batches=[batch(1, "A", 500, 0, 10)],
    )
    assert result["feasible"] is True
    assert result["new_recalls"] == []
    assert result["new_fee_total"] == 0


def test_cheapest_subset_avoids_the_expensive_large_batch():
    # Need 100 on day 10.  B+C+D (60+60+40) survive the loss of the largest
    # borrower (60) with exactly 100 left, for a fee of 11.  A alone is
    # expensive at 50, and A plus anything is costlier than B+C+D.
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 10, 100)],
        batches=[
            batch(1, "A", 100, 1, 50),
            batch(2, "B", 60, 1, 5),
            batch(3, "C", 60, 1, 5),
            batch(4, "D", 40, 1, 1),
        ],
    )
    assert result["feasible"] is True
    assert result["new_recalls"] == [2, 3, 4]
    assert result["new_fee_total"] == 11
    assert result["new_recall_shares"] == 160


def test_arrival_on_due_date_counts_but_late_arrival_does_not():
    batches = [batch(1, "A", 100, 5, 1), batch(2, "B", 100, 5, 1)]
    on_time = build_plan(
        available_shares=0,
        obligations=[obligation(1, 5, 100)],
        batches=batches,
    )
    assert on_time["feasible"] is True
    assert on_time["projection"][0]["buffer"] == 0

    late = build_plan(
        available_shares=0,
        obligations=[obligation(1, 5, 100)],
        batches=[batch(1, "A", 100, 6, 1), batch(2, "B", 100, 6, 1)],
    )
    assert late["feasible"] is False
    assert late["no_solution"]["dates"][0]["gap"] == 100


def test_fixed_recall_is_projected_but_not_charged_again():
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 5, 100)],
        batches=[
            batch(1, "A", 100, 1, 99, status="recalled"),
            batch(2, "B", 100, 1, 7),
        ],
    )
    assert result["feasible"] is True
    assert result["new_recalls"] == [2]
    assert result["new_fee_total"] == 7  # the 99 fee is already committed
    assert result["already_recalled"] == [1]
    assert result["projection"][0]["all_batches_available_cumulative"] == 200


def test_pending_batches_are_not_committed_until_selected():
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 5, 100)],
        batches=[batch(1, "A", 100, 1, 3), batch(2, "B", 100, 1, 4)],
    )
    assert set(result["new_recalls"]) == {1, 2}
    assert result["new_fee_total"] == 7
    assert result["already_recalled"] == []


def test_all_batches_of_one_borrower_may_fail_together():
    # Borrower A has 50+50.  Dropping A entirely must still cover 100 on
    # day 3, so B(60)+D(40) are needed as well.
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 3, 100)],
        batches=[
            batch(1, "A", 50, 1, 1),
            batch(2, "A", 50, 2, 1),
            batch(3, "B", 60, 2, 2),
            batch(4, "D", 40, 2, 2),
            batch(5, "E", 100, 4, 1),  # arrives too late to help
        ],
    )
    assert result["feasible"] is True
    assert result["new_recalls"] == [1, 2, 3, 4]
    assert result["new_fee_total"] == 6
    assert result["projection"][0]["worst_case_failed_borrower"] == "A"
    assert result["projection"][0]["worst_case_available_cumulative"] == 100


def test_late_batches_cannot_rescue_an_earlier_due_date():
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 2, 100), obligation(2, 6, 100)],
        batches=[batch(1, "A", 100, 4, 1), batch(2, "B", 100, 4, 1)],
    )
    assert result["feasible"] is False
    first, second = result["no_solution"]["dates"]
    assert first["gap"] == 100  # nothing has arrived by day 2
    # Both batches land by day 6 and together cover 200, but either borrower
    # alone may fail, leaving exactly 100 against a cumulative need of 200.
    assert second["all_batches_gap"] == 0
    assert second["gap"] == 100


def test_no_solution_reports_all_letters_worst_gap():
    result = build_plan(
        available_shares=10,
        obligations=[obligation(1, 2, 100), obligation(2, 4, 150)],
        batches=[
            batch(1, "A", 50, 1, 1),
            batch(2, "B", 60, 2, 1),
            batch(3, "C", 30, 9, 1),  # too late for both dates
        ],
    )
    assert result["feasible"] is False
    no_solution = result["no_solution"]
    assert no_solution["all_batches_new_fee_total"] == 3
    first, second = no_solution["dates"]
    # Day 2: A lands on day 1 and B on day 2, so all letters give
    # 10+50+60=120; losing borrower B (60) leaves 60.
    assert first["required_cumulative"] == 100
    assert first["all_batches_available_cumulative"] == 120
    assert first["worst_case_available_cumulative"] == 60
    assert first["all_batches_gap"] == 0
    assert first["gap"] == 40
    # By day 4 the cumulative need is 250; A+B give 120, so the book is
    # short even if nobody fails.  C arrives on day 9 and is too late.
    assert second["required_cumulative"] == 250
    assert second["all_batches_available_cumulative"] == 120
    assert second["worst_case_available_cumulative"] == 60
    assert second["all_batches_gap"] == 130
    assert second["gap"] == 190
    assert no_solution["worst_gap_total"] == 230


def test_failure_uses_largest_borrower_not_sum_of_all_borrowers():
    # Two borrowers each lend 100.  Only one may fail at a time, so the
    # worst case keeps 100, not zero.
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 2, 100)],
        batches=[batch(1, "A", 100, 1, 1), batch(2, "B", 100, 1, 1)],
    )
    assert result["new_recalls"] == [1, 2]
    assert result["projection"][0]["worst_case_available_cumulative"] == 100
    assert result["projection"][0]["buffer"] == 0


def test_equal_fee_prefers_fewer_letters_then_lowest_ids():
    result = build_plan(
        available_shares=0,
        obligations=[obligation(1, 5, 100)],
        batches=[
            batch(1, "A", 100, 1, 10),
            batch(2, "B", 100, 1, 10),
            batch(3, "C", 100, 1, 10),
        ],
    )
    assert result["new_fee_total"] == 20
    assert result["new_recalls"] == [1, 2]


def test_available_shares_reduce_the_letters_needed():
    result = build_plan(
        available_shares=100,
        obligations=[obligation(1, 5, 100)],
        batches=[batch(1, "A", 100, 1, 5)],
    )
    # The book alone covers the requirement in every scenario.
    assert result["feasible"] is True
    assert result["new_recalls"] == []
    assert result["new_fee_total"] == 0
