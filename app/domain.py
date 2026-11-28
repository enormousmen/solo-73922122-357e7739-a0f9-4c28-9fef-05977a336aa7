"""Domain model for the rack PDU maintenance drill.

The physical topology is deliberately small: four input branches (PDUs) and a
set of servers, each wired to one or two branches.  A maintenance job opens
exactly one branch.  The rules are:

* a server with two closed feeds splits its power evenly across them;
* a server with one closed feed (the other feed open, or single-wired) draws
  its full power from that feed;
* a server with no closed feed is unpowered -> the open must be rejected;
* every branch that remains closed must stay within its configured limit.

Validation is always performed against the *current* set of open branches, so
opening branches one after another is safe, and a command that was parked by
the simulator is re-validated when it is finally released.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

EPS = 1e-6

# Job states.
QUEUED = "queued"
HELD = "held"
EXECUTING = "executing"
OPENED_AWAITING_RECEIPT = "opened_awaiting_receipt"
COMPLETED = "completed"
RECEIPT_LOST = "receipt_lost"
VERIFIED = "verified"
REJECTED = "rejected"
FAILED = "failed"

TERMINAL_STATES = frozenset({COMPLETED, VERIFIED, REJECTED, FAILED})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def round_w(value: float) -> float:
    return round(value, 3)


def make_reason(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "details": details}


@dataclass
class Branch:
    code: str
    limit_w: float
    open: bool = False
    last_changed_at: datetime | None = None
    last_job_id: str | None = None


@dataclass(frozen=True)
class Server:
    id: str
    power_w: float
    feeds: tuple[str, ...]


@dataclass(frozen=True)
class SimulatorOptions:
    hold: bool = False
    hold_seconds: float | None = None
    drop_receipt: bool = False
    command_delay_ms: int = 0
    receipt_delay_ms: int = 0


@dataclass(frozen=True)
class Contribution:
    server_id: str
    watts: float
    mode: str


@dataclass
class LoadResult:
    loads: dict[str, float]
    contributors: dict[str, list[Contribution]]
    unpowered_servers: list[str]
    reasons: list[dict[str, Any]]


@dataclass
class MaintenanceJob:
    id: str
    branch: str
    note: str | None
    simulator: SimulatorOptions
    status: str
    created_at: datetime
    updated_at: datetime
    receipt: str = "not_issued"
    receipt_at: datetime | None = None
    opened_at: datetime | None = None
    checked_at: datetime | None = None
    verified_at: datetime | None = None
    loads_after_open: dict[str, float] | None = None
    rejection_reasons: list[dict[str, Any]] = field(default_factory=list)
    verification: dict[str, Any] | None = None
    timeline: list[dict[str, Any]] = field(default_factory=list)
    release_requested: bool = False
    release_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


def add_event(job: MaintenanceJob, event: str, **detail: Any) -> None:
    job.updated_at = utcnow()
    job.timeline.append(
        {"at": iso(job.updated_at), "event": event, "detail": detail}
    )


def compute_state(
    branches: Iterable[Branch],
    servers: Iterable[Server],
    proposed_open: str | None = None,
) -> LoadResult:
    """Compute loads for the live state plus an optional prospective open."""

    branch_list = list(branches)
    open_codes = {b.code for b in branch_list if b.open}
    if proposed_open is not None:
        open_codes.add(proposed_open)

    loads = {b.code: 0.0 for b in branch_list}
    contributors: dict[str, list[Contribution]] = {b.code: [] for b in branch_list}
    unpowered: list[str] = []
    server_by_id = {s.id: s for s in servers}

    for server in server_by_id.values():
        closed_feeds = [f for f in server.feeds if f not in open_codes]
        if not closed_feeds:
            unpowered.append(server.id)
            continue
        share = server.power_w / len(closed_feeds)
        mode = "full" if len(closed_feeds) == 1 else "shared"
        for feed in closed_feeds:
            loads[feed] += share
            contributors[feed].append(
                Contribution(server_id=server.id, watts=share, mode=mode)
            )

    reasons: list[dict[str, Any]] = []
    for branch in branch_list:
        if branch.code in open_codes:
            continue
        if loads[branch.code] > branch.limit_w + EPS:
            reasons.append(
                make_reason(
                    "BRANCH_OVERLOAD",
                    (
                        f"branch {branch.code} would carry "
                        f"{round_w(loads[branch.code])} W, over its "
                        f"{round_w(branch.limit_w)} W limit"
                    ),
                    branch=branch.code,
                    load_w=round_w(loads[branch.code]),
                    limit_w=round_w(branch.limit_w),
                    over_w=round_w(loads[branch.code] - branch.limit_w),
                )
            )

    for server_id in unpowered:
        server = server_by_id[server_id]
        reasons.append(
            make_reason(
                "SERVER_UNPOWERED",
                (
                    f"server {server.id} would have no closed feed "
                    f"(wired to {', '.join(server.feeds)})"
                ),
                server_id=server.id,
                feeds=list(server.feeds),
                open_branches=sorted(open_codes),
            )
        )

    return LoadResult(
        loads={code: round_w(load) for code, load in loads.items()},
        contributors=contributors,
        unpowered_servers=unpowered,
        reasons=reasons,
    )


def validate_configuration(
    branch_defs: list[dict[str, Any]], server_defs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Semantic validation of a submitted topology.

    Pydantic already checks shapes (1-2 feeds per server, positive powers).
    This adds cross-references and the initial live-state invariant.
    """

    reasons: list[dict[str, Any]] = []

    if len(branch_defs) != 4:
        reasons.append(
            make_reason(
                "BRANCH_COUNT",
                f"exactly four branches are required, got {len(branch_defs)}",
                count=len(branch_defs),
            )
        )

    seen_codes: set[str] = set()
    for item in branch_defs:
        code = item["code"].strip()
        if code in seen_codes:
            reasons.append(
                make_reason(
                    "DUPLICATE_BRANCH", f"branch code {code!r} is duplicated",
                    branch=code,
                )
            )
        seen_codes.add(code)

    seen_servers: set[str] = set()
    for item in server_defs:
        server_id = item["id"].strip()
        if server_id in seen_servers:
            reasons.append(
                make_reason(
                    "DUPLICATE_SERVER",
                    f"server id {server_id!r} is duplicated",
                    server_id=server_id,
                )
            )
        seen_servers.add(server_id)
        feeds = [feed.strip() for feed in item["feeds"]]
        if len(set(feeds)) != len(feeds):
            reasons.append(
                make_reason(
                    "DUPLICATE_FEED",
                    f"server {server_id} lists the same feed more than once",
                    server_id=server_id,
                    feeds=feeds,
                )
            )
        for feed in feeds:
            if feed not in seen_codes:
                reasons.append(
                    make_reason(
                        "UNKNOWN_FEED",
                        f"server {server_id} references unknown branch {feed!r}",
                        server_id=server_id,
                        branch=feed,
                    )
                )

    if reasons:
        return reasons

    branches = [
        Branch(code=item["code"].strip(), limit_w=float(item["limit_w"]))
        for item in branch_defs
    ]
    servers = [
        Server(
            id=item["id"].strip(),
            power_w=float(item["power_w"]),
            feeds=tuple(feed.strip() for feed in item["feeds"]),
        )
        for item in server_defs
    ]
    reasons.extend(compute_state(branches, servers).reasons)
    return reasons


