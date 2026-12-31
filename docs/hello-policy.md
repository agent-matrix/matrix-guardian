# Scoped hello grants

This opt-in profile covers the offline hello stdio read in [Matrix OS #15](https://github.com/agent-matrix/matrix-os/pull/15) at `02880eb2e4d20caffa37be8c1275608104854a6e`. It grants no other operation.

## Wiring

1. Configure a private SQLite file and a `GrantAuthority` per authenticated tenant, workspace and immutable policy version. Supply a trusted stop reader and a verifier that independently resolves fresh isolation evidence for the exact task, worker and revision. Fail on missing evidence. Rotate the policy version and retire the previous one whenever the policy changes.
2. After authenticating the OS, trusted middleware sets `request.state.grant_authority`. Negotiate `X-Matrix-Profile: hello-v1` on `POST /v1/evaluate` with the original `{"plan": ...}` body. Without the header the legacy evaluator remains available. A legacy grant has no binding here. Never infer identity, review or isolation from client headers or JSON.
3. Human review is the default. Resolve the paused decision through a trusted operator port. Bind `authority.approve(grant_id, reviewed_plan, reviewer=operator_id)` to the authenticated reviewer. Use the returned grant for the same plan. This does not reset expiry. A preauthorized calibration may explicitly set `require_review=False`. Neither mode bypasses sandbox verification.
4. Use `CognitiveKernelV2.prepare` with the default human flag. Keep the approved plan and grants immutable. At both coordinator checks and worker admission, call `authority.authorize(task, budget=trusted_grant)` alongside an independent Treasury check. Authorization pins a single task digest. It does not debit quota, authenticate a remote worker, deliver a task or prove execution. The worker must enforce the deadline and deduplicate the effect.
5. On rollback call `authority.disable()` before removing profile routing. This retires the scope permanently in the ledger. Read audit history with `inspect`. Reconcile any previously accepted effects separately.

## Offline check

With development dependencies and jsonschema installed, set `PYTHONPATH=src:/path/to/matrix-os` to the pinned checkout and run `python -m pytest -q tests/test_lm_grant_binding.py`. Seven cases need the OS checkout. They exercise the real client, schema validation and coordinator against the in-process route with synthetic operator, isolation, Treasury, Architect, Runtime and worker ports. A skipped case provides no integration evidence. No production authentication middleware or sandbox provider is enabled by this change.
