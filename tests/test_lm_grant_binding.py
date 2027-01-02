"""Regression and offline contract tests for scoped policy grants."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from guardian.app.routes.evaluate import router
from guardian.grant_binding import ACTION, GrantAuthority, _digest


def test_no_silent_fallback():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    body = {"plan": {"plan_id": "p1"}}
    path = "/v1/evaluate"
    assert client.post(path, json=body).json()["expires_at"] == ""
    response = client.post(path, json=body, headers={"X-Matrix-Profile": "hello-v1"})
    assert response.status_code == 403


START = datetime(2030, 1, 1, tzinfo=UTC)
PLAN = {
    "plan_id": "p1",
    "schema_version": "2.0",
    "goal": "Check hello offline",
    "strategy": "one isolated tool call",
    "uncertainty": 0,
    "steps": [
        {
            "step_id": "s1",
            "capability": "mcp.hello.read",
            "risk": "low",
            "depends_on": [],
            "objective": "Invoke hello with {}",
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        }
    ],
}
BUDGET = {
    "grant_id": "b1",
    "plan_id": "p1",
    "max_mxu": 1,
    "max_tokens": 0,
    "max_runtime_seconds": 30,
    "hard_stop": True,
    "limits": {"max_tool_calls": 1},
}


@pytest.fixture
def auth(tmp_path):
    return GrantAuthority(
        tmp_path / "policy.db",
        "tenant",
        "work",
        "v1",
        Mock(return_value=False),
        Mock(return_value=True),
        Mock(return_value=START),
    )


def task_for(grant):
    return dict(
        ACTION,
        attempt_id="a1",
        run_id="r1",
        trace_id="tr1",
        graph_id="g1",
        graph_digest="sha256:example",
        worker="worker",
        effect_key=_digest(["tenant", "work", "r1", "s1"]),
        tenant_id="tenant",
        workspace_id="work",
        policy_ref=grant["grant_id"],
        budget_ref="b1",
        grants_digest=_digest([grant, BUDGET]),
        plan_id="p1",
        plan_digest=_digest(PLAN),
        task_id="s1",
        step_id="s1",
        issued_at=START.isoformat(),
        deadline=(START + timedelta(seconds=30)).isoformat(),
    )


def approved(auth):
    key = auth.evaluate(PLAN)["grant_id"]
    return task_for(auth.approve(key, PLAN, reviewer="operator"))


def test_paused_is_distinct_and_review_never_extends_expiry(auth):
    pause = auth.evaluate(PLAN)
    key = pause["grant_id"]
    assert pause["decision"] == "require_human_approval"
    assert pause["allowed_capabilities"] == []
    with pytest.raises(PermissionError):
        auth.authorize(task_for(pause), budget=BUDGET)
    with pytest.raises(PermissionError):
        auth.approve(key, dict(PLAN, strategy="different"), reviewer="operator")
    with pytest.raises(PermissionError):
        auth.approve(key, PLAN, reviewer=True)
    auth.clock.return_value += timedelta(seconds=59)
    grant = auth.approve(key, PLAN, reviewer="operator")
    assert grant["decision"] == "require_sandbox"
    assert grant["expires_at"] == pause["expires_at"]
    assert replace(auth).inspect(key)["reviewer"] == "operator"
    assert auth.inspect(key)["initial_decision"] == pause["decision"]
    with pytest.raises(PermissionError):
        auth.approve(key, PLAN, reviewer="operator")


@pytest.mark.parametrize(
    "change",
    [
        {"capability": ""},
        {"capability": "mcp.hello.write"},
        {"capability": "secrets.read"},
        {"risk": "high"},
        {"inputs": ["write"]},
        {"step_id": ""},
    ],
)
def test_unsupported_read_is_denied(auth, change):
    grant = auth.evaluate(dict(PLAN, steps=[dict(PLAN["steps"][0], **change)]))
    assert grant["decision"] == "deny"
    assert grant["allowed_capabilities"] == []
    with pytest.raises(PermissionError):
        auth.approve(grant["grant_id"], PLAN, reviewer="operator")


def test_expiry_boundary_and_unknown_legacy(auth):
    task = approved(auth)
    key = auth.evaluate(PLAN)["grant_id"]
    auth.clock.return_value += timedelta(minutes=1)
    with pytest.raises(PermissionError):
        auth.approve(key, PLAN, reviewer="operator")
    with pytest.raises(PermissionError):
        auth.authorize(task, budget=BUDGET)
    with pytest.raises(PermissionError):
        auth.authorize(dict(task, policy_ref="legacy"), budget=BUDGET)


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": "other"},
        {"workspace_id": "other"},
        {"capability": "mcp.hello.write"},
        {"plan_digest": "other"},
        {"sandbox_required": 1},
        {"revision": "head"},
        {"worker": ""},
        {"effect_key": ""},
        {"shell": "write"},
        {"max_tokens": True},
        {"arguments": {"write": True}},
        {"grants_digest": "other"},
    ],
)
def test_no_scope_expansion(auth, change):
    with pytest.raises(PermissionError):
        auth.authorize(dict(approved(auth), **change), budget=BUDGET)


def test_one_task_per_grant_across_restart_and_rollback(auth):
    task = approved(auth)
    key = task["policy_ref"]
    assert auth.authorize(task, budget=BUDGET) == _digest(task)
    assert replace(auth).authorize(task, budget=BUDGET) == _digest(task)
    with pytest.raises(PermissionError):
        auth.authorize(dict(task, run_id="different"), budget=BUDGET)
    for other in (replace(auth, tenant="else"), replace(auth, version="v2")):
        with pytest.raises(PermissionError):
            other.authorize(task, budget=BUDGET)
    auth.revoke(key)
    with pytest.raises(PermissionError):
        auth.authorize(task, budget=BUDGET)
    second = approved(auth)
    auth.disable()
    assert replace(auth).inspect(second["policy_ref"])["revoked"]
    with pytest.raises(PermissionError):
        replace(auth).evaluate(PLAN)
    with pytest.raises(PermissionError):
        auth.authorize(second, budget=BUDGET)


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("pause", "waiting_human"),
        ("deny", "blocked"),
        ("stop", "blocked"),
        ("no_sandbox", "compiled"),
        ("revoked", "compiled"),
        ("late_stop", "compiled"),
        ("read", "compiled"),
    ],
)
def test_os_boundary(auth, tmp_path, scenario, expected):
    pytest.importorskip("matrix_os")
    from matrix_os.adapters import HttpGuardian
    from matrix_os.cognitive_kernel_v2 import CognitiveKernelV2
    from matrix_os.config import Config
    from matrix_os.maintenance_v2 import MaintenanceCoordinator
    from matrix_os.util import digest

    auth = replace(auth, require_review=scenario == "pause")
    auth.isolated.return_value = scenario != "no_sandbox"
    auth.stopped.return_value = scenario == "stop"
    plan = deepcopy(PLAN)
    step = plan["steps"][0]
    if scenario == "deny":
        step["capability"] = "secrets.read"
    app = FastAPI()

    @app.middleware("http")
    async def trusted(request, call_next):
        request.state.grant_authority = auth
        return await call_next(request)

    app.include_router(router)
    client = TestClient(app, headers={"X-Matrix-Profile": "hello-v1"})
    guardian = HttpGuardian("guardian", "http://testserver")
    runtime, treasury, driver = Mock(), Mock(), Mock(identity="worker")
    runtime.create_workflow.return_value = {"run_id": "workflow"}
    driver.submit_bound.side_effect = lambda task, _graph: {
        "run_id": "job",
        "binding_digest": digest(task),
    }
    treasury.grant.return_value = BUDGET
    graph = {
        "schema_version": "1.0",
        "graph_id": "g1",
        "plan_id": "p1",
        "goal": plan["goal"],
        "nodes": [
            {
                "node_id": "s1",
                "kind": "capability",
                "capability": step["capability"],
                "objective": step["objective"],
                "risk": "low",
                "depends_on": [],
                "proof": {k: step[k] for k in ("success_criteria", "verifiers")},
            }
        ],
        "execution_policy": {
            "authority": "matrix-os",
            "requires_policy_grant": True,
            "requires_budget_grant": True,
            "verification_required": True,
        },
    }
    kernel = CognitiveKernelV2(
        Config(),
        ai=Mock(plan=Mock(return_value=plan)),
        context=Mock(),
        guardian=guardian,
        treasury=treasury,
        architect=Mock(compile=Mock(return_value=graph)),
        runtime=runtime,
        executor=driver,
    )

    def send(url, payload, **_kwargs):
        response = client.post(url, json=payload)
        response.raise_for_status()
        return response.json()

    with patch("matrix_os.adapters.http.post_json", side_effect=send):
        run = kernel.prepare(plan["goal"])
    assert run.status == expected
    driver.submit.assert_not_called()
    if expected != "compiled":
        treasury.grant.assert_not_called()
        driver.submit_bound.assert_not_called()
        return

    coordinator = MaintenanceCoordinator(
        kernel,
        tmp_path / "os.db",
        tenant_id="tenant",
        workspace_id="work",
        verifier=Mock(identity="isolated-stdio-oracle"),
        clock=auth.clock,
        authorize=lambda t: auth.authorize(t, budget=run.budget_grant),
    )
    if scenario == "revoked":
        auth.revoke(run.policy_grant["grant_id"])
    if scenario == "late_stop":
        auth.stopped.side_effect = [False, True]
    if scenario != "read":
        with pytest.raises(PermissionError):
            coordinator.submit(run)
        driver.submit_bound.assert_not_called()
        return
    assert coordinator.submit(run)["stage"] == "executing"
    driver.submit_bound.assert_called_once()
    assert driver.submit_bound.call_args.args[0]["capability"] == "mcp.hello.read"
