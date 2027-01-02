"""The opt-in loopback gateway: off by default, authenticated, scope from the server only."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from guardian.app.routes.evaluate import router as evaluate_router
from guardian.pilot_gateway import authority_from_env, install


TOKEN = "t" * 40
PROFILE = {"X-Matrix-Profile": "hello-v1"}
AUTH = {"Authorization": f"Bearer {TOKEN}", **PROFILE}
PLAN = {
    "schema_version": "2.0",
    "plan_id": "p1",
    "goal": "Check hello",
    "strategy": "one isolated tool call",
    "uncertainty": 0,
    "steps": [
        {
            "step_id": "s1",
            "objective": "Invoke hello with {}",
            "capability": "mcp.hello.read",
            "risk": "low",
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        }
    ],
}


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "MATRIX_PILOT_TOKEN": TOKEN,
        "MATRIX_PILOT_DB": str(tmp_path / "policy.db"),
        "MATRIX_PILOT_TENANT": "tenant",
        "MATRIX_PILOT_WORKSPACE": "work",
        "MATRIX_PILOT_POLICY_VERSION": "v1",
        "MATRIX_PILOT_STOP_FILE": str(tmp_path / "STOP"),
        **extra,
    }


def _client(env: dict[str, str], host: str = "127.0.0.1") -> tuple[TestClient, bool]:
    app = FastAPI()
    app.include_router(evaluate_router)
    active = install(app, env)
    return TestClient(app, client=(host, 50000)), active


def test_off_by_default() -> None:
    client, active = _client({})
    assert active is False
    assert client.post("/v1/evaluate", json={"plan": PLAN}).status_code == 200
    assert client.post("/v1/evaluate", json={"plan": PLAN}, headers=PROFILE).status_code == 403
    assert client.get("/v1/pilot/grants/x", headers=AUTH).status_code == 404


def test_incomplete_or_weak_settings_fail_loudly(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        authority_from_env({"MATRIX_PILOT_TOKEN": "short"})
    env = _env(tmp_path)
    del env["MATRIX_PILOT_TENANT"]
    with pytest.raises(RuntimeError):
        authority_from_env(env)


def test_requires_token_and_loopback(tmp_path: Path) -> None:
    client, active = _client(_env(tmp_path))
    assert active is True
    assert client.post("/v1/evaluate", json={"plan": PLAN}).status_code == 200  # legacy path
    assert client.post("/v1/evaluate", json={"plan": PLAN}, headers=PROFILE).status_code == 401
    wrong = {**PROFILE, "Authorization": "Bearer " + "x" * 40}
    assert client.post("/v1/evaluate", json={"plan": PLAN}, headers=wrong).status_code == 401
    assert client.get("/v1/pilot/grants/x").status_code == 401
    bearer = {"Authorization": AUTH["Authorization"]}
    assert client.get("/v1/pilot/grants/x", headers=bearer).status_code == 406
    remote, _ = _client(_env(tmp_path), host="10.0.0.9")
    assert remote.post("/v1/evaluate", json={"plan": PLAN}, headers=AUTH).status_code == 401


def test_review_then_inspect_and_revoke(tmp_path: Path) -> None:
    client, _ = _client(_env(tmp_path))
    grant = client.post("/v1/evaluate", json={"plan": PLAN}, headers=AUTH).json()
    assert grant["decision"] == "require_human_approval"
    assert grant["allowed_capabilities"] == []
    key = grant["grant_id"]
    changed = dict(PLAN, goal="something else")
    body = {"plan": changed, "reviewer": "owner"}
    assert (
        client.post(f"/v1/pilot/grants/{key}/approve", json=body, headers=AUTH).status_code == 403
    )
    body = {"plan": PLAN, "reviewer": "owner"}
    approved = client.post(f"/v1/pilot/grants/{key}/approve", json=body, headers=AUTH).json()
    assert approved["decision"] == "require_sandbox"
    assert approved["allowed_capabilities"] == ["mcp.hello.read"]
    assert (
        client.post(f"/v1/pilot/grants/{key}/approve", json=body, headers=AUTH).status_code == 403
    )
    record = client.get(f"/v1/pilot/grants/{key}", headers=AUTH).json()
    assert record["reviewer"] == "owner"
    assert record["tenant"] == "tenant"
    assert not record["revoked"]
    assert client.post(f"/v1/pilot/grants/{key}/revoke", headers=AUTH).json() == {"revoked": True}
    assert client.get(f"/v1/pilot/grants/{key}", headers=AUTH).json()["revoked"] is True
    assert client.get("/v1/pilot/grants/missing", headers=AUTH).status_code == 404


def test_stop_file_and_missing_isolation_refuse(tmp_path: Path) -> None:
    env = _env(tmp_path, MATRIX_PILOT_REQUIRE_REVIEW="0")
    client, _ = _client(env)
    grant = client.post("/v1/evaluate", json={"plan": PLAN}, headers=AUTH).json()
    assert grant["decision"] == "require_sandbox"
    # No isolation evidence is configured, so no task can be authorized.
    body = {"task": {"policy_ref": grant["grant_id"]}, "budget": {"grant_id": "b1"}}
    assert client.post("/v1/pilot/authorize", json=body, headers=AUTH).status_code == 403
    (tmp_path / "STOP").write_text("stop")
    stopped = client.post("/v1/evaluate", json={"plan": PLAN}, headers=AUTH).json()
    assert stopped["decision"] == "emergency_stop"
