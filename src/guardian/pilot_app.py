"""Minimal policy service for the hello-v1 pilot: evaluation and the opt-in gateway only.

Run with ``uvicorn guardian.pilot_app:app --host 127.0.0.1``. It needs no
database URL and starts none of the autopilot machinery.
"""

from __future__ import annotations

from fastapi import FastAPI

from .app.routes.evaluate import router as evaluate_router
from .pilot_gateway import install


app = FastAPI(title="Matrix Guardian policy pilot")
app.include_router(evaluate_router)
PILOT_ENABLED = install(app)


@app.get("/healthz")
def healthz() -> dict:
    """Report liveness and whether the pilot gateway is active."""
    return {"status": "ok", "pilot": PILOT_ENABLED}
