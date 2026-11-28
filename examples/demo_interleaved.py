#!/usr/bin/env python3
"""Scripted API demo for the rack PDU maintenance drill.

Shows, against a running service:

1. a withheld open command interleaved with another maintenance job that
   finishes first;
2. a breaker that opens but whose acknowledgement is dropped, then verified;
3. a refused open with machine-readable reasons and live branch loads.

Only the standard library is used, so the same script runs on the host or in
the compose ``demo`` service.  Exits non-zero if any expectation fails.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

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


def call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read())
        print(f"  HTTP {exc.code}: {json.dumps(payload, indent=2)}")
        raise SystemExit(f"unexpected HTTP {exc.code} for {method} {path}")


def wait(base: str, job_id: str, *statuses: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = call(base, "GET", f"/api/maintenance/{job_id}")
        if job["status"] in statuses:
            return job
        time.sleep(0.1)
    raise SystemExit(f"job {job_id} did not reach {statuses}: {json.dumps(job, indent=2)}")


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def show_loads(base: str) -> None:
    snapshot = call(base, "GET", "/api/branches")
    for branch in snapshot["branches"]:
        state = "OPEN" if branch["open"] else "closed"
        print(
            f"  {branch['code']}: {branch['load_w']:>7.1f} W / "
            f"{branch['limit_w']:>7.1f} W  headroom {branch['headroom_w']:>7.1f} W  "
            f"[{state}]"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="drill service base URL",
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    step("Configure the rack (four branches, seven servers)")
    call(base, "POST", "/api/rack/configure", TOPOLOGY)
    show_loads(base)

    step("Start maintenance on P3 but withhold the open command")
    held = call(
        base,
        "POST",
        "/api/maintenance",
        {"branch": "P3", "note": "swap PSU cord", "simulator": {"hold": True}},
    )
    print(f"  job {held['job_id']} status={held['status']} (breaker not moved)")

    step("Service P1 meanwhile; its receipt is dropped after the breaker opens")
    p1 = call(
        base,
        "POST",
        "/api/maintenance",
        {"branch": "P1", "note": "replace feed cable", "simulator": {"drop_receipt": True}},
    )
    p1_lost = wait(base, p1["job_id"], "receipt_lost", "completed")
    if p1_lost["status"] != "receipt_lost":
        raise SystemExit("expected the P1 acknowledgement to be dropped")
    print(f"  P1 job {p1['job_id']} status={p1_lost['status']} "
          f"receipt={p1_lost['receipt']['status']}")
    print(f"  loads after P1 open: {p1_lost['loads_after_open']}")

    still_held = call(base, "GET", f"/api/maintenance/{held['job_id']}")
    print(f"  P3 job is still {still_held['status']} while P1 finished")
    assert still_held["status"] == "held"
    assert still_held["opened_at"] is None

    step("Confirm the dropped P1 acknowledgement against the breaker state")
    verified = call(base, "POST", f"/api/maintenance/{p1['job_id']}/verify")
    print(f"  P1 job verified={verified['verified']} "
          f"breaker_open={verified['job']['verification']['breaker_open']}")
    show_loads(base)

    step("Release the withheld P3 command; it re-validates and opens")
    call(base, "POST", f"/api/maintenance/{held['job_id']}/release")
    p3_done = wait(base, held["job_id"], "completed", "rejected")
    print(f"  P3 job status={p3_done['status']} "
          f"loads={p3_done['loads_after_open']}")
    if p3_done["status"] != "completed":
        raise SystemExit("expected P3 to open after release")
    show_loads(base)

    step("Attempt P2; it must be refused before the breaker moves")
    p2 = call(
        base,
        "POST",
        "/api/maintenance",
        {"branch": "P2", "note": "would strand the app servers"},
    )
    p2_done = wait(base, p2["job_id"], "rejected", "completed")
    if p2_done["status"] != "rejected":
        raise SystemExit("expected P2 to be rejected")
    rejection = call(base, "GET", f"/api/maintenance/{p2['job_id']}/rejection")
    print(f"  P2 job status={p2_done['status']} breaker_moved={rejection['breaker_moved']}")
    for reason in rejection["reasons"]:
        print(f"  - {reason['code']}: {reason['message']}")
    if any(entry["event"] == "breaker_opened" for entry in p2_done["timeline"]):
        raise SystemExit("rejected job must not open the breaker")

    step("Final branch state")
    show_loads(base)
    print("\nDemo completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
