"""Regression coverage for R01/R03/R13, using durable synthetic control-plane state."""

from typing import Any

import pytest
from openbot.application import operations
from openbot.application.agent_runtime import AgentRuntime, _SuspendForApproval
from openbot.domain.providers import Text, ToolCall, ToolResult

from tests.contracts.local_api.test_local_api_contracts import local_api_env
from tests.integration.test_agent_runtime import submit
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


def runtime_for(env: Any, workspace: Any) -> tuple[Any, AgentRuntime, str]:
    state = service(env)
    apply_config(state, mode="CONNECTED", workspace_tools="READ_WRITE", mcp_enabled=False)
    runtime = AgentRuntime(
        state=state,
        tasks=env[3],
        operations=env[4],
        dispatcher=env[5],
        artifacts=env[0]._artifacts,
        registry=env[0]._registry,
        workspace=workspace,
        runtime_epoch="ep_1",
        model_factory=None,
        tool=None,
    )
    task = submit(env, "Inspect allowed files")
    state.start_run(task, "review-start")
    runtime._transition(task, "RUNNING")
    return state, runtime, task


@pytest.mark.parametrize("tool", ["workspace.search", "workspace.list"])
def test_collection_read_applies_each_file_policy(
    local_api_env: Any, tmp_path: Any, tool: str
) -> None:
    (tmp_path / "private").mkdir()
    (tmp_path / "private/report.txt").write_text("SEARCH_CANARY_PRIVATE\n")
    (tmp_path / "sub/private").mkdir(parents=True)
    (tmp_path / "sub/private/nested.txt").write_text("SEARCH_CANARY_PRIVATE_NESTED\n")
    (tmp_path / "sub/allowed.txt").write_text("SEARCH_CANARY_SUB_PUBLIC\n")
    (tmp_path / "public.txt").write_text("SEARCH_CANARY_PUBLIC\n")
    state, runtime, task = runtime_for(local_api_env, tmp_path)
    apply_config(
        state,
        policy_rules=[
            {"effect": "DENY", "tool": "*", "path_glob": "private/**"},
            {"effect": "DENY", "tool": "*", "path_glob": "sub/private/**"},
        ],
    )
    try:
        with pytest.raises(PermissionError, match="WORKSPACE_PATH_DENIED"):
            runtime._tool_call(
                task, ToolCall("direct_read", "workspace.read", b'{"path":"private/report.txt"}')
            )
        arguments = (
            b'{"subpath":".","pattern":"SEARCH_CANARY"}'
            if tool.endswith("search")
            else b'{"subpath":"."}'
        )
        output = runtime._tool_call(task, ToolCall("collection", tool, arguments))
        assert "public.txt" in output
        assert "private/report.txt" not in output
        assert "sub/private/nested.txt" not in output
        assert "SEARCH_CANARY_PRIVATE" not in output

        sub_arguments = (
            b'{"subpath":"sub","pattern":"SEARCH_CANARY"}'
            if tool.endswith("search")
            else b'{"subpath":"sub"}'
        )
        sub_output = runtime._tool_call(task, ToolCall("collection_sub", tool, sub_arguments))
        assert "allowed.txt" in sub_output
        assert "private/nested.txt" not in sub_output
        assert "SEARCH_CANARY_PRIVATE_NESTED" not in sub_output
    finally:
        runtime.close()


def test_recovery_does_not_use_previous_calls_artifact(local_api_env: Any, tmp_path: Any) -> None:
    (tmp_path / "first.txt").write_text("FIRST_RESULT_ONLY\n")
    (tmp_path / "second.txt").write_text("SECOND_RESULT_REQUIRED\n")
    state, runtime, task = runtime_for(local_api_env, tmp_path)
    try:
        first = ToolCall("call_first", "workspace.read", b'{"path":"first.txt"}')
        output = runtime._tool_call(task, first)
        history = [Text("read both"), first, ToolResult(first.call_id, output.encode())]
        second = ToolCall("call_second", "workspace.read", b'{"path":"second.txt"}')
        runtime._save_step_checkpoint(task, 1, history, pending_call=second)
        runtime.recover_and_resume()
        checkpoint = state.run(task)["step_checkpoint"]
        assert checkpoint["pending_call"]["call_id"] == "call_second"
        assert not any(item.get("call_id") == "call_second" for item in checkpoint["history"])
    finally:
        runtime.close()


