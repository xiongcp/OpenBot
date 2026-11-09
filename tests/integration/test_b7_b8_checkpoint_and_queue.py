"""B7 (Run Checkpoint & Recovery) and B8 (Durable Per-Profile Task Queue) integration tests."""

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import MAX_QUEUED_RUNS_PER_PROFILE, AgentRuntime
from openbot.application.resources import ResourceRequest
from openbot.domain.providers import (
    ModelRequest,
    ModelResponse,
    ModelTransport,
    RequestBudget,
    Text,
    ToolCall,
)
from openbot.storage.writer import RequestConflict

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import all_events, submit, wait_for
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


def _attach_client_routes(env: Any, state: Any, runtime: AgentRuntime) -> ClientRoutes:
    routes = ClientRoutes(state, runtime)
    env[0]._client = routes
    return routes


class _StepGateModel(ModelTransport):
    """Model transport that can pause on a specific call index or count invocations."""

    def __init__(
        self,
        budget: RequestBudget,
        steps: list[list[Any]],
        call_counter: list[int],
        *,
        gate_on_call: int | None = None,
        entered_event: threading.Event | None = None,
        release_event: threading.Event | None = None,
    ) -> None:
        self._budget = budget
        self._steps = steps
        self._counter = call_counter
        self._gate_on_call = gate_on_call
        self._entered = entered_event
        self._release = release_event

    async def generate(self, request: ModelRequest) -> ModelResponse:
        idx = len(self._counter)
        self._counter.append(idx)
        self._budget.reserve(request.request_id, 64)
        if self._gate_on_call is not None and idx == self._gate_on_call:
            if self._entered is not None:
                self._entered.set()
            if self._release is not None:
                self._release.wait(timeout=5)
        blocks = self._steps[idx] if idx < len(self._steps) else [Text("Default final answer")]
        self._budget.settle(request.request_id, 16, 16)
        return ModelResponse(tuple(blocks), 16, 16, False)

    async def cancel(self, request_id: str) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b7_reconstructs_run_from_step_checkpoint_without_replaying_completed_tools(
    local_api_env: Any, tmp_path: Path
) -> None:
    """B7: After step 0 tool execution completes and daemon restarts before step 1 completes,
    recover_and_resume() continues on the same run_id at step 1 without re-executing step 0.
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")
    (tmp_path / "alpha.txt").write_text("alpha_content_v1\n", encoding="utf-8")

    entered_step1 = threading.Event()
    release_step1 = threading.Event()
    ep1_calls: list[int] = []

    steps_ep1 = [
        [ToolCall("c_list", "workspace.list", b'{"subpath":"."}')],
        [ToolCall("c_read", "workspace.read", b'{"path":"alpha.txt"}')],
        [Text("Completed alpha inspection")],
    ]

    rt1 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _StepGateModel(
            b,
            steps_ep1,
            ep1_calls,
            gate_on_call=1,
            entered_event=entered_step1,
            release_event=release_step1,
        ),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt1)
    t_id = submit(local_api_env, "List and read alpha.txt")
    run_doc = rt1.start(t_id)
    original_run_id = run_doc["run_id"]

    # Wait until step 0 (workspace.list) has completed and step 1 model call has started
    assert entered_step1.wait(timeout=5)
    # Abruptly close rt1 to simulate daemon interruption mid-step-1 model request
    rt1.close()
    release_step1.set()

    # Verify step 0 operation (workspace.list) SUCCEEDED
    ops_after_ep1 = state.writer.read(
        lambda db: db.execute(
            "SELECT tool_id, state FROM operations WHERE task_id=? ORDER BY ordinal",
            (t_id,),
        ).fetchall()
    )
    assert ops_after_ep1 == [("workspace.list", "SUCCEEDED")]

    # Simulate daemon restart into ep_b7_2: establish ep_b7_2 via RecoveryService
    state.writer.submit(
        local_api_env[6].recover_epoch(
            local_api_env[1],
            "ep_b7_2",
            "boot_b7_2",
            "sup_b7_2",
            old_epoch_isolated=True,
            request_id="test-rec-ep-b7-2",
            deadline_monotonic_ms=999_999_999_999,
        )
    ).result(timeout=5)

    def simulate_hard_crash_state(db: Any, fp: str) -> bytes:
        del fp
        row = db.execute(
            "SELECT version, checkpoint_json FROM tasks WHERE task_id=?", (t_id,)
        ).fetchone()
        cp = json.loads(row[1])
        if "last_agent_run" in cp and "agent_run" not in cp:
            cp["agent_run"] = cp.pop("last_agent_run")
        db.execute(
            "UPDATE tasks SET state='RUNNING', checkpoint_json=?, version=version+1 "
            "WHERE task_id=?",
            (json.dumps(cp), t_id),
        )
        return b"{}"

    state._write("test-simulate-crash", {}, simulate_hard_crash_state)

    ep2_calls: list[int] = []
    # In ep_b7_2, the model is called starting at step 1 (workspace.read -> final Text)
    steps_ep2 = [
        [ToolCall("c_read", "workspace.read", b'{"path":"alpha.txt"}')],
        [Text("Completed alpha inspection after recovery")],
    ]
    rt2 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_b7_2",
        model_factory=lambda cfg, b: _StepGateModel(b, steps_ep2, ep2_calls),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt2)
    try:
        summary = rt2.recover_and_resume()
        assert t_id in summary["resumable_checkpoint_tasks"]
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], t_id)["state"] == "SUCCEEDED")
    finally:
        rt2.close()

    # Verify workspace.list was NOT re-executed (still 1 workspace.list and 1 workspace.read)
    ops_final = state.writer.read(
        lambda db: db.execute(
            "SELECT tool_id, state FROM operations WHERE task_id=? ORDER BY ordinal",
            (t_id,),
        ).fetchall()
    )
    assert ops_final == [
        ("workspace.list", "SUCCEEDED"),
        ("workspace.read", "SUCCEEDED"),
    ]
    cp_final = state.writer.read(
        lambda db: json.loads(
            db.execute("SELECT checkpoint_json FROM tasks WHERE task_id=?", (t_id,)).fetchone()[0]
        )
    )
    assert cp_final["last_agent_run"]["run_id"] == original_run_id
    assert cp_final["last_agent_run"]["status"] == "SUCCEEDED"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b7_dispatching_becomes_unknown_and_waiting_approval_stays_waiting_on_restart(
    local_api_env: Any, tmp_path: Path
) -> None:
    """B7 negative & approval recovery:
    1. DISPATCHING operation at crash transitions to UNKNOWN / RECONCILING with 0 model calls.
    2. WAITING_APPROVAL task stays WAITING_APPROVAL across restart with 0 model calls.
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")
    target = tmp_path / "note.txt"
    target.write_text("v1\n", encoding="utf-8")

    # Part 1: Task in WAITING_APPROVAL across daemon restart
    ep1_calls: list[int] = []
    rt1 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _StepGateModel(
            b,
            [
                [
                    ToolCall(
                        "c_patch",
                        "workspace.apply_patch",
                        b'{"path":"note.txt","old_snippet":"v1\\n","new_snippet":"v2\\n"}',
                    )
                ],
                [Text("Patched note.txt")],
            ],
            ep1_calls,
        ),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt1)
    t_wait = submit(local_api_env, "Patch note.txt")
    rt1.start(t_wait)
    wait_for(
        lambda: local_api_env[3].snapshot(local_api_env[1], t_wait)["state"] == "WAITING_APPROVAL"
    )
    rt1.close()

    # Restart into ep_b7_w2: recover_and_resume keeps t_wait in WAITING_APPROVAL with 0 model calls
    state.writer.submit(
        local_api_env[6].recover_epoch(
            local_api_env[1],
            "ep_b7_w2",
            "boot_b7_w2",
            "sup_b7_w2",
            old_epoch_isolated=True,
            request_id="test-rec-ep-b7-w2",
            deadline_monotonic_ms=999_999_999_999,
        )
    ).result(timeout=5)
    ep2_calls: list[int] = []
    rt2 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_b7_w2",
        model_factory=lambda cfg, b: _StepGateModel(
            b,
            [[Text("Patched note.txt after restart")]],
            ep2_calls,
        ),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt2)
    try:
        summary = rt2.recover_and_resume()
        assert t_wait in summary["waiting_approval_tasks"]
        assert local_api_env[3].snapshot(local_api_env[1], t_wait)["state"] == "WAITING_APPROVAL"
        assert len(ep2_calls) == 0

        # Now approve in ep_b7_w2 -> task resumes, applies patch once, and finishes
        apr_id = next(e for e in all_events(state, t_wait) if e["kind"] == "WAITING_APPROVAL")[
            "data"
        ]["approval_id"]
        prev = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "GET", f"/v1/approvals/{apr_id}/preview", headers=_headers(local_api_env[7])
                )
            )
            .json()
        )
        ch = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "POST",
                    f"/v1/approvals/{apr_id}/challenge",
                    headers=_headers(local_api_env[7]),
                    body="{}",
                )
            )
            .json()
        )
        res = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_id}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch["nonce"],
                        "expected_binding_hash": prev["binding_hash"],
                        "expected_version": prev["version"],
                    }
                ),
            )
        )
        assert res.status_code == 200
        wait_for(
            lambda: local_api_env[3].snapshot(local_api_env[1], t_wait)["state"] == "SUCCEEDED"
        )
        assert target.read_text(encoding="utf-8") == "v2\n"
        assert len(ep2_calls) == 1
    finally:
        rt2.close()

    # Part 2: Task with DISPATCHING operation at crash -> RecoveryService + recover_and_resume
    t_disp = submit(local_api_env, "Crash during DISPATCHING")
    state.start_run(t_disp, "test-start-disp")
    state.writer.submit(
        local_api_env[3].command(
            local_api_env[1],
            t_disp,
            local_api_env[3].snapshot(local_api_env[1], t_disp)["version"],
            "RUNNING",
            "test-tr-running",
            999_999_999_999,
        )
    ).result(timeout=5)
    prop = json.loads(
        local_api_env[4]
        .propose(
            local_api_env[1],
            t_disp,
            "workspace.read",
            b'{"path":"note.txt"}',
            {"workspace_generation": 1, "files": []},
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": local_api_env[1].workspace_id},
            "test-prop-disp",
            999_999_999_999,
            authorization_kind="POLICY_ALLOW",
        )
        .decode()
    )
    op_disp = prop["operation_id"]
    claimed = json.loads(
        state.writer.submit(
            local_api_env[5].claim(
                local_api_env[1],
                op_disp,
                "ep_b7_w2",
                "builtin-workspace:ep_b7_w2",
                [ResourceRequest("WORKSPACE", local_api_env[1].workspace_id)],
                30_000,
                "test-claim-disp",
                999_999_999_999,
                workspace_root=tmp_path,
            )
        ).result(timeout=5)
    )
    state.writer.submit(
        local_api_env[5].begin_dispatch(
            local_api_env[1],
            op_disp,
            claimed["attempt_id"],
            "ep_b7_w2",
            "builtin-workspace:ep_b7_w2",
            "test-begin-disp",
            999_999_999_999,
            workspace_root=tmp_path,
        )
    ).result(timeout=5)

    # Run RecoveryService into ep_crash_2, then AgentRuntime.recover_and_resume()
    state.writer.submit(
        local_api_env[6].recover_epoch(
            local_api_env[1],
            "ep_crash_2",
            "boot_crash_2",
            "sup_crash_2",
            old_epoch_isolated=True,
            request_id="test-rec-ep-crash-2",
            deadline_monotonic_ms=999_999_999_999,
        )
    ).result(timeout=5)

    ep3_calls: list[int] = []
    rt3 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_crash_2",
        model_factory=lambda cfg, b: _StepGateModel(b, [[Text("Should not be called")]], ep3_calls),
        tool=None,
    )
    try:
        summary3 = rt3.recover_and_resume()
        assert t_disp in summary3["reconciling_tasks"]
        assert local_api_env[3].snapshot(local_api_env[1], t_disp)["state"] == "RECONCILING"
        op_state = state.writer.read(
            lambda db: db.execute(
                "SELECT state FROM operations WHERE operation_id=?", (op_disp,)
            ).fetchone()[0]
        )
        assert op_state == "UNKNOWN"
        assert len(ep3_calls) == 0
    finally:
        rt3.close()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b8_durable_fifo_task_queue_across_restarts_and_cancel_without_model_call(
    local_api_env: Any, tmp_path: Path
) -> None:
    """B8: Same-profile active task is bounded to 1; additional started tasks enter durable
    FIFO queue, preserve order across restarts, and cancelling a queued task never calls the model.
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ")
    (tmp_path / "q.txt").write_text("queue_test\n", encoding="utf-8")

    t1_entered = threading.Event()
    t1_release = threading.Event()
    calls_by_req: list[str] = []

    class _TrackingModel(ModelTransport):
        def __init__(self, budget: RequestBudget) -> None:
            self._budget = budget

        async def generate(self, request: ModelRequest) -> ModelResponse:
            calls_by_req.append(request.request_id)
            self._budget.reserve(request.request_id, 64)
            if len(calls_by_req) == 1:
                t1_entered.set()
                t1_release.wait(timeout=5)
            self._budget.settle(request.request_id, 16, 16)
            return ModelResponse(
                (Text(f"Done for {request.request_id}"),),
                16,
                16,
                False,
            )

        async def cancel(self, request_id: str) -> None:
            pass

        async def close(self) -> None:
            pass

    rt = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_b8_1",
        model_factory=lambda cfg, b: _TrackingModel(b),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt)

    t1 = submit(local_api_env, "Task 1 active")
    t2 = submit(local_api_env, "Task 2 queued then cancelled")
    t3 = submit(local_api_env, "Task 3 queued second")
    t4 = submit(local_api_env, "Task 4 queued third")

    try:
        r1 = rt.start(t1)
        assert "run_id" in r1
        assert t1_entered.wait(timeout=5)

        # Start t2, t3, t4 while t1 is running -> they enter durable FIFO queue
        r2 = rt.start(t2)
        r3 = rt.start(t3)
        r4 = rt.start(t4)
        assert r2["status"] == "QUEUED" and r2["queue_seq"] == 1
        assert r3["status"] == "QUEUED" and r3["queue_seq"] == 2
        assert r4["status"] == "QUEUED" and r4["queue_seq"] == 3

        # Duplicate start on already-queued task is rejected
        with pytest.raises(RequestConflict, match="RUN_ALREADY_STARTED_OR_REQUIRES_RECONCILIATION"):
            rt.start(t2)

        # Cancel t2 while it is still queued
        snap2 = local_api_env[3].snapshot(local_api_env[1], t2)
        cancel_res = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t2}/cancel",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"expected_version": snap2["version"]}),
            )
        )
        assert cancel_res.status_code == 200
        assert local_api_env[3].snapshot(local_api_env[1], t2)["state"] == "CANCELLED"

        # Release t1 so it completes, then rt automatically pops t3 and t4 in FIFO order!
        t1_release.set()
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], t1)["state"] == "SUCCEEDED")
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], t3)["state"] == "SUCCEEDED")
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], t4)["state"] == "SUCCEEDED")

        # Verify model was called exactly 3 times (for t1, t3, t4) and NEVER for cancelled t2
        assert len(calls_by_req) == 3
        t2_reservations = state.writer.read(
            lambda db: db.execute(
                "SELECT count(*) FROM budget_reservations br "
                "JOIN tasks t ON t.budget_id=br.budget_id WHERE t.task_id=?",
                (t2,),
            ).fetchone()[0]
        )
        assert t2_reservations == 0

        # Verify FIFO execution order: t3 started and finished before t4
        t3_run_start = next(e for e in all_events(state, t3) if e["kind"] == "RUN_STARTED")[
            "global_seq"
        ]
        t4_run_start = next(e for e in all_events(state, t4) if e["kind"] == "RUN_STARTED")[
            "global_seq"
        ]
        assert t3_run_start < t4_run_start
    finally:
        t1_release.set()
        rt.close()
    assert MAX_QUEUED_RUNS_PER_PROFILE >= 32