class StoreError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 409,
        **details: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details


class RackStore:
    """In-memory, single-process state and the asynchronous job runner."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.generation = 0
        self.branches: dict[str, Branch] = {}
        self.servers: dict[str, Server] = {}
        self.jobs: dict[str, MaintenanceJob] = {}
        self.job_ids: list[str] = []
        self.tasks: set[asyncio.Task[Any]] = set()

    # -- topology ---------------------------------------------------------

    async def configure(
        self, branch_defs: list[dict[str, Any]], server_defs: list[dict[str, Any]]
    ) -> None:
        reasons = validate_configuration(branch_defs, server_defs)
        if reasons:
            raise StoreError(
                "INVALID_TOPOLOGY",
                "the submitted topology is not safe to start with",
                status_code=422,
                reasons=reasons,
            )

        branches = {
            item["code"].strip(): Branch(
                code=item["code"].strip(), limit_w=float(item["limit_w"])
            )
            for item in branch_defs
        }
        servers = {
            item["id"].strip(): Server(
                id=item["id"].strip(),
                power_w=float(item["power_w"]),
                feeds=tuple(feed.strip() for feed in item["feeds"]),
            )
            for item in server_defs
        }

        async with self.lock:
            self.generation += 1
            for task in list(self.tasks):
                task.cancel()
            self.tasks.clear()
            self.branches = branches
            self.servers = servers
            self.jobs = {}
            self.job_ids = []

    def state(self, proposed_open: str | None = None) -> LoadResult:
        return compute_state(
            self.branches.values(), self.servers.values(), proposed_open
        )

    # -- maintenance jobs -------------------------------------------------

    async def create_job(
        self, branch: str, note: str | None, simulator: SimulatorOptions
    ) -> MaintenanceJob:
        async with self.lock:
            if branch not in self.branches:
                raise StoreError(
                    "UNKNOWN_BRANCH",
                    f"branch {branch!r} is not configured",
                    status_code=404,
                    branch=branch,
                )
            now = utcnow()
            # A held job starts in HELD so the submit response is deterministic.
            status = HELD if simulator.hold else QUEUED
            job = MaintenanceJob(
                id=f"mnt_{uuid.uuid4().hex[:12]}",
                branch=branch,
                note=note,
                simulator=simulator,
                status=status,
                created_at=now,
                updated_at=now,
            )
            add_event(job, "created", branch=branch, hold=simulator.hold)
            if simulator.hold:
                add_event(
                    job,
                    "command_held",
                    mode=(
                        "auto_release"
                        if simulator.hold_seconds is not None
                        else "manual_release"
                    ),
                    hold_seconds=simulator.hold_seconds,
                )
            self.jobs[job.id] = job
            self.job_ids.append(job.id)
            task = asyncio.create_task(
                self._run_job(job.id, self.generation), name=f"maintenance:{job.id}"
            )
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return job

    async def request_release(self, job_id: str) -> MaintenanceJob:
        async with self.lock:
            job = self._job_or_404(job_id)
            if not job.simulator.hold:
                raise StoreError(
                    "JOB_NOT_HELD",
                    "this job's command was not withheld by the simulator",
                    job_id=job_id,
                    status=job.status,
                )
            if job.status != HELD:
                raise StoreError(
                    "JOB_NOT_WAITING",
                    "the command is no longer waiting to be released",
                    job_id=job_id,
                    status=job.status,
                )
            if not job.release_requested:
                job.release_requested = True
                job.release_event.set()
                add_event(job, "release_requested")
            return job

    async def verify_job(self, job_id: str) -> MaintenanceJob:
        async with self.lock:
            job = self._job_or_404(job_id)
            if job.status == VERIFIED:
                return job
            if job.status != RECEIPT_LOST:
                raise StoreError(
                    "JOB_NOT_AWAITING_VERIFICATION",
                    "verification is only needed for a job whose receipt was lost",
                    job_id=job_id,
                    status=job.status,
                )
            branch = self.branches[job.branch]
            if not branch.open:
                raise StoreError(
                    "BREAKER_NOT_OPEN",
                    "the simulator reports this breaker as closed",
                    job_id=job_id,
                    branch=branch.code,
                )
            now = utcnow()
            result = self.state()
            limits = {
                branch.code: {
                    "open": branch.open,
                    "load_w": result.loads[branch.code],
                    "limit_w": branch.limit_w,
                    "headroom_w": round_w(branch.limit_w - result.loads[branch.code]),
                    "within_limit": result.loads[branch.code] <= branch.limit_w + EPS,
                }
                for branch in self.branches.values()
            }
            all_powered = not result.unpowered_servers
            job.status = VERIFIED
            job.verified_at = now
            job.verification = {
                "verified_at": iso(now),
                "breaker_open": True,
                "method": "simulator_breaker_state",
                "loads": result.loads,
                "all_servers_powered": all_powered,
                "all_closed_branches_within_limit": all(
                    entry["within_limit"]
                    for entry in limits.values()
                    if not entry["open"]
                ),
                "branch_limits": limits,
            }
            add_event(
                job,
                "breaker_verified",
                breaker_open=True,
                all_servers_powered=all_powered,
            )
            return job

    async def _run_job(self, job_id: str, generation: int) -> None:
        try:
            async with self.lock:
                if generation != self.generation:
                    return
                job = self.jobs.get(job_id)
                if job is None:
                    return
                simulator = job.simulator

            if simulator.hold:
                try:
                    if simulator.hold_seconds is not None:
                        await asyncio.wait_for(
                            job.release_event.wait(),
                            timeout=simulator.hold_seconds,
                        )
                    else:
                        await job.release_event.wait()
                except asyncio.TimeoutError:
                    await self._transition(
                        job_id, generation, event="hold_expired"
                    )
                else:
                    await self._transition(
                        job_id,
                        generation,
                        event="hold_released",
                        requested_by_client=job.release_requested,
                    )
                if generation != self.generation:
                    return

            await self._transition(
                job_id, generation, status=EXECUTING, event="command_issued"
            )
            if simulator.command_delay_ms:
                await asyncio.sleep(simulator.command_delay_ms / 1000)

            # Authoritative check and the physical open happen atomically with
            # respect to other jobs: re-read the live state under this lock.
            async with self.lock:
                if generation != self.generation:
                    return
                job = self.jobs.get(job_id)
                if job is None:
                    return
                branch = self.branches[job.branch]
                if branch.open:
                    result = self.state()
                    reasons = [
                        make_reason(
                            "BRANCH_ALREADY_OPEN",
                            f"branch {branch.code} is already open",
                            branch=branch.code,
                        )
                    ]
                else:
                    result = self.state(proposed_open=branch.code)
                    reasons = list(result.reasons)

                job.loads_after_open = dict(result.loads)
                job.checked_at = utcnow()
                if reasons:
                    job.status = REJECTED
                    job.rejection_reasons = reasons
                    job.receipt = "not_issued"
                    add_event(job, "rejected", reason_count=len(reasons))
                    return

                now = utcnow()
                branch.open = True
                branch.last_changed_at = now
                branch.last_job_id = job.id
                job.status = OPENED_AWAITING_RECEIPT
                job.opened_at = now
                job.receipt = "pending"
                add_event(job, "breaker_opened", loads=result.loads)

            if simulator.receipt_delay_ms:
                await asyncio.sleep(simulator.receipt_delay_ms / 1000)

            async with self.lock:
                if generation != self.generation:
                    return
                job = self.jobs.get(job_id)
                if job is None:
                    return
                now = utcnow()
                job.receipt_at = now
                if simulator.drop_receipt:
                    job.status = RECEIPT_LOST
                    job.receipt = "lost"
                    add_event(
                        job,
                        "receipt_lost",
                        note="breaker is open; acknowledgement was dropped",
                    )
                else:
                    job.status = COMPLETED
                    job.receipt = "received"
                    add_event(job, "receipt_received")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # defensive: keep the job API inspectable
            async with self.lock:
                if generation != self.generation:
                    return
                job = self.jobs.get(job_id)
                if job is not None:
                    job.status = FAILED
                    job.rejection_reasons = [
                        make_reason("INTERNAL_ERROR", str(exc))
                    ]
                    add_event(job, "failed", error=str(exc))

    async def _transition(
        self,
        job_id: str,
        generation: int,
        status: str | None = None,
        event: str | None = None,
        **detail: Any,
    ) -> None:
        async with self.lock:
            if generation != self.generation:
                return
            job = self.jobs.get(job_id)
            if job is None:
                return
            if status is not None:
                job.status = status
            if event is not None:
                add_event(job, event, **detail)

    def _job_or_404(self, job_id: str) -> MaintenanceJob:
        job = self.jobs.get(job_id)
        if job is None:
            raise StoreError(
                "UNKNOWN_JOB", f"job {job_id!r} does not exist", status_code=404
            )
        return job

    async def shutdown(self) -> None:
        async with self.lock:
            for task in list(self.tasks):
                task.cancel()
            self.tasks.clear()


# -- serialisation helpers -------------------------------------------------


def job_detail(job: MaintenanceJob) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "branch": job.branch,
        "note": job.note,
        "status": job.status,
        "terminal": job.status in TERMINAL_STATES,
        "receipt": {"status": job.receipt, "at": iso(job.receipt_at)},
        "created_at": iso(job.created_at),
        "updated_at": iso(job.updated_at),
        "opened_at": iso(job.opened_at),
        "verified_at": iso(job.verified_at),
        "simulator": {
            "hold": job.simulator.hold,
            "hold_seconds": job.simulator.hold_seconds,
            "drop_receipt": job.simulator.drop_receipt,
            "command_delay_ms": job.simulator.command_delay_ms,
            "receipt_delay_ms": job.simulator.receipt_delay_ms,
        },
        "loads_after_open": job.loads_after_open,
        "rejection_reasons": job.rejection_reasons,
        "verification": job.verification,
        "timeline": job.timeline,
    }


def job_summary(job: MaintenanceJob) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "branch": job.branch,
        "status": job.status,
        "terminal": job.status in TERMINAL_STATES,
        "receipt": job.receipt,
        "created_at": iso(job.created_at),
        "updated_at": iso(job.updated_at),
        "rejection_codes": [r["code"] for r in job.rejection_reasons],
    }


def sorted_contributors(result: LoadResult, code: str) -> list[dict[str, Any]]:
    contributions = sorted(
        result.contributors.get(code, []), key=lambda c: c.watts, reverse=True
    )
    return [
        {
            "server_id": c.server_id,
            "watts": round_w(c.watts),
            "mode": c.mode,
        }
        for c in contributions
    ]