def test_recovery_recovers_only_matching_completed_call(local_api_env: Any, tmp_path: Any) -> None:
    (tmp_path / "second.txt").write_text("SECOND_RESULT_REQUIRED\n")
    state, runtime, task = runtime_for(local_api_env, tmp_path)
    try:
        call = ToolCall("call_second", "workspace.read", b'{"path":"second.txt"}')
        runtime._save_step_checkpoint(task, 1, [Text("read second")], pending_call=call)
        runtime._tool_call(task, call)
        runtime.recover_and_resume()
        checkpoint = state.run(task)["step_checkpoint"]
        assert checkpoint["pending_call"] is None
        result = next(item for item in checkpoint["history"] if item["kind"] == "tool_result")
        assert result["call_id"] == "call_second"
        assert "SECOND_RESULT_REQUIRED" in result["output"]
    finally:
        runtime.close()


def test_restart_retires_old_authority_approval_and_can_propose_again(
    local_api_env: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    (tmp_path / "note.txt").write_text("before\n")
    state, runtime, task = runtime_for(local_api_env, tmp_path)
    call = ToolCall(
        "patch_1",
        "workspace.apply_patch",
        b'{"path":"note.txt","old_snippet":"before","new_snippet":"after"}',
    )
    try:
        with pytest.raises(_SuspendForApproval):
            runtime._tool_call(task, call, history=[Text("change note")])
        old = state.run(task)["suspended"]["pending_approval_id"]
        old_nonce = local_api_env[0]._challenges.get(old)
        monkeypatch.setattr(operations, "_AUTHORITY_INSTANCE", "new-control-process")
        summary = runtime.recover_and_resume()
        assert old in summary["expired_approvals"]
        assert (
            state.writer.read(
                lambda db: db.execute(
                    "SELECT status FROM approvals WHERE approval_id=?", (old,)
                ).fetchone()[0]
            )
            == "EXPIRED"
        )
        assert runtime._snapshot(task)["state"] == "PAUSED"
        runtime.resume_paused(task)
        runtime._transition(task, "RUNNING")
        with pytest.raises(_SuspendForApproval):
            runtime._tool_call(task, call, history=[Text("change note")])
        new = state.run(task)["suspended"]["pending_approval_id"]
        assert new != old
        assert local_api_env[0]._challenges.get(new) != old_nonce
        assert (tmp_path / "note.txt").read_text() == "before\n"
    finally:
        runtime.close()


def test_cross_process_restart_retires_old_approval_and_completes_on_reapproval(
    tmp_path: Any,
) -> None:
    import json
    import os
    import subprocess
    import sys
    from dataclasses import asdict

    base = tmp_path / "restart"
    base.mkdir()
    gen = local_api_env.__wrapped__(base)
    env = next(gen)
    state = service(env)
    apply_config(state, mode="CONNECTED", workspace_tools="READ_WRITE", mcp_enabled=False)
    ws = base / "workspace"
    ws.mkdir()
    (ws / "note.txt").write_text("before\n")
    rt = AgentRuntime(
        state=state,
        tasks=env[3],
        operations=env[4],
        dispatcher=env[5],
        artifacts=env[0]._artifacts,
        registry=env[0]._registry,
        workspace=ws,
        runtime_epoch="ep_1",
        model_factory=None,
        tool=None,
    )
    call = ToolCall(
        "patch_1",
        "workspace.apply_patch",
        b'{"path":"note.txt","old_snippet":"before","new_snippet":"after"}',
    )
    try:
        task = submit(env, "change note")
        state.start_run(task, "probe-start")
        rt._transition(task, "RUNNING")
        with pytest.raises(_SuspendForApproval):
            rt._tool_call(task, call, history=[Text("change note")])
        pending = state.run(task)["suspended"]
        apr = pending["pending_approval_id"]
        (base / "restart-probe.json").write_text(
            json.dumps(
                {
                    "context": asdict(env[1]),
                    "task": task,
                    "approval": apr,
                    "nonce": env[0]._challenges.get(apr).decode(),
                }
            )
        )
    finally:
        rt.close()
        gen.close()

    script = """
import json, sys, time
from pathlib import Path
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.application.agent_runtime import AgentRuntime, _SuspendForApproval, _deserialize_bundle
from openbot.application.client_state import ClientState
from openbot.application.dispatch import DispatchService
from openbot.application.operations import OperationService
from openbot.application.recovery import RecoveryService
from openbot.application.state_machine import TaskStateService
from openbot.artifacts.store import ArtifactStore
from openbot.contracts import SchemaRegistry
from openbot.domain.providers import Text, ToolCall
from openbot.observability.redaction import RedactionPipeline
from openbot.policy.approvals import ApprovalService
from openbot.storage.inbox import InboundContext
from openbot.storage.writer import Writer
from tests.integration.storage.test_recovery import MemoryChallenges

base = Path(sys.argv[1])
meta = json.loads((base / "restart-probe.json").read_text())
ctx = InboundContext(**meta["context"])
registry = SchemaRegistry.from_directory(Path.cwd() / "contracts")
writer = Writer(base / "api.sqlite")
challenges = MemoryChallenges()
challenges.put(meta["approval"], meta["nonce"].encode())
state = ClientState(writer, ctx, RedactionPipeline())
rt = AgentRuntime(
    state=state,
    tasks=TaskStateService(writer),
    operations=OperationService(writer, challenges, registry),
    dispatcher=DispatchService(writer, registry),
    artifacts=ArtifactStore(writer, base / "api_blobs"),
    registry=registry,
    workspace=base / "workspace",
    runtime_epoch="ep_restart",
    model_factory=None,
    tool=None,
)
try:
    writer.submit(
        RecoveryService(writer, registry).recover_epoch(
            ctx, "ep_restart", "boot_restart", "sup_restart",
            old_epoch_isolated=True, request_id="restart-probe-recover",
            deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
        )
    ).result(5)
    summary = rt.recover_and_resume()
    routes = ClientRoutes(state, rt)
    preview_old = routes.preview(meta["approval"])
    t_id = meta["task"]
    rt.resume_paused(t_id)
    rt._transition(t_id, "RUNNING")
    call = ToolCall(
        "patch_1",
        "workspace.apply_patch",
        b'{"path":"note.txt","old_snippet":"before","new_snippet":"after"}',
    )
    try:
        rt._tool_call(t_id, call, history=[Text("change note")])
    except _SuspendForApproval:
        pass
    susp = state.run(t_id)["suspended"]
    new_apr = susp["pending_approval_id"]
    prev_new = routes.preview(new_apr)
    new_nonce = challenges.get(new_apr).decode()
    ApprovalService(writer, challenges, registry).decide(
        ctx,
        new_apr,
        json.dumps({
            "expected_version": prev_new["version"],
            "expected_binding_hash": prev_new["binding_hash"],
            "decision": "APPROVE",
            "nonce": new_nonce,
        }),
        "restart-approve-new",
        int(time.monotonic() * 1000) + 5000,
    )
    rt._transition(t_id, "RUNNING")
    bundle, edits = _deserialize_bundle(susp["bundle"])
    rt._patch_bundles[bundle.bundle_id] = bundle
    rt._patch_edits[bundle.bundle_id] = edits
    rt._dispatch_and_execute_workspace_tool(
        t_id, call, {"path": "note.txt", "old_snippet": "before", "new_snippet": "after"},
        susp["pending_operation_id"], 1, bundle,
    )
    print(json.dumps({
        "expired_approvals": summary["expired_approvals"],
        "old_approvable": preview_old["approvable"],
        "new_approval_id": new_apr,
        "note_text": (base / "workspace" / "note.txt").read_text(),
    }))
finally:
    rt.close()
    writer.close()
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(base)],
        env={**os.environ, "PYTHONPATH": ".:services/core/src:services/feishu_gateway/src"},
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(child.stdout.strip().splitlines()[-1])
    assert apr in res["expired_approvals"]
    assert res["old_approvable"] is False
    assert res["new_approval_id"] != apr
    assert res["note_text"] == "after\n"
