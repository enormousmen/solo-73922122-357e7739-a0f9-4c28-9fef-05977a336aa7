# Rack PDU maintenance drill (FastAPI)

A local rehearsal for servicing a rack's input branches: open one PDU feed for
maintenance while **every server stays powered** and **every branch that stays
closed remains within its power limit**. The built-in simulator can withhold the
open command and can drop the acknowledgement after the breaker has already
opened, and the service lets you verify the real breaker state and audit why a
request was refused.

## Rules the service enforces

* Four branches, each with a power cap (`limit_w`).
* Each server has one or two feeds and a fixed power draw.
  * Two closed feeds → power splits evenly (50/50).
  * One closed feed → that feed carries the server's full power.
  * No closed feed → the server is unpowered → request refused.
* A branch is only opened if, **after** opening it, every server has a closed
  feed and every closed branch is at or below its limit.
* Safety is re-checked against live state immediately before the breaker moves.
  A command the simulator withheld is re-evaluated when it is released, so
  maintenance finished in the meantime can turn a pending open into a refusal.
* Jobs are independent: a held command does not block other maintenance, and
  their receipts/loads are reported separately.

Nothing here models generators, UPS ride-through or current inrush; it is a
load-sharing drill, not an electrical design tool.

## Run it

```bash
docker compose up --build -d                  # service on http://127.0.0.1:8000
docker compose --profile demo run --rm demo   # scripted walkthrough (see below)
docker compose down
```

Without Docker:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
python examples/demo_interleaved.py --base-url http://127.0.0.1:8000
```

Interactive OpenAPI docs: <http://127.0.0.1:8000/docs>.

## API

| Method & path | Purpose |
| --- | --- |
| `POST /api/rack/configure` | Load four branches + servers; starts from all breakers closed. Rejects a topology that is unsafe before any maintenance. |
| `GET /api/rack` | Branches (limit, live load, headroom, open/closed, who draws power) and per-server powered state. |
| `GET /api/branches` | Just the branch load/limit view plus total load. |
| `POST /api/maintenance` | Request to open one branch: `{branch, note?, simulator{hold, hold_seconds, drop_receipt, command_delay_ms, receipt_delay_ms}}`. Returns a job id (202). |
| `GET /api/maintenance` | List jobs (optional `?status=`), newest last. |
| `GET /api/maintenance/{job_id}` | Full job: status, receipt, timeline, loads after open, refusal reasons. |
| `POST /api/maintenance/{job_id}/release` | Release a command the simulator is withholding. |
| `POST /api/maintenance/{job_id}/verify` | After a lost receipt, confirm the breaker is open; records loads, per-branch headroom and power/limit checks. |
| `GET /api/maintenance/{job_id}/rejection` | Why a request was refused, whether the breaker moved, and the loads it was judged against. |
| `GET /health` | Liveness plus a short count summary. |

Job statuses: `queued → executing → opened_awaiting_receipt → completed`
(or `receipt_lost → verified`), with `held` while the simulator withholds the
command and `rejected` when the safety check fails. Every transition is
timestamped in the job's `timeline`.

Errors always use `{"error": {"code", "message", "details"}}`.

### curl walkthrough

```bash
BASE=http://127.0.0.1:8000

# 1. Topology: P2 and P4 are intentionally tight so the last open is refused.
curl -s -X POST $BASE/api/rack/configure -H 'content-type: application/json' -d '{
  "branches": [
    {"code":"P1","limit_w":3000},{"code":"P2","limit_w":2100},
    {"code":"P3","limit_w":3000},{"code":"P4","limit_w":2900}
  ],
  "servers": [
    {"id":"app-01","power_w":900,"feeds":["P1","P2"]},
    {"id":"app-02","power_w":800,"feeds":["P1","P2"]},
    {"id":"db-01","power_w":1000,"feeds":["P3","P4"]},
    {"id":"db-02","power_w":800,"feeds":["P3","P4"]},
    {"id":"nas-01","power_w":400,"feeds":["P3","P4"]},
    {"id":"web-01","power_w":700,"feeds":["P2","P4"]},
    {"id":"edge-01","power_w":300,"feeds":["P4"]}
  ]
}' | python3 -m json.tool

# 2. Withhold the P3 open command.
curl -s -X POST $BASE/api/maintenance -H 'content-type: application/json' \
  -d '{"branch":"P3","simulator":{"hold":true}}' | python3 -m json.tool

# 3. Meanwhile service P1; its acknowledgement is dropped.
curl -s -X POST $BASE/api/maintenance -H 'content-type: application/json' \
  -d '{"branch":"P1","simulator":{"drop_receipt":true}}' | python3 -m json.tool

# 4. The P1 breaker is open but the receipt is lost -> verify it.
curl -s -X POST $BASE/api/maintenance/<P1_JOB_ID>/verify | python3 -m json.tool

# 5. Release P3; it re-checks live state, then opens.
curl -s -X POST $BASE/api/maintenance/<P3_JOB_ID>/release | python3 -m json.tool

# 6. P2 is now unsafe: request refused before the breaker moves.
curl -s -X POST $BASE/api/maintenance -H 'content-type: application/json' \
  -d '{"branch":"P2"}' | python3 -m json.tool
curl -s $BASE/api/maintenance/<P2_JOB_ID>/rejection | python3 -m json.tool
curl -s $BASE/api/branches | python3 -m json.tool
```

`examples/demo_interleaved.py` runs exactly this sequence and asserts each
expectation; it exits non-zero on any mismatch. With compose, run it as a
one-shot container:

```bash
docker compose up --build -d
docker compose --profile demo run --rm demo
docker compose down
```

Expected demo highlights:

```text
P1:   850.0 W / 3000.0 W  headroom 2150.0 W  [closed]
P2:  1200.0 W / 2100.0 W  headroom  900.0 W  [closed]
P3:  1100.0 W / 3000.0 W  headroom 1900.0 W  [closed]
P4:  1750.0 W / 2900.0 W  headroom 1150.0 W  [closed]

P3 job is held while P1 finishes; P1 receipt is lost, then verified.
P3 release re-validates -> loads {P1:0, P2:2050, P3:0, P4:2850}
P2 refused: BRANCH_OVERLOAD P4 would carry 3200.0 W (limit 2900.0 W)
            plus SERVER_UNPOWERED for app-01 and app-02
```

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

22 tests cover initial 50/50 splitting, full-power transfer on a single feed,
sequential interleaved opens, overload and unpowered refusals with their details,
withheld commands (manual release, timeout, re-validation on release), dropped
receipts with verification, racing submissions, a randomized invariant sweep,
error paths and topology validation.

All state is in memory in a single uvicorn worker; restarting the container
resets the drill.
