"""Policy evaluation with optional authenticated hello profile negotiation."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ...grant_binding import PROFILE, GrantAuthority
from ...risk_profile import evaluate_plan


router = APIRouter()


class EvaluateRequest(BaseModel):
    """Keep the original OS request shape."""

    plan: dict


@router.post("/v1/evaluate")
def evaluate(req: EvaluateRequest, request: Request) -> dict:
    """Use only the authority supplied by trusted server middleware."""
    profiles = request.headers.getlist("X-Matrix-Profile")
    try:
        if not profiles:
            return evaluate_plan(req.plan)
        if profiles != [PROFILE]:
            raise HTTPException(status_code=406, detail="unsupported policy profile")
        authority = getattr(request.state, "grant_authority", None)
        if not isinstance(authority, GrantAuthority):
            raise HTTPException(status_code=403, detail="authenticated policy scope required")
        return authority.evaluate(req.plan)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="policy unavailable") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
