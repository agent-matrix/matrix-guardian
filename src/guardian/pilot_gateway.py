"""Opt-in loopback gateway for the hello-v1 pilot.

Nothing here is active unless ``MATRIX_PILOT_TOKEN`` is set. When it is, one
``GrantAuthority`` is built from server-side settings and attached to
authenticated loopback requests. Identity never comes from a request body.
"""

from __future__ import annotations

import hmac
import json
import os
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .grant_binding import PROFILE, GrantAuthority


LOOPBACK = frozenset({"127.0.0.1", "::1"})
PREFIX = "/v1/pilot/"
MIN_TOKEN = 32


class Approval(BaseModel):
    """A reviewer's decision on one paused grant."""

    plan: dict
    reviewer: str


class Authorization(BaseModel):
    """The exact task and budget grant to check."""

    task: dict
    budget: dict


def _required(env: dict[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required when MATRIX_PILOT_TOKEN is set")
    return value


def _isolation_reader(url: str, token: str) -> Any:
    """Ask the sandbox provider for fresh evidence. Any doubt is a refusal."""

    def isolated(task: dict) -> bool:
        if not url:
            return False
        request = urllib.request.Request(  # noqa: S310 - operator-configured loopback URL
            url, headers={"Authorization": f"Bearer {token}"}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
                report = json.loads(response.read(4096))
        except (OSError, ValueError):
            return False
        return (
            isinstance(report, dict)
            and report.get("network") == "none"
            and report.get("probe") == "blocked"
            and report.get("revision") == task.get("revision")
        )

    return isolated


def authority_from_env(env: dict[str, str] | None = None) -> tuple[str, GrantAuthority] | None:
    """Build the single trusted authority, or return None when the pilot is off."""
    env = dict(os.environ if env is None else env)
    token = env.get("MATRIX_PILOT_TOKEN", "")
    if not token:
        return None
    if len(token) < MIN_TOKEN:
        raise RuntimeError("MATRIX_PILOT_TOKEN must have at least 32 characters")
    stop = Path(_required(env, "MATRIX_PILOT_STOP_FILE"))
    isolation = env.get("MATRIX_PILOT_ISOLATION_URL", "").strip()
    authority = GrantAuthority(
        Path(_required(env, "MATRIX_PILOT_DB")),
        _required(env, "MATRIX_PILOT_TENANT"),
        _required(env, "MATRIX_PILOT_WORKSPACE"),
        _required(env, "MATRIX_PILOT_POLICY_VERSION"),
        stop.exists,
        _isolation_reader(isolation, env.get("MATRIX_PILOT_ISOLATION_TOKEN", token)),
        require_review=env.get("MATRIX_PILOT_REQUIRE_REVIEW", "1") != "0",
    )
    return token, authority


def _authority(request: Request) -> GrantAuthority:
    authority = getattr(request.state, "grant_authority", None)
    if not isinstance(authority, GrantAuthority):
        raise HTTPException(status_code=403, detail="authenticated policy scope required")
    return authority


router = APIRouter(prefix=PREFIX.rstrip("/"))


@router.get("/grants/{grant_id}")
def inspect(grant_id: str, request: Request) -> dict:
    """Return the audit record of one grant in the authenticated scope."""
    try:
        return _authority(request).inspect(grant_id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="unknown grant") from exc


@router.post("/grants/{grant_id}/approve")
def approve(grant_id: str, body: Approval, request: Request) -> dict:
    """Record the reviewer named by the authenticated operator gateway."""
    try:
        return _authority(request).approve(grant_id, body.plan, reviewer=body.reviewer)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="approval unavailable") from exc


@router.post("/grants/{grant_id}/revoke")
def revoke(grant_id: str, request: Request) -> dict:
    """Fence one grant. Repeating the call is harmless."""
    try:
        _authority(request).revoke(grant_id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="unknown grant") from exc
    return {"revoked": True}


@router.post("/authorize")
def authorize(body: Authorization, request: Request) -> dict:
    """Check one exact task. Called by the coordinator and again by the worker."""
    try:
        return {"binding_digest": _authority(request).authorize(body.task, budget=body.budget)}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="not authorized") from exc
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail="invalid task") from exc


def install(app: FastAPI, env: dict[str, str] | None = None) -> bool:
    """Attach the gateway when configured. Return whether it is active."""
    configured = authority_from_env(env)
    if configured is None:
        return False
    token, authority = configured

    @app.middleware("http")
    async def trusted(request: Request, call_next: Any) -> Any:
        path = request.url.path
        pilot = path.startswith(PREFIX)
        profiled = path == "/v1/evaluate" and bool(request.headers.getlist("X-Matrix-Profile"))
        if pilot or profiled:
            supplied = request.headers.get("Authorization", "")
            client = request.client.host if request.client else ""
            if client not in LOOPBACK or not hmac.compare_digest(
                supplied.encode(), f"Bearer {token}".encode()
            ):
                return JSONResponse({"detail": "pilot authentication required"}, status_code=401)
            if pilot and request.headers.getlist("X-Matrix-Profile") != [PROFILE]:
                return JSONResponse({"detail": "unsupported policy profile"}, status_code=406)
            request.state.grant_authority = authority
        return await call_next(request)

    app.include_router(router, tags=["Pilot"])
    return True
