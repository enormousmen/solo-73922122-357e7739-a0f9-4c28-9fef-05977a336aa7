"""FastAPI surface for the rack PDU maintenance drill.

Endpoints are intentionally thin: all physical reasoning lives in
``app.domain`` so the same invariants are exercised by the tests and by the
running container.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Annotated

from fastapi import FastAPI, Path, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from .domain import (
    EXECUTING,
    FAILED,
    HELD,
    OPENED_AWAITING_RECEIPT,
    QUEUED,
    RECEIPT_LOST,
    StoreError,
    RackStore,
    SimulatorOptions,
    job_detail,
    job_summary,
    sorted_contributors,
)

store = RackStore()


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await store.shutdown()


app = FastAPI(
    title="Rack PDU Maintenance Drill",
    version="1.0.0",
    description=(
        "Local drill for servicing one input branch at a time while every "
        "server stays powered and every remaining branch stays within its "
        "limit. The simulator can withhold the open command and drop the "
        "acknowledgement after the breaker is open."
    ),
    lifespan=lifespan,
)


# -- error handling --------------------------------------------------------


def error_body(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


@app.exception_handler(StoreError)
async def store_error_handler(request: Request, exc: StoreError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(exc.code, exc.message, **exc.details),
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # ``ctx.error`` may hold a Python exception object (e.g. from a model
    # validator); flatten it so the body is always JSON-serialisable.
    errors = []
    for error in exc.errors():
        cleaned = {
            key: (str(value) if not _is_json_value(value) else value)
            for key, value in error.items()
        }
        if "ctx" in error:
            cleaned["ctx"] = {
                str(key): str(value) for key, value in error["ctx"].items()
            }
        errors.append(cleaned)
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "REQUEST_VALIDATION",
                "message": "the request body or path did not validate",
                "details": {"errors": errors},
            }
        },
    )


def _is_json_value(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool, list, dict))


def require_configured() -> None:
    if not store.branches:
        raise StoreError(
            "RACK_NOT_CONFIGURED",
            "submit a rack topology to /api/rack/configure first",
            status_code=409,
        )


# -- request models --------------------------------------------------------

EXAMPLE_CONFIG = {
    "branches": [
        {"code": "P1", "limit_w": 3000},
        {"code": "P2", "limit_w": 3000},
        {"code": "P3", "limit_w": 2500},
        {"code": "P4", "limit_w": 2500},
    ],
    "servers": [
        {"id": "app-01", "power_w": 900, "feeds": ["P1", "P3"]},
        {"id": "app-02", "power_w": 800, "feeds": ["P1", "P3"]},
        {"id": "db-01", "power_w": 1100, "feeds": ["P2", "P4"]},
        {"id": "db-02", "power_w": 950, "feeds": ["P2", "P4"]},
    ],
}


class BranchIn(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    limit_w: float = Field(gt=0, description="branch power cap in watts")

    @field_validator("code")
    @classmethod
    def strip_code(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("branch code must not be blank")
        return value


class ServerIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    power_w: float = Field(gt=0)
    feeds: list[str] = Field(
        min_length=1,
        max_length=2,
        description="one branch (single-wired) or two branches (dual-wired)",
    )

    @field_validator("id")
    @classmethod
    def strip_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("server id must not be blank")
        return value

    @field_validator("feeds")
    @classmethod
    def strip_feeds(cls, value: list[str]) -> list[str]:
        cleaned = [feed.strip() for feed in value]
        if any(not feed for feed in cleaned):
            raise ValueError("feeds must not contain blank branch codes")
        return cleaned


class RackConfigIn(BaseModel):
    branches: list[BranchIn] = Field(min_length=1, max_length=8)
    servers: list[ServerIn] = Field(min_length=1)

    model_config = {
        "json_schema_extra": {"examples": [EXAMPLE_CONFIG]},
    }

    @model_validator(mode="after")
    def check_duplicate_servers(self) -> "RackConfigIn":
        # Cross-field checks that are cheap and independent of branch lookup.
        ids = [server.id for server in self.servers]
        if len(ids) != len(set(ids)):
            raise ValueError("server ids must be unique")
        return self


class SimulatorIn(BaseModel):
    hold: bool = Field(
        default=False,
        description="withhold the open command until released (or timed out)",
    )
    hold_seconds: float | None = Field(
        default=None,
        gt=0,
        le=300,
        description="auto-release a held command after this many seconds",
    )
    drop_receipt: bool = Field(
        default=False,
        description="open the breaker, then drop the acknowledgement",
    )
    command_delay_ms: int = Field(default=0, ge=0, le=60_000)
    receipt_delay_ms: int = Field(default=0, ge=0, le=60_000)

    @model_validator(mode="after")
    def check_hold_seconds(self) -> "SimulatorIn":
        if self.hold_seconds is not None and not self.hold:
            raise ValueError("hold_seconds requires hold=true")
        return self


class MaintenanceIn(BaseModel):
    branch: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=500)
    simulator: SimulatorIn = Field(default_factory=SimulatorIn)

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "branch": "P1",
                    "note": "replace PSU cord on P1",
                    "simulator": {"hold": True},
                },
                {
                    "branch": "P3",
                    "simulator": {"drop_receipt": True, "receipt_delay_ms": 150},
                },
            ]
        }
    }

    @field_validator("branch")
    @classmethod
    def strip_branch(cls, value: str) -> str:
        return value.strip()


# -- rack ------------------------------------------------------------------


@app.get("/health", tags=["ops"])
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "configured": bool(store.branches),
        "branches": len(store.branches),
        "servers": len(store.servers),
        "live_jobs": sum(
            1
            for job in store.jobs.values()
            if job.status in {QUEUED, HELD, EXECUTING, OPENED_AWAITING_RECEIPT, RECEIPT_LOST}
        ),
    }


@app.post(
    "/api/rack/configure",
    status_code=status.HTTP_201_CREATED,
    tags=["rack"],
    summary="Load the four-branch topology and start from an all-closed state",
)
async def configure_rack(payload: RackConfigIn) -> dict[str, Any]:
    await store.configure(
        [branch.model_dump() for branch in payload.branches],
        [server.model_dump() for server in payload.servers],
    )
    return rack_snapshot()


def rack_snapshot() -> dict[str, Any]:
    result = store.state()
    return {
        "branches": [
            {
                "code": branch.code,
                "limit_w": branch.limit_w,
                "load_w": result.loads[branch.code],
                "headroom_w": round(branch.limit_w - result.loads[branch.code], 3),
                "open": branch.open,
                "last_changed_at": (
                    branch.last_changed_at.isoformat().replace("+00:00", "Z")
                    if branch.last_changed_at
                    else None
                ),
                "last_job_id": branch.last_job_id,
                "powered_by": sorted_contributors(result, branch.code),
            }
            for branch in store.branches.values()
        ],
        "servers": [
            {
                "id": server.id,
                "power_w": server.power_w,
                "feeds": list(server.feeds),
                "powered": server.id not in result.unpowered_servers,
            }
            for server in store.servers.values()
        ],
        "safe": not result.reasons,
        "safety_reasons": result.reasons,
    }


@app.get("/api/rack", tags=["rack"], summary="Current topology, breaker states and loads")
async def get_rack() -> dict[str, Any]:
    require_configured()
    return rack_snapshot()


@app.get(
    "/api/branches",
    tags=["rack"],
    summary="Live load, limit and headroom for every branch",
)
async def get_branches() -> dict[str, Any]:
    require_configured()
    snapshot = rack_snapshot()
    return {
        "branches": snapshot["branches"],
        "total_load_w": round(
            sum(item["load_w"] for item in snapshot["branches"]), 3
        ),
        "safe": snapshot["safe"],
    }


# -- maintenance jobs ------------------------------------------------------


@app.post(
    "/api/maintenance",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["maintenance"],
    summary="Request opening one branch; safety is checked before the breaker moves",
)
async def create_maintenance(payload: MaintenanceIn) -> dict[str, Any]:
    require_configured()
    simulator = SimulatorOptions(
        hold=payload.simulator.hold,
        hold_seconds=payload.simulator.hold_seconds,
        drop_receipt=payload.simulator.drop_receipt,
        command_delay_ms=payload.simulator.command_delay_ms,
        receipt_delay_ms=payload.simulator.receipt_delay_ms,
    )
    job = await store.create_job(payload.branch, payload.note, simulator)
    return job_detail(job)


@app.get(
    "/api/maintenance",
    tags=["maintenance"],
    summary="List maintenance jobs, newest last",
)
async def list_maintenance(
    status_filter: Annotated[
        str | None, Query(alias="status", description="filter by job status")
    ] = None,
) -> dict[str, Any]:
    require_configured()
    jobs = [store.jobs[job_id] for job_id in store.job_ids]
    if status_filter:
        jobs = [job for job in jobs if job.status == status_filter]
    return {"jobs": [job_summary(job) for job in jobs], "count": len(jobs)}


def serialise(job: Any) -> dict[str, Any]:
    return job_detail(job)


@app.get(
    "/api/maintenance/{job_id}",
    tags=["maintenance"],
    summary="Job status, timeline, loads and rejection detail",
)
async def get_maintenance(
    job_id: Annotated[str, Path(min_length=1)]
) -> dict[str, Any]:
    require_configured()
    job = store.jobs.get(job_id)
    if job is None:
        raise StoreError("UNKNOWN_JOB", f"job {job_id!r} does not exist", 404)
    return serialise(job)


@app.post(
    "/api/maintenance/{job_id}/release",
    tags=["maintenance"],
    summary="Release a command the simulator is withholding",
)
async def release_maintenance(
    job_id: Annotated[str, Path(min_length=1)]
) -> dict[str, Any]:
    require_configured()
    job = await store.request_release(job_id)
    return {"released": True, "job": job_detail(job)}


@app.post(
    "/api/maintenance/{job_id}/verify",
    tags=["maintenance"],
    summary="Confirm the breaker is open after the acknowledgement was lost",
)
async def verify_maintenance(
    job_id: Annotated[str, Path(min_length=1)]
) -> dict[str, Any]:
    require_configured()
    job = await store.verify_job(job_id)
    return {"verified": True, "job": job_detail(job)}


@app.get(
    "/api/maintenance/{job_id}/rejection",
    tags=["maintenance"],
    summary="Why a maintenance request was refused (if it was)",
)
async def get_rejection(
    job_id: Annotated[str, Path(min_length=1)]
) -> dict[str, Any]:
    require_configured()
    job = store.jobs.get(job_id)
    if job is None:
        raise StoreError("UNKNOWN_JOB", f"job {job_id!r} does not exist", 404)
    return {
        "job_id": job.id,
        "branch": job.branch,
        "status": job.status,
        "rejected": job.status == FAILED or bool(job.rejection_reasons),
        "reasons": job.rejection_reasons,
        "breaker_moved": job.opened_at is not None,
        "loads_after_check": job.loads_after_open,
        "checked_at": (
            job.checked_at.isoformat().replace("+00:00", "Z")
            if job.checked_at
            else None
        ),
    }
