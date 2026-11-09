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
    (tmp_path / "public.txt").write_text("SEARCH_CANARY_PUBLIC\n")
    state, runtime, task = runtime_for(local_api_env, tmp_path)
    apply_config(state, policy_rules=[{"effect": "DENY", "tool": "*", "path_glob": "private/**"}])
    try:
        arguments = (
            b'{"subpath":".","pattern":"SEARCH_CANARY"}'
            if tool.endswith("search")
            else b'{"subpath":"."}'
        )
        output = runtime._tool_call(task, ToolCall("collection", tool, arguments))
        assert "public.txt" in output
        assert "private/report.txt" not in output
        assert "SEARCH_CANARY_PRIVATE" not in output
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
