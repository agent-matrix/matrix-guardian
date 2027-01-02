"""Private, tenant-scoped authorization for the OS hello calibration profile."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .risk_profile import evaluate_plan


PROFILE = "hello-v1"
READ = "mcp.hello.read"
REVISION = "c80b16a581ae8f4114bbc55850c64e7faef2600f"
SANDBOX = "require_sandbox"
PAUSE = "require_human_approval"
LIFETIME = timedelta(minutes=1)
ACTION = {
    "type": "matrix.task.v1",
    "capability": READ,
    "target_ref": "fixture://hello/stdio",
    "revision": REVISION,
    "tool": "hello",
    "transport": "stdio",
    "arguments": {},
    "sandbox_required": True,
    "verifier": "isolated-stdio-oracle",
    "max_mxu": 1,
    "max_tokens": 0,
    "max_tool_calls": 1,
}


def _digest(value: object) -> str:
    # Preserve the JSON separators used by matrix_os.util.digest.
    return (
        "sha256:"
        + hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()
    )


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timezone required")
    return value.astimezone(UTC)


def _require(condition: bool) -> None:
    if not condition:
        raise PermissionError("missing, stale or out-of-scope authorization")


def _eligible(plan: dict) -> bool:
    steps = plan.get("steps")
    if plan.get("schema_version") != "2.0" or not isinstance(steps, list) or len(steps) != 1:
        return False
    step = steps[0]
    return (
        isinstance(step, dict)
        and isinstance(step.get("step_id"), str)
        and bool(step["step_id"].strip())
        and step.get("capability") == READ
        and step.get("risk") == "low"
        and step.get("objective") == "Invoke hello with {}"
        and step.get("success_criteria") == ["Exact text Hello, stdio World!"]
        and step.get("verifiers") == [ACTION["verifier"]]
        and not any(
            step.get(k)
            for k in ("inputs", "depends_on", "preconditions", "allowed_paths", "rollback")
        )
    )


@dataclass(frozen=True)
class GrantAuthority:
    """Construct only from authenticated operator context, never from request JSON.

    Use a private database per deployment. The sandbox verifier receives the entire
    task and must resolve current evidence independently of the sender.
    """

    database: Path
    tenant: str
    workspace: str
    version: str
    stopped: Callable[[], bool]
    isolated: Callable[[dict], bool]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    require_review: bool = True

    def __post_init__(self) -> None:
        """Create a durable ledger. A disabled scope stays disabled across restarts."""
        if not all(x.strip() for x in self.scope) or type(self.require_review) is not bool:
            raise ValueError("tenant, workspace, version and review policy required")
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS bindings (
                id TEXT PRIMARY KEY, tenant TEXT, workspace TEXT, version TEXT,
                record TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, task_digest TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS disabled (
                tenant TEXT, workspace TEXT, version TEXT, PRIMARY KEY(tenant,workspace,version)
            )""")

    @property
    def scope(self) -> tuple[str, str, str]:
        """Resolve the policy revision and authenticated partition together."""
        return self.tenant, self.workspace, self.version

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _enabled(self, db: sqlite3.Connection) -> None:
        _require(
            db.execute(
                "SELECT 1 FROM disabled WHERE tenant=? AND workspace=? AND version=?", self.scope
            ).fetchone()
            is None
        )

    def evaluate(self, plan: dict) -> dict:
        """Issue only a finite sandbox read, pause, denial or emergency stop."""
        plan = deepcopy(plan)
        if not isinstance(plan.get("plan_id"), str) or not plan["plan_id"].strip():
            raise ValueError("plan_id required")
        if not isinstance(plan.get("steps", []), list):
            raise TypeError("expected steps array")
        risk = evaluate_plan(plan)["decision"]
        eligible = risk == "allow" and _eligible(plan)
        decision = "deny"
        if self.stopped() is not False:
            decision = "emergency_stop"
        elif eligible:
            decision = PAUSE if self.require_review else SANDBOX
        now = _utc(self.clock())
        grant = {
            "grant_id": "pg_" + uuid4().hex,
            "plan_id": plan["plan_id"],
            "decision": decision,
            "allowed_capabilities": [READ] if decision == SANDBOX else [],
            "expires_at": (now + LIFETIME).isoformat(),
        }
        record = {
            "grant": grant,
            "issued": now.isoformat(),
            "initial_decision": decision,
            "plan_digest": _digest(plan),
            "reviewer": None,
            "profile": PROFILE,
            "step": plan["steps"][0]["step_id"] if eligible else None,
            "action": ACTION if eligible else {},
        }
        with self._transaction() as db:
            self._enabled(db)
            db.execute(
                "INSERT INTO bindings(id,tenant,workspace,version,record) VALUES(?,?,?,?,?)",
                (grant["grant_id"], *self.scope, json.dumps(record)),
            )
        return grant

    def _read(self, db: sqlite3.Connection, key: str) -> dict:
        row = db.execute(
            """SELECT record,revoked,task_digest FROM bindings
            WHERE id=? AND tenant=? AND workspace=? AND version=?""",
            (key, *self.scope),
        ).fetchone()
        if row is None:
            raise PermissionError("unknown binding")
        return dict(json.loads(row[0]), revoked=bool(row[1]), task_digest=row[2])

    def inspect(self, key: str) -> dict:
        """Return a detached audit view, including revoked decisions."""
        with self._transaction() as db:
            return dict(
                self._read(db, key),
                tenant=self.tenant,
                workspace=self.workspace,
                version=self.version,
            )

    def _live(self, db: sqlite3.Connection, key: str) -> dict:
        self._enabled(db)
        record = self._read(db, key)
        _require(not record["revoked"] and record["profile"] == PROFILE)
        now = _utc(self.clock())
        _require(
            datetime.fromisoformat(record["issued"])
            <= now
            < datetime.fromisoformat(record["grant"]["expires_at"])
        )
        return record

    def approve(self, key: str, plan: dict, *, reviewer: str) -> dict:
        """Record a trusted human decision once, without extending the lifetime."""
        with self._transaction() as db:
            record = self._live(db, key)
            grant = record["grant"]
            _require(grant["decision"] == PAUSE and record["plan_digest"] == _digest(plan))
            _require(
                isinstance(reviewer, str) and bool(reviewer.strip()) and self.stopped() is False
            )
            record["reviewer"] = reviewer
            record["reviewed_at"] = _utc(self.clock()).isoformat()
            grant.update(decision=SANDBOX, allowed_capabilities=[READ])
            db.execute("UPDATE bindings SET record=? WHERE id=?", (json.dumps(record), key))
            return grant

    def revoke(self, key: str) -> None:
        """Fence a grant without deleting its history."""
        with self._transaction() as db:
            self._read(db, key)
            db.execute("UPDATE bindings SET revoked=1 WHERE id=?", (key,))

    def disable(self) -> None:
        """Retire this policy revision and atomically revoke outstanding bindings."""
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO disabled VALUES (?,?,?)", self.scope)
            db.execute(
                "UPDATE bindings SET revoked=1 WHERE tenant=? AND workspace=? AND version=?",
                self.scope,
            )

    def authorize(self, task: dict, *, budget: dict) -> str:
        """Recheck before submission and at the worker. Treasury owns quota checks."""
        task = deepcopy(task)
        key = task["policy_ref"]
        fingerprint = _digest(task)
        _require(self.isolated(deepcopy(task)) is True)
        with self._transaction() as db:
            record = self._live(db, key)
            grant = record["grant"]
            _require(grant["decision"] == SANDBOX and record["task_digest"] in (None, fingerprint))
            _require(not self.require_review or bool(record["reviewer"]))
            expected = dict(
                record["action"],
                tenant_id=self.tenant,
                workspace_id=self.workspace,
                attempt_id="a1",
                effect_key=_digest(
                    [self.tenant, self.workspace, task.get("run_id"), record["step"]]
                ),
                step_id=record["step"],
                task_id=record["step"],
                plan_id=grant["plan_id"],
                plan_digest=record["plan_digest"],
                budget_ref=budget["grant_id"],
                grants_digest=_digest([grant, budget]),
            )
            identifiers = {"worker", "run_id", "trace_id", "graph_id", "graph_digest", "budget_ref"}
            _require(all(isinstance(task.get(k), str) and task[k].strip() for k in identifiers))
            _require(task["worker"] != task["verifier"])
            _require(
                set(task) == expected.keys() | identifiers | {"policy_ref", "issued_at", "deadline"}
            )
            _require(_digest({k: task.get(k) for k in expected}) == _digest(expected))
            issued = _utc(datetime.fromisoformat(task["issued_at"]))
            deadline = _utc(datetime.fromisoformat(task["deadline"]))
            _require(
                datetime.fromisoformat(record["issued"])
                <= issued
                <= _utc(self.clock())
                < deadline
                <= min(datetime.fromisoformat(grant["expires_at"]), issued + timedelta(seconds=30))
            )
            _require(self.stopped() is False)
            db.execute("UPDATE bindings SET task_digest=? WHERE id=?", (fingerprint, key))
        return fingerprint
