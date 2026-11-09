"""B9 Crash Matrix: claim, dispatch, result commit, patch journal, and real daemon SIGKILL."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import AgentRuntime
from openbot.application.resources import ResourceRequest
from openbot.application.runtime_results import record_result
from openbot.cli import discover_cli_session
from openbot.domain.providers import (
    ModelRequest,
    ModelResponse,
    ModelTransport,
    RequestBudget,
    Text,
)
from openbot.tools.filesystem_guard import WorkspaceFileGuard
from openbot.tools.workspace.commit_journal import PatchCommitJournal
from openbot.tools.workspace.patch import FileEditSpec, WorkspacePatchTool

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import submit, wait_for
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


def _attach_client_routes(env: Any, state: Any, runtime: AgentRuntime) -> ClientRoutes:
    routes = ClientRoutes(state, runtime)
    env[0]._client = routes
    return routes


class _SingleTextModel(ModelTransport):
    def __init__(self, budget: RequestBudget, text: str) -> None:
        self._budget = budget
        self._text = text

    async def generate(self, request: ModelRequest) -> ModelResponse:
        self._budget.reserve(request.request_id, 64)
        self._budget.settle(request.request_id, 16, 16)
        return ModelResponse((Text(self._text),), 16, 16, False)

    async def cancel(self, request_id: str) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b9_point1_crash_after_claim_before_begin_dispatch(
    local_api_env: Any, tmp_path: Path
) -> None:
    """Crash Point 1 (CLAIMED before DISPATCHING):
    When daemon crashes after claim() but before begin_dispatch():
    - Epoch recovery isolates ep_1 (STOPPED) and establishes ep_2.
    - RecoveryService.recover_operation abandons the undispatched CLAIMED attempt, releases leases,
      returns the operation to READY, and mints a RecoveryTicket (0 external side effects).
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")
    f_target = tmp_path / "p1.txt"
    f_target.write_text("before\n", encoding="utf-8")

    # Instantiate AgentRuntime once so workspace tools are registered in tool_registry
    rt_init = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=None,
        tool=None,
    )
    rt_init.close()

    t_id = submit(local_api_env, "Crash after claim")
    state.start_run(t_id, "b9-p1-start")
    state.writer.submit(
        local_api_env[3].command(
            local_api_env[1],
            t_id,
            local_api_env[3].snapshot(local_api_env[1], t_id)["version"],
            "RUNNING",
            "b9-p1-running",
            999_999_999_999,
        )
    ).result(timeout=5)

    prop = json.loads(
        local_api_env[4]
        .propose(
            local_api_env[1],
            t_id,
            "workspace.read",
            b'{"path":"p1.txt"}',
            {"workspace_generation": 1, "files": []},
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": local_api_env[1].workspace_id},
            "b9-p1-propose",
            999_999_999_999,
            authorization_kind="POLICY_ALLOW",
        )
        .decode()
    )
    op_id = prop["operation_id"]

    # Claim in ep_1, then crash before begin_dispatch
    claimed = json.loads(
        state.writer.submit(
            local_api_env[5].claim(
                local_api_env[1],
                op_id,
                "ep_1",
                "builtin-workspace:ep_1",
                [ResourceRequest("WORKSPACE", local_api_env[1].workspace_id)],
                10_000,
                "b9-p1-claim",
                999_999_999_999,
                workspace_root=tmp_path,
            )
        ).result(timeout=5)
    )
    att_id = claimed["attempt_id"]

    # Simulate crash before begin_dispatch: recover epoch into ep_2 and recover operation
    state.writer.submit(
        local_api_env[6].recover_epoch(
            local_api_env[1],
            "ep_2",
            "boot_p1_2",
            "sup_p1_2",
            old_epoch_isolated=True,
            request_id="b9-p1-rec-epoch",
            deadline_monotonic_ms=999_999_999_999,
        )
    ).result(timeout=5)

    rec_receipt, ticket = local_api_env[6].recover_operation(
        local_api_env[1],
        op_id,
        "ep_2",
        dispatch_was_sent=False,
        probe_status="CONFIRMED_NOT_EXECUTED",
        request_id="b9-p1-rec-op",
        deadline_monotonic_ms=999_999_999_999,
    )
    assert rec_receipt["operation_state"] == "READY"
    assert rec_receipt["retry_allowed"] is True
    assert ticket is not None

    op_state, att_status = state.writer.read(
        lambda db: (
            db.execute("SELECT state FROM operations WHERE operation_id=?", (op_id,)).fetchone()[0],
            db.execute(
                "SELECT status FROM operation_attempts WHERE attempt_id=?", (att_id,)
            ).fetchone()[0],
        )
    )
    assert op_state == "READY"
    assert att_status == "ABANDONED"
    assert f_target.read_text(encoding="utf-8") == "before\n"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b9_point2_crash_during_dispatching_preserves_unknown_and_consumed_approval(
    local_api_env: Any, tmp_path: Path
) -> None:
    """Crash Point 2 (DISPATCHING before result commit):
    - Operation approved -> CONSUMED -> claimed -> DISPATCHING.
    - Daemon crashes; recover_epoch transitions operation to UNKNOWN and task to RECONCILING.
    - Approval stays CONSUMED and cannot be re-decided or resurrected.
    - 0 automatic replay on restart; explicit reconciliation required.
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")
    f_target = tmp_path / "p2.txt"
    f_target.write_text("old_val\n", encoding="utf-8")

    # Propose a write operation requiring APPROVAL
    rt1 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _SingleTextModel(b, " unused "),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt1)
    t_id = submit(local_api_env, "Crash during write dispatch")
    state.start_run(t_id, "b9-p2-start")
    state.writer.submit(
        local_api_env[3].command(
            local_api_env[1],
            t_id,
            local_api_env[3].snapshot(local_api_env[1], t_id)["version"],
            "RUNNING",
            "b9-p2-running",
            999_999_999_999,
        )
    ).result(timeout=5)

    old_sha = hashlib.sha256(b"old_val\n").hexdigest()
    prop = json.loads(
        local_api_env[4]
        .propose(
            local_api_env[1],
            t_id,
            "workspace.apply_patch",
            b'{"path":"p2.txt","old_snippet":"old_val\\n","new_snippet":"new_val\\n"}',
            {
                "workspace_generation": 1,
                "files": [{"relative_path": "p2.txt", "sha256": f"sha256:{old_sha}"}],
            },
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": local_api_env[1].workspace_id},
            "b9-p2-propose",
            999_999_999_999,
            authorization_kind="APPROVAL",
        )
        .decode()
    )
    op_id = prop["operation_id"]
    apr_id = prop["approval_id"]

    # Approve via API
    prev = (
        local_api_env[0]
        .handle(
            ApiRequest("GET", f"/v1/approvals/{apr_id}/preview", headers=_headers(local_api_env[7]))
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
    res_apr = local_api_env[0].handle(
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
    assert res_apr.status_code == 200

    # Transition task back to RUNNING (as AgentRuntime does upon approval resume), then claim
    state.writer.submit(
        local_api_env[3].command(
            local_api_env[1],
            t_id,
            local_api_env[3].snapshot(local_api_env[1], t_id)["version"],
            "RUNNING",
            "b9-p2-resume-running",
            999_999_999_999,
        )
    ).result(timeout=5)
    claimed = json.loads(
        state.writer.submit(
            local_api_env[5].claim(
                local_api_env[1],
                op_id,
                "ep_1",
                "builtin-workspace:ep_1",
                [
                    ResourceRequest(
                        "WORKSPACE", local_api_env[1].workspace_id, expected_generation=1
                    )
                ],
                30_000,
                "b9-p2-claim",
                999_999_999_999,
                workspace_root=tmp_path,
            )
        ).result(timeout=5)
    )
    state.writer.submit(
        local_api_env[5].begin_dispatch(
            local_api_env[1],
            op_id,
            claimed["attempt_id"],
            "ep_1",
            "builtin-workspace:ep_1",
            "b9-p2-dispatch",
            999_999_999_999,
            workspace_root=tmp_path,
        )
    ).result(timeout=5)
    rt1.close()

    # Verify approval is CONSUMED
    apr_status = state.writer.read(
        lambda db: db.execute(
            "SELECT status FROM approvals WHERE approval_id=?", (apr_id,)
        ).fetchone()[0]
    )
    assert apr_status == "CONSUMED"

    # Crash and recover into ep_2
    rec_receipt = json.loads(
        state.writer.submit(
            local_api_env[6].recover_epoch(
                local_api_env[1],
                "ep_2",
                "boot_2",
                "sup_2",
                old_epoch_isolated=True,
                request_id="b9-p2-recover-ep2",
                deadline_monotonic_ms=999_999_999_999,
            )
        ).result(timeout=5)
    )
    assert op_id in rec_receipt["unknown_operations"]

    rt2 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_2",
        model_factory=lambda cfg, b: _SingleTextModel(b, " unused "),
        tool=None,
    )
    try:
        summary = rt2.recover_and_resume()
        assert t_id in summary["reconciling_tasks"]
        assert local_api_env[3].snapshot(local_api_env[1], t_id)["state"] == "RECONCILING"
        # Approval must STILL be CONSUMED and cannot be re-challenged/re-approved
        apr_status_after = state.writer.read(
            lambda db: db.execute(
                "SELECT status FROM approvals WHERE approval_id=?", (apr_id,)
            ).fetchone()[0]
        )
        assert apr_status_after == "CONSUMED"
        assert f_target.read_text(encoding="utf-8") == "old_val\n"
    finally:
        rt2.close()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b9_point3_crash_after_result_commit_before_step_checkpoint_folds_artifact_without_replay(
    local_api_env: Any, tmp_path: Path
) -> None:
    """Crash Point 3 (record_result committed in SQLite before _loop updates step_checkpoint):
    - step_checkpoint has step=0 and pending_call=workspace.read('data.txt').
    - operations table already has workspace.read SUCCEEDED with an OPERATION-scoped Artifact.
    - On restart, recover_and_resume() folds the SUCCEEDED operation's Artifact into step_checkpoint
      and finishes the run WITHOUT re-executing workspace.read!
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ")
    (tmp_path / "data.txt").write_text("verified_payload_42\n", encoding="utf-8")

    rt_init = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=None,
        tool=None,
    )
    rt_init.close()

    t_id = submit(local_api_env, "Crash right after record_result")
    run_doc = state.start_run(t_id, "b9-p3-start")
    state.writer.submit(
        local_api_env[3].command(
            local_api_env[1],
            t_id,
            local_api_env[3].snapshot(local_api_env[1], t_id)["version"],
            "RUNNING",
            "b9-p3-running",
            999_999_999_999,
        )
    ).result(timeout=5)

    # Propose, claim, dispatch, and commit record_result(unknown=False) for workspace.read
    prop = json.loads(
        local_api_env[4]
        .propose(
            local_api_env[1],
            t_id,
            "workspace.read",
            b'{"path":"data.txt"}',
            {"workspace_generation": 1, "files": []},
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": local_api_env[1].workspace_id},
            f"agent-propose:{run_doc['run_id']}:c_read{t_id}",
            999_999_999_999,
            authorization_kind="POLICY_ALLOW",
        )
        .decode()
    )
    op_id = prop["operation_id"]
    claimed = json.loads(
        state.writer.submit(
            local_api_env[5].claim(
                local_api_env[1],
                op_id,
                "ep_1",
                "builtin-workspace:ep_1",
                [ResourceRequest("WORKSPACE", local_api_env[1].workspace_id)],
                30_000,
                "b9-p3-claim",
                999_999_999_999,
                workspace_root=tmp_path,
            )
        ).result(timeout=5)
    )
    state.writer.submit(
        local_api_env[5].begin_dispatch(
            local_api_env[1],
            op_id,
            claimed["attempt_id"],
            "ep_1",
            "builtin-workspace:ep_1",
            "b9-p3-dispatch",
            999_999_999_999,
            workspace_root=tmp_path,
        )
    ).result(timeout=5)
    art = local_api_env[0]._artifacts.put(
        local_api_env[1],
        data=b"TAINTED_EXTERNAL tool result (data only):\nverified_payload_42\n",
        mime="text/plain",
        classification="WORKSPACE",
        scope_kind="OPERATION",
        operation_id=op_id,
        purpose="workspace-tool-output",
        request_id="b9-p3-art",
        deadline_monotonic_ms=999_999_999_999,
    )
    record_result(
        state.writer,
        local_api_env[1],
        task_id=t_id,
        operation_id=op_id,
        attempt_id=claimed["attempt_id"],
        runtime_epoch="ep_1",
        artifact_id=art.object_id,
        unknown=False,
        fencing_token=int(claimed["fencing_token"]),
    )

    # Save step_checkpoint as it existed right before _tool_call (step=0, pending_call=c_read)
    def inject_pre_return_checkpoint(db: Any, fp: str) -> bytes:
        del fp
        row = db.execute(
            "SELECT version, checkpoint_json FROM tasks WHERE task_id=?", (t_id,)
        ).fetchone()
        cp = json.loads(row[1])
        cp["agent_run"]["step_checkpoint"] = {
            "step": 0,
            "history": [{"kind": "text", "text": "User goal:\nCrash right after record_result"}],
            "pending_call": {
                "call_id": "c_read",
                "tool_name": "workspace.read",
                "arguments": '{"path":"data.txt"}',
            },
            "bundles": [],
        }
        db.execute(
            "UPDATE tasks SET checkpoint_json=?, version=version+1 WHERE task_id=?",
            (json.dumps(cp), t_id),
        )
        return b"{}"

    state._write("b9-p3-inject-cp", {}, inject_pre_return_checkpoint)

    # Recover into ep_2 and run recover_and_resume()
    state.writer.submit(
        local_api_env[6].recover_epoch(
            local_api_env[1],
            "ep_2",
            "boot_p3_2",
            "sup_p3_2",
            old_epoch_isolated=True,
            request_id="b9-p3-rec-ep2",
            deadline_monotonic_ms=999_999_999_999,
        )
    ).result(timeout=5)

    seen_histories: list[Any] = []

    class _VerifyFoldedModel(ModelTransport):
        def __init__(self, budget: RequestBudget) -> None:
            self._budget = budget

        async def generate(self, request: ModelRequest) -> ModelResponse:
            seen_histories.append(request.blocks)
            self._budget.reserve(request.request_id, 64)
            self._budget.settle(request.request_id, 16, 16)
            return ModelResponse((Text("Final answer from folded artifact"),), 16, 16, False)

        async def cancel(self, request_id: str) -> None:
            pass

        async def close(self) -> None:
            pass

    rt2 = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_2",
        model_factory=lambda cfg, b: _VerifyFoldedModel(b),
        tool=None,
    )
    try:
        summary = rt2.recover_and_resume()
        assert t_id in summary["resumable_checkpoint_tasks"]
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], t_id)["state"] == "SUCCEEDED")
    finally:
        rt2.close()

    # Verify workspace.read was NOT executed a second time (still only 1 operation row)
    ops_count = state.writer.read(
        lambda db: db.execute(
            "SELECT count(*) FROM operations WHERE task_id=?", (t_id,)
        ).fetchone()[0]
    )
    assert ops_count == 1
    assert len(seen_histories) == 1
    assert any(
        getattr(b, "call_id", None) == "c_read"
        and b"verified_payload_42" in getattr(b, "result", b"")
        for b in seen_histories[0]
    )
    assert state.run(t_id) == {}


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_b9_point4_crash_on_multifile_patch_write_rename_fsync_rolls_back_via_commit_journal(
    local_api_env: Any, tmp_path: Path
) -> None:
    """Crash Point 4 (WorkspacePatchTool write/rename/fsync & PatchCommitJournal recovery):
    - 4a: In-process failure on file 2 rolls back file 1 to exact original bytes and reports
          ROLLED_BACK_AFTER_PARTIAL_FAILURE with claims_cross_file_atomicity=False.
    - 4b: Process crash after file 1 is atomically renamed/fsynced on disk (with journal PREPARED
          or APPLIED) is deterministically rolled back via PatchCommitJournal.load().
    - 4c: If user modified file 1 after crash, recover_partial_failure detects
          CONFLICT_USER_MODIFIED and never clobbers the user's manual change.
    """
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")
    f1 = tmp_path / "mod1.py"
    f2 = tmp_path / "mod2.py"
    f1.write_text("x = 1\n", encoding="utf-8")
    f2.write_text("y = 2\n", encoding="utf-8")
    orig_f1_sha = hashlib.sha256(b"x = 1\n").hexdigest()
    orig_f2_sha = hashlib.sha256(b"y = 2\n").hexdigest()

    t_p4 = submit(local_api_env, "Multi-file patch journal crash test")
    journal_root = tmp_path / ".journals"
    patch_tool = WorkspacePatchTool(tmp_path, local_api_env[0]._artifacts, journal_root)
    bundle = patch_tool.propose_patch(
        local_api_env[1],
        task_id=t_p4,
        edits=(
            FileEditSpec("mod1.py", "x = 1\n", "x = 100\n"),
            FileEditSpec("mod2.py", "y = 2\n", "y = 200\n"),
        ),
        request_id="b9-p4-propose",
        deadline_monotonic_ms=999_999_999_999,
    )

    # 4a: Inject failure on mod2.py after mod1.py was written/renamed/fsynced
    report = patch_tool.apply_patch(
        local_api_env[1],
        bundle,
        inject_failure_on_path="mod2.py",
    )
    assert report.status == "ROLLED_BACK_AFTER_PARTIAL_FAILURE"
    assert report.claims_cross_file_atomicity is False
    assert report.recovery_actions == {
        "mod1.py": "RESTORED_ORIGINAL",
        "mod2.py": "FAILED_NOT_APPLIED",
    }
    assert hashlib.sha256(f1.read_bytes()).hexdigest() == orig_f1_sha
    assert hashlib.sha256(f2.read_bytes()).hexdigest() == orig_f2_sha

    # 4b: Simulate hard crash between write_atomic(mod1.py) and mark_file_applied(mod1.py)
    guard = WorkspaceFileGuard(tmp_path)
    jnl_crash = PatchCommitJournal(journal_root, "pbd_crash_4b")
    jnl_crash.record_Backup(
        relative_path="mod1.py",
        old_bytes=b"x = 1\n",
        old_sha256=orig_f1_sha,
        new_sha256=hashlib.sha256(b"x = 100\n").hexdigest(),
    )
    jnl_crash.record_Backup(
        relative_path="mod2.py",
        old_bytes=b"y = 2\n",
        old_sha256=orig_f2_sha,
        new_sha256=hashlib.sha256(b"y = 200\n").hexdigest(),
    )
    # mod1.py landed on disk via write_atomic, then process died before mark_file_applied
    guard.write_atomic("mod1.py", b"x = 100\n", guard.observe("mod1.py"))
    assert f1.read_bytes() == b"x = 100\n"

    reloaded = PatchCommitJournal.load(jnl_crash.journal_path)
    actions_4b = reloaded.recover_partial_failure(guard)
    assert actions_4b == {
        "mod2.py": "FAILED_NOT_APPLIED",
        "mod1.py": "RESTORED_ORIGINAL",
    }
    assert hashlib.sha256(f1.read_bytes()).hexdigest() == orig_f1_sha
    assert hashlib.sha256(f2.read_bytes()).hexdigest() == orig_f2_sha
    assert reloaded.read_manifest()["status"] == "ROLLED_BACK_AFTER_PARTIAL_FAILURE"

    # 4c: User manually edits mod1.py after crash -> CONFLICT_USER_MODIFIED
    jnl_conflict = PatchCommitJournal(journal_root, "pbd_crash_4c")
    jnl_conflict.record_Backup(
        relative_path="mod1.py",
        old_bytes=b"x = 1\n",
        old_sha256=orig_f1_sha,
        new_sha256=hashlib.sha256(b"x = 100\n").hexdigest(),
    )
    guard.write_atomic("mod1.py", b"x = 100\n", guard.observe("mod1.py"))
    jnl_conflict.mark_file_applied("mod1.py")
    # User edits mod1.py manually before recovery runs
    f1.write_text("x = 999_user_manual\n", encoding="utf-8")
    reloaded_c = PatchCommitJournal.load(jnl_conflict.journal_path)
    actions_4c = reloaded_c.recover_partial_failure(guard)
    assert actions_4c == {"mod1.py": "CONFLICT_USER_MODIFIED"}
    assert f1.read_text(encoding="utf-8") == "x = 999_user_manual\n"


