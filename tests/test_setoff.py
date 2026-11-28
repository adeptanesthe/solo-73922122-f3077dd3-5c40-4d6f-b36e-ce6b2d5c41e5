"""End-to-end tests for bilateral set-off booking and remainder settlement."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    import app.db as db_module
    import app.main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    with TestClient(main_module.app) as test_client:
        yield test_client


def setup_book(client, on_hand_shares=0):
    response = client.put(
        "/api/book",
        json={"symbol": "600000", "on_hand_shares": on_hand_shares},
    )
    assert response.status_code == 200, response.text


def add_batch(client, borrower, shares, arrival, fee=0):
    response = client.post(
        "/api/batches",
        json={
            "borrower": borrower,
            "shares": shares,
            "expected_arrival": arrival,
            "recall_fee": fee,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def add_obligation(client, due, shares, lender=None):
    response = client.post(
        "/api/obligations",
        json={"due_date": due, "shares": shares, "lender": lender},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def set_off(client, receipt, batch_id, obligation_id, shares):
    return client.post(
        "/api/set-offs",
        json={
            "receipt_no": receipt,
            "batch_id": batch_id,
            "obligation_id": obligation_id,
            "offset_shares": shares,
        },
    )


def prepare_pair(client, *, borrower="中信证券", batch_shares=100, obligation_shares=80):
    """Recalled-but-not-arrived batch plus an open return to the same lender."""
    setup_book(client, on_hand_shares=10)
    batch_id = add_batch(client, borrower, batch_shares, "2026-12-05")
    obligation_id = add_obligation(client, "2026-12-10", obligation_shares, borrower)
    response = client.post("/api/recalls", json={"batch_ids": [batch_id]})
    assert response.status_code == 200, response.text
    return batch_id, obligation_id


def test_obligation_registers_optional_lender_and_remainder_view(client):
    setup_book(client)
    with_lender = add_obligation(client, "2026-12-10", 100, "中信证券")
    without_lender = add_obligation(client, "2026-12-11", 50)
    state = client.get("/api/state").json()
    rows = {row["id"]: row for row in state["obligations"]}
    assert rows[with_lender]["lender"] == "中信证券"
    assert rows[with_lender]["offset_shares"] == 0
    assert rows[with_lender]["remaining_shares"] == 100
    assert rows[without_lender]["lender"] is None
    assert rows[without_lender]["remaining_shares"] == 50


def test_partial_set_off_reduces_both_remainders_but_not_available(client):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=100, obligation_shares=80
    )
    response = set_off(client, "RCV-001", batch_id, obligation_id, 30)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["receipt_no"] == "RCV-001"
    assert body["counterparty"] == "中信证券"
    assert body["offset_shares"] == 30
    # Original share figures are archived alongside the post-booking margins.
    assert body["batch_original_shares"] == 100
    assert body["obligation_original_shares"] == 80
    assert body["batch_remaining_shares"] == 70
    assert body["obligation_remaining_shares"] == 50

    state = client.get("/api/state").json()
    batch = next(row for row in state["batches"] if row["id"] == batch_id)
    obligation = next(row for row in state["obligations"] if row["id"] == obligation_id)
    assert batch["offset_shares"] == 30
    assert batch["remaining_shares"] == 70
    assert obligation["offset_shares"] == 30
    assert obligation["remaining_shares"] == 50
    # Set-off never moves physical stock: on-hand 10 stays the available figure.
    assert state["book"]["available_shares"] == 10
    assert len(state["set_offs"]) == 1


def test_replayed_receipt_returns_the_same_booking_without_double_booking(client):
    batch_id, obligation_id = prepare_pair(client)
    first = set_off(client, "RCV-002", batch_id, obligation_id, 20)
    assert first.status_code == 201
    second = set_off(client, "RCV-002", batch_id, obligation_id, 20)
    assert second.status_code == 200
    assert second.json() == first.json()

    state = client.get("/api/state").json()
    assert len(state["set_offs"]) == 1
    batch = state["batches"][0]
    obligation = state["obligations"][0]
    assert batch["offset_shares"] == 20
    assert obligation["offset_shares"] == 20
    assert state["book"]["available_shares"] == 10


def test_same_receipt_with_different_payload_is_rejected_and_book_kept(client):
    batch_id, obligation_id = prepare_pair(client)
    other_batch = add_batch(client, "华泰证券", 60, "2026-12-06")
    client.post("/api/recalls", json={"batch_ids": [other_batch]})
    other_obligation = add_obligation(client, "2026-12-12", 60, "华泰证券")

    assert set_off(client, "RCV-003", batch_id, obligation_id, 20).status_code == 201
    # Same receipt number, different legs/amount must be refused.
    changed_leg = set_off(client, "RCV-003", other_batch, other_obligation, 20)
    assert changed_leg.status_code == 409
    changed_amount = set_off(client, "RCV-003", batch_id, obligation_id, 25)
    assert changed_amount.status_code == 409

    state = client.get("/api/state").json()
    assert len(state["set_offs"]) == 1
    assert state["batches"][0]["offset_shares"] == 20
    # The unrelated pair was never touched.
    other = next(row for row in state["batches"] if row["id"] == other_batch)
    assert other["offset_shares"] == 0
    assert state["book"]["available_shares"] == 10


def test_counterparty_mismatch_is_rejected(client):
    batch_id, obligation_id = prepare_pair(client, borrower="中信证券")
    foreign = add_obligation(client, "2026-12-12", 40, "华泰证券")
    response = set_off(client, "RCV-004", batch_id, foreign, 10)
    assert response.status_code == 409
    assert "借券方与出借方不一致" in response.json()["detail"]
    state = client.get("/api/state").json()
    assert state["set_offs"] == []
    assert state["batches"][0]["offset_shares"] == 0


def test_obligation_without_lender_cannot_be_offset(client):
    setup_book(client)
    batch_id = add_batch(client, "中信证券", 100, "2026-12-05")
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    obligation_id = add_obligation(client, "2026-12-10", 80)
    response = set_off(client, "RCV-005", batch_id, obligation_id, 10)
    assert response.status_code == 409
    assert "未登记出借方" in response.json()["detail"]


def test_only_recalled_unarrived_batches_can_be_offset(client):
    setup_book(client)
    pending = add_batch(client, "中信证券", 100, "2026-12-05")
    obligation_id = add_obligation(client, "2026-12-10", 80, "中信证券")
    # Pending batch: no recall letter yet.
    response = set_off(client, "RCV-006", pending, obligation_id, 10)
    assert response.status_code == 409
    client.post("/api/recalls", json={"batch_ids": [pending]})
    # Arrived batch: physical stock already moved, set-off window is closed.
    assert client.post(f"/api/batches/{pending}/arrive").status_code == 200
    response = set_off(client, "RCV-006", pending, obligation_id, 10)
    assert response.status_code == 409
    assert "已整批到账" in response.json()["detail"]
    assert client.get("/api/state").json()["set_offs"] == []


def test_set_off_cannot_exceed_either_remainder(client):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=100, obligation_shares=40
    )
    # Obligation remainder (40) binds first.
    response = set_off(client, "RCV-007", batch_id, obligation_id, 41)
    assert response.status_code == 409
    assert "还券单" in response.json()["detail"]

    # Book a 40-share set-off that exhausts the obligation.
    assert set_off(client, "RCV-007", batch_id, obligation_id, 40).status_code == 201
    # The settled/zero-remainder leg cannot be offset again.
    again = set_off(client, "RCV-008", batch_id, obligation_id, 1)
    assert again.status_code == 409

    # Now the batch remainder binds: 60 left, ask for 61 with a fresh return.
    second_obligation = add_obligation(client, "2026-12-15", 100, "中信证券")
    response = set_off(client, "RCV-009", batch_id, second_obligation, 61)
    assert response.status_code == 409
    assert "借出批次" in response.json()["detail"]

    state = client.get("/api/state").json()
    batch = next(row for row in state["batches"] if row["id"] == batch_id)
    assert batch["remaining_shares"] == 60
    assert len(state["set_offs"]) == 1


def test_zero_offset_shares_rejected_by_validation(client):
    batch_id, obligation_id = prepare_pair(client)
    response = set_off(client, "RCV-010", batch_id, obligation_id, 0)
    assert response.status_code == 422


def test_unknown_legs_return_404(client):
    setup_book(client)
    batch_id = add_batch(client, "中信证券", 100, "2026-12-05")
    obligation_id = add_obligation(client, "2026-12-10", 80, "中信证券")
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    assert set_off(client, "RCV-011", 999, obligation_id, 10).status_code == 404
    assert set_off(client, "RCV-011", batch_id, 999, 10).status_code == 404


def test_plan_counts_only_unsettled_remainders_after_partial_set_off(client):
    setup_book(client, on_hand_shares=0)
    # Three borrowers land before the due date.  The 中信 batch is already
    # recalled; the other two are still pending planner candidates.
    first = add_batch(client, "中信证券", 100, "2026-12-02")
    second = add_batch(client, "华泰证券", 60, "2026-12-02")
    third = add_batch(client, "招商证券", 60, "2026-12-02")
    obligation_id = add_obligation(client, "2026-12-10", 160, "中信证券")
    client.post("/api/recalls", json={"batch_ids": [first]})

    # Offset 90 of the 中信 leg against the return: its trial size drops to 10.
    response = set_off(client, "RCV-012", first, obligation_id, 90)
    assert response.status_code == 201

    plan = client.get("/api/plan").json()
    # The trial now sees a 70-share requirement and a 10-share first batch.
    assert plan["feasible"] is True
    assert plan["open_requirement_shares"] == 70
    assert plan["already_recalled"] == [first]
    letters = {letter["batch_id"]: letter["shares"] for letter in plan["new_recall_letters"]}
    # Both pending batches are needed so no single borrower failure breaks cover.
    assert letters == {second: 60, third: 60}
    projection = plan["projection"][0]
    # All-batches view: 10 (offset remainder) + 60 + 60 = 130 against 70.
    assert projection["all_batches_available_cumulative"] == 130
    # Worst case: one 60-share borrower fails, leaving 10 + 60 = 70, exactly
    # covering the 70-share requirement with no buffer.
    assert projection["worst_case_available_cumulative"] == 70
    assert projection["worst_case_failed_borrower"] in {"华泰证券", "招商证券"}
    assert projection["buffer"] == 0


def test_fully_offset_obligation_drops_out_of_the_trial(client):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=80, obligation_shares=80
    )
    assert set_off(client, "RCV-013", batch_id, obligation_id, 80).status_code == 201
    plan = client.get("/api/plan").json()
    assert plan["feasible"] is True
    assert plan["open_requirement_shares"] == 0
    assert plan["new_recalls"] == []
    # No physical stock ever moved.
    assert client.get("/api/state").json()["book"]["available_shares"] == 10


def test_physical_settlement_requires_the_exact_remainder(client):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=100, obligation_shares=80
    )
    assert set_off(client, "RCV-014", batch_id, obligation_id, 30).status_code == 201
    # The batch's 70-share remainder arrives and is credited physically.
    assert client.post(f"/api/batches/{batch_id}/arrive").status_code == 200
    state = client.get("/api/state").json()
    # on hand 10 + physical remainder 70 = 80.
    assert state["book"]["available_shares"] == 80

    # Zero and wrong figures are refused.
    assert (
        client.post(
            f"/api/obligations/{obligation_id}/settle", json={"shares": 49}
        ).status_code
        == 409
    )
    response = client.post(
        f"/api/obligations/{obligation_id}/settle", json={"shares": 50}
    )
    assert response.status_code == 200, response.text
    assert response.json()["settled_shares"] == 50
    assert response.json()["available_shares_before"] == 80
    assert response.json()["available_shares_after"] == 30
    # Re-settling is rejected and leaves the book alone.
    assert (
        client.post(
            f"/api/obligations/{obligation_id}/settle", json={"shares": 50}
        ).status_code
        == 409
    )
    assert client.get("/api/state").json()["book"]["available_shares"] == 30


def test_fully_offset_batch_has_no_physical_arrival(client):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=80, obligation_shares=80
    )
    assert set_off(client, "RCV-015", batch_id, obligation_id, 80).status_code == 201
    response = client.post(f"/api/batches/{batch_id}/arrive")
    assert response.status_code == 409
    assert "全部抵销" in response.json()["detail"]
    assert client.get("/api/state").json()["book"]["available_shares"] == 10


def test_book_correction_and_restart_keep_physical_caliber(
    client, tmp_path, monkeypatch
):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=100, obligation_shares=80
    )
    assert set_off(client, "RCV-016", batch_id, obligation_id, 30).status_code == 201
    assert client.post(f"/api/batches/{batch_id}/arrive").status_code == 200
    # 10 on hand + 70 physical remainder = 80.
    assert client.get("/api/state").json()["book"]["available_shares"] == 80

    # Correcting the spot base re-derives with the same physical caliber.
    corrected = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 25}
    )
    assert corrected.status_code == 200
    assert corrected.json()["available_shares"] == 95

    # Restart: re-open the same database file and confirm persistence.
    import app.db as db_module
    import app.main as main_module

    with TestClient(main_module.app) as restarted:
        state = restarted.get("/api/state").json()
        assert state["book"]["available_shares"] == 95
        assert len(state["set_offs"]) == 1
        assert state["set_offs"][0]["receipt_no"] == "RCV-016"
        # Replaying the receipt after restart is still the same booking.
        replay = set_off(restarted, "RCV-016", batch_id, obligation_id, 30)
        assert replay.status_code == 200
        assert replay.json()["batch_remaining_shares"] == 70
        assert restarted.get("/api/state").json()["book"]["available_shares"] == 95


def test_settled_leg_removes_offset_from_recomputed_book(client):
    batch_id, obligation_id = prepare_pair(
        client, batch_shares=100, obligation_shares=80
    )
    assert set_off(client, "RCV-017", batch_id, obligation_id, 30).status_code == 201
    assert client.post(f"/api/batches/{batch_id}/arrive").status_code == 200
    # 10 + 70 = 80; physically settle the 50-share obligation remainder.
    response = client.post(
        f"/api/obligations/{obligation_id}/settle", json={"shares": 50}
    )
    assert response.status_code == 200
    assert response.json()["available_shares_after"] == 30
    # Re-derive via a no-op correction: 10 + 70 arrived - 50 settled = 30.
    corrected = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 10}
    )
    assert corrected.json()["available_shares"] == 30
