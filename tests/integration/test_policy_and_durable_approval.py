"""Integration tests for C1/C2/C3 (POLICY_ALLOW, policy_rules) and B6 (durable approval)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.server import ApiRequest
from openbot.application import operations as ops_mod
from openbot.application.agent_runtime import AgentRuntime
from openbot.application.resources import ResourceRequest
from openbot.contracts import strict_json
from openbot.domain.clock import ClockSnapshot
from openbot.domain.providers import ModelRequest, ModelResponse, Text, ToolCall, ToolResult

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import all_events, decide, submit, wait_for
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


class _ScriptedStepsModel:
    def __init__(self, budget: Any, steps: list[ToolCall | Text]) -> None:
        self.budget = budget
        self.steps = steps

    async def generate(self, request: ModelRequest) -> ModelResponse:
        self.budget.reserve(request.request_id, request.reserved_cost_units)
        self.budget.settle(request.request_id, 10, 10)
        completed = sum(1 for b in request.blocks if isinstance(b, ToolResult))
        item = self.steps[min(completed, len(self.steps) - 1)]
        return ModelResponse((item,), 10, 10, False)

    async def cancel(self, request_id: str) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_c2_in_scope_readonly_auto_authorizes_with_full_ledger_and_rejects_escapes(
    local_api_env: Any, tmp_path: Path
) -> None:
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, max_steps=8, workspace_tools="READ")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "hello.py").write_text("GREETING = 'hello'\n", encoding="utf-8")

    steps: list[ToolCall | Text] = [
        ToolCall("c_list", "workspace.list", json.dumps({"subpath": "src"}).encode()),
        ToolCall("c_search", "workspace.search", json.dumps({"pattern": "GREETING"}).encode()),
        ToolCall("c_read", "workspace.read", json.dumps({"path": "src/hello.py"}).encode()),
        Text("已完成只读检查。 / Completed read-only inspection."),
    ]
    runtime = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _ScriptedStepsModel(b, steps),
        tool=None,
    )
    task = submit(local_api_env, "Inspect src/hello.py")
    try:
        runtime.start(task)
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], task)["state"] == "SUCCEEDED")
    finally:
        runtime.close()

    events = all_events(state, task)
    assert [e for e in events if e["kind"] == "WAITING_APPROVAL"] == []
    policy_allowed = [e for e in events if e["kind"] == "POLICY_ALLOWED"]
    assert len(policy_allowed) == 3
    for evt in policy_allowed:
        assert evt["data"]["reason_code"] in {"WORKSPACE_READ_ALLOWED", "POLICY_RULE_READ_ALLOWED"}
        assert str(evt["data"]["policy_version"]).startswith("policy-")

    rows = local_api_env[2].read(
        lambda db: db.execute(
            "SELECT tool_id, state, authorization_kind, current_attempt_id, result_artifact_id "
            "FROM operations WHERE task_id=? ORDER BY created_at",
            (task,),
        ).fetchall()
    )
    assert len(rows) == 3
    for tool_id, op_state, auth_kind, attempt_id, artifact_id in rows:
        assert tool_id in {"workspace.list", "workspace.search", "workspace.read"}
        assert op_state == "SUCCEEDED"
        assert auth_kind == "POLICY_ALLOW"
        assert attempt_id is not None
        assert artifact_id is not None

    # Negative: traversal, symlink escape, and sensitive files produce 0 dispatches
    outside = tmp_path.parent / "outside_c2.txt"
    outside.write_text("outside", encoding="utf-8")
    escape_link = tmp_path / "escape_link.txt"
    if escape_link.exists() or escape_link.is_symlink():
        escape_link.unlink()
    escape_link.symlink_to(outside)
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

    for bad_path in ("../outside_c2.txt", "escape_link.txt", ".env"):
        bad_runtime = AgentRuntime(
            state=state,
            tasks=local_api_env[3],
            operations=local_api_env[4],
            dispatcher=local_api_env[5],
            artifacts=local_api_env[0]._artifacts,
            registry=local_api_env[0]._registry,
            workspace=tmp_path,
            runtime_epoch="ep_1",
            model_factory=lambda cfg, b, p=bad_path: _ScriptedStepsModel(
                b, [ToolCall("c_bad", "workspace.read", json.dumps({"path": p}).encode())]
            ),
            tool=None,
        )
        bad_task = submit(local_api_env, f"Read {bad_path}")
        try:
            bad_runtime.start(bad_task)
            wait_for(
                lambda t=bad_task: any(e["kind"] == "RUN_INTERRUPTED" for e in all_events(state, t))
            )
            interrupted = next(
                e for e in all_events(state, bad_task) if e["kind"] == "RUN_INTERRUPTED"
            )
            assert interrupted["data"]["error_code"] == "FORBIDDEN_PATCH_TARGET"
            op_count = local_api_env[2].read(
                lambda db, t=bad_task: db.execute(
                    "SELECT count(*) FROM operations WHERE task_id=?", (t,)
                ).fetchone()[0]
            )
            assert op_count == 0
            snap_bad = local_api_env[3].snapshot(local_api_env[1], bad_task)
            local_api_env[0].handle(
                ApiRequest(
                    "POST",
                    f"/v1/tasks/{bad_task}/cancel",
                    headers=_headers(local_api_env[7]),
                    body=json.dumps({"expected_version": snap_bad["version"]}),
                )
            )
        finally:
            bad_runtime.close()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_c3_policy_rules_deny_overrides_allow_and_write_never_auto_approves(
    local_api_env: Any, tmp_path: Path
) -> None:
    state = service(local_api_env)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "token.txt").write_text("restricted\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("v = 1\n", encoding="utf-8")

    apply_config(
        state,
        mode="CONNECTED",
        mcp_enabled=False,
        workspace_tools="READ_WRITE",
        policy_rules=[
            {"effect": "ALLOW", "tool": "*", "path_glob": "**"},
            {"effect": "DENY", "tool": "workspace.read", "path_glob": "secrets/**"},
            {"effect": "ALLOW", "tool": "workspace.apply_patch", "path_glob": "**"},
        ],
    )

    # 1. DENY rule overrides ALLOW rule on secrets/token.txt
    deny_runtime = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _ScriptedStepsModel(
            b,
            [
                ToolCall(
                    "c_sec", "workspace.read", json.dumps({"path": "secrets/token.txt"}).encode()
                )
            ],
        ),
        tool=None,
    )
    t_deny = submit(local_api_env, "Read denied path")
    try:
        deny_runtime.start(t_deny)
        wait_for(lambda: any(e["kind"] == "RUN_INTERRUPTED" for e in all_events(state, t_deny)))
        interrupted = next(e for e in all_events(state, t_deny) if e["kind"] == "RUN_INTERRUPTED")
        assert interrupted["data"]["error_code"] == "WORKSPACE_PATH_DENIED"
        snap_d = local_api_env[3].snapshot(local_api_env[1], t_deny)
        local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t_deny}/cancel",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"expected_version": snap_d["version"]}),
            )
        )
    finally:
        deny_runtime.close()

    # 2. ALLOW rule on workspace.apply_patch never bypasses WAITING_APPROVAL
    write_runtime = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _ScriptedStepsModel(
            b,
            [
                ToolCall(
                    "c_write",
                    "workspace.apply_patch",
                    json.dumps(
                        {"path": "notes.txt", "old_snippet": "v = 1\n", "new_snippet": "v = 2\n"}
                    ).encode(),
                ),
                Text("Patched"),
            ],
        ),
        tool=None,
    )
    t_write = submit(local_api_env, "Write notes.txt")
    try:
        write_runtime.start(t_write)
        wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, t_write)))
        assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "v = 1\n"
        # Mutating policy_rules while approval is PENDING increments policy_version
        apply_config(
            state,
            policy_rules=[
                {"effect": "DENY", "tool": "workspace.apply_patch", "path_glob": "notes.txt"}
            ],
        )
        wait_evt = next(e for e in all_events(state, t_write) if e["kind"] == "WAITING_APPROVAL")
        apr_id = wait_evt["data"]["approval_id"]
        prev = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "GET", f"/v1/approvals/{apr_id}/preview", headers=_headers(local_api_env[7])
                )
            )
            .json()
        )
        ch = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_id}/challenge",
                headers=_headers(local_api_env[7]),
                body="{}",
            )
        )
        assert ch.status_code == 200
        dec = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_id}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch.json()["nonce"],
                        "expected_binding_hash": prev["binding_hash"],
                        "expected_version": prev["version"],
                    }
                ),
            )
        )
        assert dec.status_code == 403
        snap_w = local_api_env[3].snapshot(local_api_env[1], t_write)
        local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t_write}/cancel",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"expected_version": snap_w["version"]}),
            )
        )
    finally:
        write_runtime.close()

    # 3. Pre-existing READY POLICY_ALLOW operation is rejected at claim if policy_rules change
    apply_config(state, policy_rules=[])
    t_claim = submit(local_api_env, "Claim recheck test")
    dl = int(time.monotonic() * 1000) + 10_000
    snap_init = local_api_env[3].snapshot(local_api_env[1], t_claim)
    local_api_env[2].submit(
        local_api_env[3].command(
            local_api_env[1], t_claim, snap_init["version"], "RUNNING", "run-claim-test", dl
        )
    ).result(5)
    proposed = strict_json(
        local_api_env[4].propose(
            local_api_env[1],
            t_claim,
            "workspace.read",
            b'{"path":"notes.txt"}',
            {"workspace_generation": 1, "files": []},
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": "wsp_test1"},
            "prop-policy-allow-1",
            dl,
            authorization_kind="POLICY_ALLOW",
        )
    )
    op_id = str(proposed["operation_id"])
    assert proposed["operation_state"] == "READY"
    apply_config(
        state,
        policy_rules=[{"effect": "DENY", "tool": "workspace.read", "path_glob": "notes.txt"}],
    )
    with pytest.raises(PermissionError, match="Operation authorization conditions changed"):
        local_api_env[2].submit(
            local_api_env[5].claim(
                local_api_env[1],
                op_id,
                "ep_1",
                "exec-1",
                [ResourceRequest("WORKSPACE", "wsp_test1", expected_generation=1)],
                30_000,
                "claim-after-policy-change",
                dl,
            )
        ).result(5)
    snap_c = local_api_env[3].snapshot(local_api_env[1], t_claim)
    local_api_env[0].handle(
        ApiRequest(
            "POST",
            f"/v1/tasks/{t_claim}/cancel",
            headers=_headers(local_api_env[7]),
            body=json.dumps({"expected_version": snap_c["version"]}),
        )
    )


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b6_durable_waiting_approval_releases_worker_and_resumes_after_hours_or_expires(
    local_api_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock_state = {"utc_ms": 1_700_000_000_000, "mono_ms": 1_000_000}

    def fake_clock() -> ClockSnapshot:
        return ClockSnapshot(clock_state["utc_ms"], clock_state["mono_ms"], "boot-durable-b6")

    monkeypatch.setattr(ops_mod, "clock_now", fake_clock)
    from openbot.adapters.local_api import server as srv_mod
    from openbot.application import dispatch as disp_mod
    from openbot.policy import approvals as apr_mod

    monkeypatch.setattr(disp_mod, "clock_now", fake_clock)
    monkeypatch.setattr(apr_mod, "clock_now", fake_clock)
    monkeypatch.setattr(srv_mod, "clock_now", fake_clock)

    state = service(local_api_env)
    apply_config(
        state,
        mode="CONNECTED",
        mcp_enabled=False,
        workspace_tools="READ_WRITE",
        approval_ttl_minutes=1440,
    )
    target = tmp_path / "config.txt"
    target.write_text("mode = alpha\n", encoding="utf-8")

    steps: list[ToolCall | Text] = [
        ToolCall(
            "call_patch",
            "workspace.apply_patch",
            json.dumps(
                {
                    "path": "config.txt",
                    "old_snippet": "mode = alpha\n",
                    "new_snippet": "mode = beta\n",
                }
            ).encode(),
        ),
        Text("Updated config.txt to beta."),
    ]
    runtime1 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _ScriptedStepsModel(b, steps),
        tool=None,
    )
    task1 = submit(local_api_env, "Update config.txt to beta")
    run_info = runtime1.start(task1)
    orig_run_id = run_info["run_id"]
    wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, task1)))
    # Worker thread must terminate and release active_task_id while task is WAITING_APPROVAL
    wait_for(lambda: runtime1.health()["active_task_id"] is None)
    assert runtime1._thread is not None and not runtime1._thread.is_alive()
    assert local_api_env[3].snapshot(local_api_env[1], task1)["state"] == "WAITING_APPROVAL"
    runtime1.close()

    # Advance clock by +2 hours (+7,200,000 ms) — past old 15m limit, within 24h TTL
    clock_state["utc_ms"] += 7_200_000
    clock_state["mono_ms"] += 7_200_000

    # Create a new AgentRuntime instance (simulating daemon restart or new worker wakeup)
    runtime2 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _ScriptedStepsModel(b, steps),
        tool=None,
    )
    try:
        decide(local_api_env, state, task1, "APPROVE")
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], task1)["state"] == "SUCCEEDED")
        wait_for(lambda: any(e["kind"] == "RUN_FINISHED" for e in all_events(state, task1)))
        assert target.read_text(encoding="utf-8") == "mode = beta\n"
        finished_evts = [e for e in all_events(state, task1) if e["kind"] == "RUN_FINISHED"]
        assert len(finished_evts) == 1
        assert finished_evts[0]["run_id"] == orig_run_id
    finally:
        runtime2.close()

    # Negative: approval expiry after TTL transitions approval/operation to EXPIRED and pauses task
    runtime3 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _ScriptedStepsModel(
            b,
            [
                ToolCall(
                    "call_patch_2",
                    "workspace.apply_patch",
                    json.dumps(
                        {
                            "path": "config.txt",
                            "old_snippet": "mode = beta\n",
                            "new_snippet": "mode = gamma\n",
                        }
                    ).encode(),
                ),
                Text("Never reached"),
            ],
        ),
        tool=None,
    )
    task2 = submit(local_api_env, "Expire approval test")
    try:
        runtime3.start(task2)
        wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, task2)))
        wait_for(lambda: runtime3.health()["active_task_id"] is None)
        wait_evt2 = next(e for e in all_events(state, task2) if e["kind"] == "WAITING_APPROVAL")
        apr2 = wait_evt2["data"]["approval_id"]
        op2 = wait_evt2["data"]["operation_id"]

        # Advance clock by +25 hours (+90,000,000 ms) past 24h TTL
        clock_state["utc_ms"] += 90_000_000
        clock_state["mono_ms"] += 90_000_000
        expired_list = runtime3.expire_pending_approvals()
        assert apr2 in expired_list
        snap2 = local_api_env[3].snapshot(local_api_env[1], task2)
        assert snap2["state"] == "PAUSED"
        cp2 = local_api_env[2].read(
            lambda db: strict_json(
                db.execute(
                    "SELECT checkpoint_json FROM tasks WHERE task_id=?", (task2,)
                ).fetchone()[0]
            )
        )
        assert cp2["paused_reason"] == "APPROVAL_EXPIRED"
        apr_status, op_state = local_api_env[2].read(
            lambda db: (
                db.execute("SELECT status FROM approvals WHERE approval_id=?", (apr2,)).fetchone()[
                    0
                ],
                db.execute("SELECT state FROM operations WHERE operation_id=?", (op2,)).fetchone()[
                    0
                ],
            )
        )
        assert apr_status == "EXPIRED"
        assert op_state == "EXPIRED"
        assert target.read_text(encoding="utf-8") == "mode = beta\n"
    finally:
        runtime3.close()