def test_b9_point5_real_daemon_sigkill_and_restart_preserves_invariants(tmp_path: Path) -> None:
    """Crash Point 5: Real openbot daemon subprocess killed with SIGKILL and restarted."""
    profile, workspace = tmp_path / "profile", tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "demo.txt").write_text("b9 crash test\n", encoding="utf-8")
    root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(root / "services/core/src")}
    cmd = [
        sys.executable,
        "-m",
        "openbot",
        "daemon",
        "serve",
        "--profile-dir",
        str(profile),
        "--workspace-root",
        str(workspace),
    ]

    def launch() -> tuple[subprocess.Popen[str], Any]:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if proc.poll() is not None:
                raise AssertionError(proc.communicate(timeout=2)[1])
            try:
                sess = discover_cli_session(profile)
                resp = sess.call("GET", "/v1/client/health")
                if resp.status_code == 200:
                    return proc, sess
            except (PermissionError, ConnectionError, FileNotFoundError):
                pass
            time.sleep(0.03)
        proc.kill()
        proc.communicate(timeout=5)
        raise AssertionError("Daemon did not become ready")

    proc1, sess1 = launch()
    try:
        meta1 = json.loads((profile / "daemon_session.json").read_text(encoding="utf-8"))
        t1_res = sess1.call(
            "POST",
            "/v1/tasks",
            body={
                "workspace_id": meta1["workspace_id"],
                "goal": "Survive SIGKILL 1",
                "network_mode": "OFFLINE",
            },
        )
        assert t1_res.status_code in (200, 201)
        t1_id = t1_res.json()["task_id"]
        # Kill daemon 1 abruptly with SIGKILL (no graceful shutdown)
        os.kill(proc1.pid, signal.SIGKILL)
        proc1.wait(timeout=5)
    finally:
        if proc1.poll() is None:
            proc1.kill()
            proc1.communicate(timeout=5)

    # Restart daemon 2 on the same profile directory after SIGKILL
    proc2, sess2 = launch()
    try:
        meta2 = json.loads((profile / "daemon_session.json").read_text(encoding="utf-8"))
        assert meta2["runtime_epoch"] != meta1["runtime_epoch"]
        assert meta2["profile_id"] == meta1["profile_id"]
        health2 = sess2.call("GET", "/v1/client/health")
        assert health2.status_code == 200
        snap_t1 = sess2.call("GET", f"/v1/tasks/{t1_id}")
        assert snap_t1.status_code == 200
        assert snap_t1.json()["task_id"] == t1_id
        assert snap_t1.json()["state"] == "QUEUED"
    finally:
        proc2.terminate()
        proc2.communicate(timeout=8)
