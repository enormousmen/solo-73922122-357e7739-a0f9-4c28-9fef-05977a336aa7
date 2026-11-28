"""End-to-end tests against the FastAPI app (no network, no Docker needed).

Run with:  python -m pytest -q
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.main import app

TOPOLOGY = {
    "branches": [
        {"code": "P1", "limit_w": 3000},
        {"code": "P2", "limit_w": 2100},
        {"code": "P3", "limit_w": 3000},
        {"code": "P4", "limit_w": 2900},
    ],
    "servers": [
        {"id": "app-01", "power_w": 900, "feeds": ["P1", "P2"]},
        {"id": "app-02", "power_w": 800, "feeds": ["P1", "P2"]},
        {"id": "db-01", "power_w": 1000, "feeds": ["P3", "P4"]},
        {"id": "db-02", "power_w": 800, "feeds": ["P3", "P4"]},
        {"id": "nas-01", "power_w": 400, "feeds": ["P3", "P4"]},
        {"id": "web-01", "power_w": 700, "feeds": ["P2", "P4"]},
        {"id": "edge-01", "power_w": 300, "feeds": ["P4"]},
    ],
}

EXPECTED_INITIAL = {"P1": 850.0, "P2": 1200.0, "P3": 1100.0, "P4": 1750.0}


@pytest.fixture()
def client():
    with TestClient(app) as test_client:
        response = test_client.post("/api/rack/configure", json=TOPOLOGY)
        assert response.status_code == 201, response.text
        yield test_client


def wait_for(client, job_id: str, *statuses: str, timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    job = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/maintenance/{job_id}")
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in statuses:
            return job
        time.sleep(0.02)
    pytest.fail(f"job {job_id} never reached {statuses}: {job}")  # pragma: no cover


def submit(client, branch: str, **simulator) -> dict:
    response = client.post(
        "/api/maintenance",
        json={"branch": branch, "simulator": simulator},
    )
    assert response.status_code == 202, response.text
    return response.json()


def loads(client) -> dict[str, float]:
    rack = client.get("/api/rack").json()
    return {branch["code"]: branch["load_w"] for branch in rack["branches"]}


def test_initial_split_loads(client):
    rack = client.get("/api/rack").json()
    assert loads(client) == EXPECTED_INITIAL
    assert all(branch["open"] is False for branch in rack["branches"])
    assert rack["safe"] is True
    # Dual-fed servers split evenly; edge-01 is single-wired to P4.
    p4 = next(branch for branch in rack["branches"] if branch["code"] == "P4")
    edge = next(item for item in p4["powered_by"] if item["server_id"] == "edge-01")
    assert edge == {"server_id": "edge-01", "watts": 300.0, "mode": "full"}


def test_single_open_transfers_full_power(client):
    job = wait_for(client, submit(client, "P1")["job_id"], "completed")
    assert job["receipt"]["status"] == "received"
    assert job["loads_after_open"] == {
        "P1": 0.0,
        "P2": 2050.0,
        "P3": 1100.0,
        "P4": 1750.0,
    }
    # app-01/app-02 lost P1 and now draw full power from their other feed.
    assert loads(client) == job["loads_after_open"]


def test_second_open_is_allowed_then_third_is_rejected(client):
    wait_for(client, submit(client, "P1")["job_id"], "completed")
    second = wait_for(client, submit(client, "P3")["job_id"], "completed")
    assert second["loads_after_open"]["P4"] == 2850.0
    assert second["loads_after_open"]["P3"] == 0.0

    third = submit(client, "P2")
    rejected = wait_for(client, third["job_id"], "rejected")
    assert rejected["opened_at"] is None
    assert rejected["receipt"]["status"] == "not_issued"

    detail = client.get(f"/api/maintenance/{third['job_id']}/rejection").json()
    assert detail["rejected"] is True
    assert detail["breaker_moved"] is False
    codes = {reason["code"] for reason in detail["reasons"]}
    assert codes == {"BRANCH_OVERLOAD", "SERVER_UNPOWERED"}
    overload = next(r for r in detail["reasons"] if r["code"] == "BRANCH_OVERLOAD")
    assert overload["details"]["branch"] == "P4"
    assert overload["details"]["load_w"] == 3200.0
    assert overload["details"]["limit_w"] == 2900.0
    unpowered = {
        r["details"]["server_id"]
        for r in detail["reasons"]
        if r["code"] == "SERVER_UNPOWERED"
    }
    assert unpowered == {"app-01", "app-02"}

    # P2 never moved, and the live snapshot still shows it closed.
    rack = client.get("/api/branches").json()
    assert {b["code"]: b["open"] for b in rack["branches"]}["P2"] is False


def test_single_wired_server_blocks_its_branch(client):
    job = wait_for(client, submit(client, "P4")["job_id"], "rejected")
    assert [r["code"] for r in job["rejection_reasons"]] == ["SERVER_UNPOWERED"]
    assert job["rejection_reasons"][0]["details"]["server_id"] == "edge-01"
    # Rejection happens before the breaker moves.
    assert job["timeline"][-1]["event"] == "rejected"
    assert all(
        entry["event"] != "breaker_opened" for entry in job["timeline"]
    )


def test_held_command_lets_independent_maintenance_finish(client):
    held = submit(client, "P3", hold=True)
    assert held["status"] == "held"

    independent = wait_for(client, submit(client, "P1")["job_id"], "completed")
    assert independent["loads_after_open"]["P2"] == 2050.0

    still_held = client.get(f"/api/maintenance/{held['job_id']}").json()
    assert still_held["status"] == "held"
    assert still_held["opened_at"] is None
    assert loads(client)["P3"] == 1100.0

    released = client.post(f"/api/maintenance/{held['job_id']}/release")
    assert released.status_code == 200
    assert released.json()["released"] is True
    done = wait_for(client, held["job_id"], "completed")
    assert done["loads_after_open"] == {
        "P1": 0.0,
        "P2": 2050.0,
        "P3": 0.0,
        "P4": 2850.0,
    }


def test_held_command_is_revalidated_on_release(client):
    held = submit(client, "P2", hold=True)
    assert held["status"] == "held"
    wait_for(client, submit(client, "P1")["job_id"], "completed")

    # While P2 waited, P1 opened, so app-01/app-02 now have no live feed if
    # P2 is also opened.  The release must be refused at that point.
    client.post(f"/api/maintenance/{held['job_id']}/release")
    rejected = wait_for(client, held["job_id"], "rejected")
    codes = {r["code"] for r in rejected["rejection_reasons"]}
    assert codes == {"SERVER_UNPOWERED"}
    assert rejected["opened_at"] is None
    assert loads(client)["P2"] == 2050.0


def test_hold_timeout_releases_and_opens(client):
    job = submit(client, "P1", hold=True, hold_seconds=0.05)
    assert job["status"] == "held"
    completed = wait_for(client, job["job_id"], "completed")
    events = [entry["event"] for entry in completed["timeline"]]
    assert "hold_expired" in events
    assert completed["simulator"]["hold_seconds"] == 0.05
    assert completed["opened_at"] is not None


def test_dropped_receipt_requires_verification(client):
    job = submit(client, "P1", drop_receipt=True)
    lost = wait_for(client, job["job_id"], "receipt_lost")
    assert lost["receipt"]["status"] == "lost"
    assert lost["opened_at"] is not None
    # The breaker physically opened even though no receipt came back.
    assert loads(client)["P1"] == 0.0

    verified = client.post(f"/api/maintenance/{job['job_id']}/verify").json()
    assert verified["verified"] is True
    assert verified["job"]["status"] == "verified"
    assert verified["job"]["verification"]["breaker_open"] is True
    assert verified["job"]["verification"]["loads"]["P1"] == 0.0

    # Verifying twice is idempotent.
    again = client.post(f"/api/maintenance/{job['job_id']}/verify").json()
    assert again["job"]["status"] == "verified"


def test_held_job_with_dropped_receipt_after_interleaving(client):
    held = submit(client, "P1", hold=True, drop_receipt=True)
    assert held["status"] == "held"
    # P3 finishes while P1 is held.
    wait_for(client, submit(client, "P3")["job_id"], "completed")
    client.post(f"/api/maintenance/{held['job_id']}/release")
    lost = wait_for(client, held["job_id"], "receipt_lost")
    assert lost["loads_after_open"] == {
        "P1": 0.0,
        "P2": 2050.0,
        "P3": 0.0,
        "P4": 2850.0,
    }
    verified = client.post(f"/api/maintenance/{held['job_id']}/verify").json()
    assert verified["job"]["status"] == "verified"


def test_verify_rejects_completed_job(client):
    job = wait_for(client, submit(client, "P1")["job_id"], "completed")
    response = client.post(f"/api/maintenance/{job['job_id']}/verify")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "JOB_NOT_AWAITING_VERIFICATION"


def test_release_non_held_job_is_rejected(client):
    job = wait_for(client, submit(client, "P1")["job_id"], "completed")
    response = client.post(f"/api/maintenance/{job['job_id']}/release")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "JOB_NOT_HELD"


def test_unknown_branch_and_job(client):
    response = client.post("/api/maintenance", json={"branch": "P9"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "UNKNOWN_BRANCH"

    response = client.get("/api/maintenance/mnt_missing")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "UNKNOWN_JOB"


def test_job_listing_and_filter(client):
    first = submit(client, "P1")
    wait_for(client, first["job_id"], "completed")
    second = submit(client, "P2")
    wait_for(client, second["job_id"], "rejected")

    listing = client.get("/api/maintenance").json()
    assert listing["count"] == 2
    completed = client.get("/api/maintenance?status=completed").json()
    assert [job["job_id"] for job in completed["jobs"]] == [first["job_id"]]
    rejected = client.get("/api/maintenance?status=rejected").json()
    assert [job["job_id"] for job in rejected["jobs"]] == [second["job_id"]]


def test_requires_configured_rack():
    from app.main import store

    async def clear_store() -> None:
        async with store.lock:
            store.generation += 1
            for task in list(store.tasks):
                task.cancel()
            store.tasks.clear()
            store.branches.clear()
            store.servers.clear()
            store.jobs.clear()
            store.job_ids.clear()

    with TestClient(app) as fresh:
        fresh.portal.call(clear_store)
        response = fresh.get("/api/rack")
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "RACK_NOT_CONFIGURED"


def test_configuration_rejects_unsafe_initial_state():
    with TestClient(app) as fresh:
        unsafe = {
            "branches": [
                {"code": "P1", "limit_w": 400},
                {"code": "P2", "limit_w": 3000},
                {"code": "P3", "limit_w": 3000},
                {"code": "P4", "limit_w": 3000},
            ],
            "servers": [
                {"id": "s1", "power_w": 900, "feeds": ["P1", "P2"]},
            ],
        }
        response = fresh.post("/api/rack/configure", json=unsafe)
        assert response.status_code == 422
        body = response.json()
        assert body["error"]["code"] == "INVALID_TOPOLOGY"
        reasons = body["error"]["details"]["reasons"]
        assert [reason["code"] for reason in reasons] == ["BRANCH_OVERLOAD"]
        assert reasons[0]["details"]["load_w"] == 450.0


def test_configuration_rejects_unknown_feed_and_bad_count():
    with TestClient(app) as fresh:
        bad = {
            "branches": [
                {"code": "P1", "limit_w": 3000},
                {"code": "P2", "limit_w": 3000},
                {"code": "P3", "limit_w": 3000},
            ],
            "servers": [
                {"id": "s1", "power_w": 100, "feeds": ["P1", "P9"]},
            ],
        }
        response = fresh.post("/api/rack/configure", json=bad)
        assert response.status_code == 422
        codes = {
            reason["code"]
            for reason in response.json()["error"]["details"]["reasons"]
        }
        assert codes == {"BRANCH_COUNT", "UNKNOWN_FEED"}


def test_configuration_shape_errors():
    with TestClient(app) as fresh:
        bad = {
            "branches": [{"code": "P1", "limit_w": 3000}],
            "servers": [
                {"id": "s1", "power_w": 100, "feeds": ["P1", "P2", "P3"]},
            ],
        }
        response = fresh.post("/api/rack/configure", json=bad)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "REQUEST_VALIDATION"


def test_simulator_validation():
    with TestClient(app) as fresh:
        fresh.post("/api/rack/configure", json=TOPOLOGY)
        response = fresh.post(
            "/api/maintenance",
            json={"branch": "P1", "simulator": {"hold_seconds": 1}},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "REQUEST_VALIDATION"


def test_reconfiguration_cancels_live_jobs():
    with TestClient(app) as fresh:
        fresh.post("/api/rack/configure", json=TOPOLOGY)
        held = submit(fresh, "P3", hold=True)
        fresh.post("/api/rack/configure", json=TOPOLOGY)
        assert fresh.get(f"/api/maintenance/{held['job_id']}").status_code == 404
        assert loads(fresh) == EXPECTED_INITIAL


def test_simultaneous_requests_cannot_both_open_unsafe_pair(client):
    """Two opens racing must be applied one at a time against live state."""
    import threading

    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}

    def fire(branch: str) -> None:
        barrier.wait()
        results[branch] = submit(client, branch)

    threads = [threading.Thread(target=fire, args=(code,)) for code in ("P1", "P2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # P1 and P2 are the only feeds of app-01/app-02, so at most one of them
    # may open.  Whichever loses the race must be refused, not executed.
    finals = {
        branch: wait_for(client, job["job_id"], "completed", "rejected")
        for branch, job in results.items()
    }
    statuses = sorted(job["status"] for job in finals.values())
    assert statuses == ["completed", "rejected"]
    loser = next(job for job in finals.values() if job["status"] == "rejected")
    assert loser["opened_at"] is None
    assert {"SERVER_UNPOWERED"} <= {
        reason["code"] for reason in loser["rejection_reasons"]
    }

    rack = client.get("/api/rack").json()
    assert rack["safe"] is True
    assert all(server["powered"] for server in rack["servers"])
    for branch in rack["branches"]:
        assert branch["load_w"] <= branch["limit_w"] + 1e-6
        assert branch["open"] is False or branch["load_w"] == 0.0


def test_random_sequences_never_break_the_invariant():
    """Model-level sweep: any accepted open keeps every server powered."""
    import random

    from app.domain import Branch, Server, compute_state

    branches = [
        Branch("P1", 3000),
        Branch("P2", 2100),
        Branch("P3", 3000),
        Branch("P4", 2900),
    ]
    servers = [
        Server("app-01", 900, ("P1", "P2")),
        Server("app-02", 800, ("P1", "P2")),
        Server("db-01", 1000, ("P3", "P4")),
        Server("db-02", 800, ("P3", "P4")),
        Server("nas-01", 400, ("P3", "P4")),
        Server("web-01", 700, ("P2", "P4")),
        Server("edge-01", 300, ("P4",)),
    ]
    rng = random.Random(20261128)
    for _ in range(200):
        live = [Branch(b.code, b.limit_w) for b in branches]
        for _ in range(rng.randint(1, 8)):
            code = rng.choice([b.code for b in live if not b.open])
            proposed = compute_state(live, servers, code)
            if proposed.reasons:
                # A refusal must leave state untouched.
                assert compute_state(live, servers).reasons == []
                continue
            for target in live:
                if target.code == code:
                    target.open = True
            live_result = compute_state(live, servers)
            assert live_result.reasons == []
            assert live_result.unpowered_servers == []
            for target in live:
                if not target.open:
                    assert live_result.loads[target.code] <= target.limit_w + 1e-6
            # Power conservation: every powered server draws exactly once.
            assert abs(
                sum(live_result.loads.values())
                - sum(server.power_w for server in servers)
            ) < 1e-6


def test_second_request_for_same_branch_is_refused(client):
    first = wait_for(client, submit(client, "P1")["job_id"], "completed")
    again = wait_for(client, submit(client, "P1")["job_id"], "rejected")
    assert again["opened_at"] is None
    assert [r["code"] for r in again["rejection_reasons"]] == ["BRANCH_ALREADY_OPEN"]
    rejection = client.get(f"/api/maintenance/{again['job_id']}/rejection").json()
    assert rejection["breaker_moved"] is False
    # The first job remains the recorded owner of that breaker.
    p1 = next(b for b in client.get("/api/branches").json()["branches"] if b["code"] == "P1")
    assert p1["last_job_id"] == first["job_id"]
