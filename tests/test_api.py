"""End-to-end API tests against a temporary SQLite database."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    # Import after the environment is set so ``db.DEFAULT`` lookups use the
    # temporary path.
    import app.db as db_module
    import app.main as main_module

    importlib.reload(db_module)
    importlib.reload(main_module)
    with TestClient(main_module.app) as test_client:
        yield test_client


def setup_book(client, **kwargs):
    response = client.put(
        "/api/book",
        json={"symbol": "600000", "on_hand_shares": kwargs.get("on_hand_shares", 0)},
    )
    assert response.status_code == 200, response.text


def add_batch(client, borrower, shares, arrival, fee):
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


def add_obligation(client, due, shares):
    response = client.post(
        "/api/obligations", json={"due_date": due, "shares": shares}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_book_required_before_data(client):
    response = client.post(
        "/api/obligations", json={"due_date": "2026-12-10", "shares": 10}
    )
    assert response.status_code == 404
    response = client.get("/api/plan")
    assert response.status_code == 404


def test_plan_before_any_obligation_is_feasible_without_letters(client):
    setup_book(client)
    response = client.get("/api/plan")
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is True
    assert body["new_recalls"] == []


def test_limits_are_enforced(client):
    setup_book(client)
    for index in range(12):
        add_obligation(client, "2026-12-10", 1)
    response = client.post(
        "/api/obligations", json={"due_date": "2026-12-10", "shares": 1}
    )
    assert response.status_code == 409
    for index in range(18):
        add_batch(client, "A", 1, "2026-12-01", 0)
    response = client.post(
        "/api/batches",
        json={
            "borrower": "A",
            "shares": 1,
            "expected_arrival": "2026-12-01",
            "recall_fee": 0,
        },
    )
    assert response.status_code == 409


def test_negative_fee_and_zero_shares_rejected(client):
    setup_book(client)
    response = client.post(
        "/api/batches",
        json={
            "borrower": "A",
            "shares": 10,
            "expected_arrival": "2026-12-01",
            "recall_fee": -1,
        },
    )
    assert response.status_code == 422
    response = client.post(
        "/api/obligations", json={"due_date": "2026-12-10", "shares": 0}
    )
    assert response.status_code == 422


def test_full_recall_lifecycle(client):
    setup_book(client, on_hand_shares=20)
    first = add_batch(client, "A", 100, "2026-12-02", 5)
    second = add_batch(client, "B", 80, "2026-12-03", 7)
    third = add_batch(client, "C", 80, "2026-12-04", 7)
    obligation = add_obligation(client, "2026-12-10", 150)

    plan = client.get("/api/plan").json()
    assert plan["feasible"] is True
    assert plan["new_recalls"] == [first, second, third]
    assert plan["new_fee_total"] == 19

    # Send the letters.
    recalled = client.post(
        "/api/recalls", json={"batch_ids": [first, second, third]}
    )
    assert recalled.status_code == 200, recalled.text
    body = recalled.json()
    assert body["new_recalls"] == []
    assert body["new_fee_total"] == 0
    assert sorted(body["already_recalled"]) == [first, second, third]

    # Re-sending a committed letter is a no-op and never double-charges.
    again = client.post("/api/recalls", json={"batch_ids": [first]})
    assert again.status_code == 200
    state = client.get("/api/state").json()
    assert {batch["status"] for batch in state["batches"]} == {"recalled"}

    # Change the expected date of the second batch.
    patched = client.patch(
        f"/api/batches/{second}/expected-arrival",
        json={"expected_arrival": "2026-12-05"},
    )
    assert patched.status_code == 200
    assert patched.json()["expected_arrival"] == "2026-12-05"

    # Settle before arrival: only 20 on hand, 150 needed -> unchanged.
    blocked = client.post(
        f"/api/obligations/{obligation}/settle", json={"shares": 150}
    )
    assert blocked.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 20

    # Confirm the first batch, then a retry must not credit it twice.
    arrived = client.post(f"/api/batches/{first}/arrive")
    assert arrived.status_code == 200
    retry = client.post(f"/api/batches/{first}/arrive")
    assert retry.status_code == 200
    assert client.get("/api/state").json()["book"]["available_shares"] == 120

    # 120 < 150 still cannot settle.
    assert (
        client.post(
            f"/api/obligations/{obligation}/settle", json={"shares": 150}
        ).status_code
        == 409
    )

    # Reporting the wrong share count is rejected even when stock suffices.
    assert (
        client.post(
            f"/api/obligations/{obligation}/settle", json={"shares": 149}
        ).status_code
        == 409
    )

    # Confirm the second batch: 200 available, settle 150, leaving 50.
    assert client.post(f"/api/batches/{second}/arrive").status_code == 200
    settled = client.post(
        f"/api/obligations/{obligation}/settle", json={"shares": 150}
    )
    assert settled.status_code == 200, settled.text
    assert settled.json()["settled_shares"] == 150
    assert settled.json()["available_shares_before"] == 200
    assert settled.json()["available_shares_after"] == 50
    assert settled.json()["obligation"]["status"] == "settled"

    # Double settlement is rejected and does not move the book.
    assert (
        client.post(
            f"/api/obligations/{obligation}/settle", json={"shares": 150}
        ).status_code
        == 409
    )
    assert client.get("/api/state").json()["book"]["available_shares"] == 50


def test_arrival_requires_a_letter(client):
    setup_book(client)
    batch_id = add_batch(client, "A", 10, "2026-12-02", 0)
    response = client.post(f"/api/batches/{batch_id}/arrive")
    assert response.status_code == 409


def test_expected_arrival_cannot_change_after_arrival(client):
    setup_book(client)
    batch_id = add_batch(client, "A", 10, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    response = client.patch(
        f"/api/batches/{batch_id}/expected-arrival",
        json={"expected_arrival": "2026-12-09"},
    )
    assert response.status_code == 409


def test_arrived_batch_cannot_be_recalled(client):
    setup_book(client)
    batch_id = add_batch(client, "A", 10, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    response = client.post("/api/recalls", json={"batch_ids": [batch_id]})
    assert response.status_code == 409


def test_infeasible_plan_lists_worst_gaps(client):
    setup_book(client, on_hand_shares=10)
    add_batch(client, "A", 50, "2026-12-02", 1)
    add_batch(client, "B", 60, "2026-12-03", 1)
    add_obligation(client, "2026-12-02", 100)
    response = client.get("/api/plan")
    assert response.status_code == 200
    body = response.json()
    assert body["feasible"] is False
    assert body["new_recalls"] == []
    dates = body["no_solution"]["dates"]
    assert dates[0]["due_date"] == "2026-12-02"
    assert dates[0]["gap"] > 0


def test_book_correction_rederives_available(client):
    setup_book(client, on_hand_shares=0)
    batch_id = add_batch(client, "A", 100, "2026-12-02", 0)
    client.post("/api/recalls", json={"batch_ids": [batch_id]})
    client.post(f"/api/batches/{batch_id}/arrive")
    add_obligation(client, "2026-12-10", 40)
    response = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 5}
    )
    assert response.status_code == 200
    assert response.json()["available_shares"] == 105
    # Still-open obligations are not deducted; only settled ones are.
    again = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 0}
    )
    assert again.status_code == 200
    assert again.json()["available_shares"] == 100


def test_book_available_matches_ledger_after_full_lifecycle(client):
    setup_book(client, on_hand_shares=10)
    first = add_batch(client, "A", 100, "2026-12-02", 0)
    second = add_batch(client, "B", 100, "2026-12-02", 0)
    obligation = add_obligation(client, "2026-12-10", 150)
    client.post("/api/recalls", json={"batch_ids": [first, second]})
    client.post(f"/api/batches/{first}/arrive")
    client.post(f"/api/batches/{second}/arrive")
    assert (
        client.post(
            f"/api/obligations/{obligation}/settle", json={"shares": 150}
        ).status_code
        == 200
    )
    # on hand 10 + arrived 200 - settled 150 = 60
    assert client.get("/api/state").json()["book"]["available_shares"] == 60


def test_correction_cannot_make_the_book_negative(client):
    setup_book(client, on_hand_shares=100)
    obligation = add_obligation(client, "2026-12-10", 80)
    assert (
        client.post(
            f"/api/obligations/{obligation}/settle", json={"shares": 80}
        ).status_code
        == 200
    )
    response = client.put(
        "/api/book", json={"symbol": "600000", "on_hand_shares": 10}
    )
    assert response.status_code == 409
    assert client.get("/api/state").json()["book"]["available_shares"] == 20


def test_unknown_ids_return_404(client):
    setup_book(client)
    assert client.post("/api/recalls", json={"batch_ids": [999]}).status_code == 404
    assert client.post("/api/batches/999/arrive").status_code == 404
    assert (
        client.post("/api/obligations/999/settle", json={"shares": 1}).status_code
        == 404
    )
    assert (
        client.patch(
            "/api/batches/999/expected-arrival",
            json={"expected_arrival": "2026-12-01"},
        ).status_code
        == 404
    )
