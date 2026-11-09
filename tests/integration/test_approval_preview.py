"""Integration tests for C5: multi-file approval preview, hash binding, and fail-closed gates."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import AgentRuntime
from openbot.domain.providers import ModelRequest, ModelResponse, Text, ToolCall, ToolResult
from openbot.policy.approvals import MAX_PREVIEW_DIFF_BYTES

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import all_events, submit, wait_for
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


class _StepsModel:
    def __init__(self, budget: Any, steps: list[ToolCall | Text]) -> None:
        self.budget = budget
        self.steps = steps

    async def generate(self, request: ModelRequest) -> ModelResponse:
        self.budget.reserve(request.request_id, request.reserved_cost_units)
        self.budget.settle(request.request_id, 10, 10)
        completed = sum(1 for b in request.blocks if isinstance(b, ToolResult))
        return ModelResponse((self.steps[min(completed, len(self.steps) - 1)],), 10, 10, False)

    async def cancel(self, request_id: str) -> None:
        pass

    async def close(self) -> None:
        pass


def _attach_client_routes(env: Any, state: Any, runtime: AgentRuntime) -> ClientRoutes:
    routes = ClientRoutes(state, runtime)
    env[0]._client = routes
    return routes


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_c5_multifile_patch_preview_binds_hashes_and_applies_atomically(
    local_api_env: Any, tmp_path: Path
) -> None:
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")
    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.py"
    file_a.write_text("ALPHA = 1\n", encoding="utf-8")
    file_b.write_text("BETA = 10\n", encoding="utf-8")

    edits = [
        {"path": "a.py", "old_snippet": "ALPHA = 1\n", "new_snippet": "ALPHA = 2\n"},
        {"path": "b.py", "old_snippet": "BETA = 10\n", "new_snippet": "BETA = 20\n"},
    ]
    steps: list[ToolCall | Text] = [
        ToolCall("c_prop", "workspace.propose_patch", json.dumps({"edits": edits}).encode()),
        ToolCall("c_apply", "workspace.apply_patch", json.dumps({"edits": edits}).encode()),
        Text("Both files updated."),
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
        model_factory=lambda cfg, b: _StepsModel(b, steps),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, runtime)
    task = submit(local_api_env, "Update a.py and b.py")
    try:
        runtime.start(task)
        wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, task)))
        wait_evt = next(e for e in all_events(state, task) if e["kind"] == "WAITING_APPROVAL")
        apr_id = wait_evt["data"]["approval_id"]

        prev_res = local_api_env[0].handle(
            ApiRequest("GET", f"/v1/approvals/{apr_id}/preview", headers=_headers(local_api_env[7]))
        )
        assert prev_res.status_code == 200
        preview = prev_res.json()
        assert preview["approvable"] is True
        assert preview["unapprovable_reason"] is None
        assert preview["preview_hash"] == preview["binding_hash"]
        assert len(preview["files"]) == 2
        paths = [f["path"] for f in preview["files"]]
        assert paths == ["a.py", "b.py"]
        for f_entry in preview["files"]:
            assert f_entry["old_sha256"] and len(f_entry["old_sha256"]) == 64
            assert f_entry["new_sha256"] and len(f_entry["new_sha256"]) == 64
            assert f_entry["truncated"] is False
            assert f_entry["binary"] is False
            assert f_entry["precondition_drift"] is False
        assert any("+ALPHA = 2" in ln for ln in preview["files"][0]["diff_lines"])
        assert any("+BETA = 20" in ln for ln in preview["files"][1]["diff_lines"])

        # Negative: mismatched expected_preview_hash is rejected with 403
        ch1 = (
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
        bad_dec = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_id}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch1["nonce"],
                        "expected_binding_hash": preview["binding_hash"],
                        "expected_version": preview["version"],
                        "expected_preview_hash": "sha256:" + "0" * 64,
                    }
                ),
            )
        )
        assert bad_dec.status_code == 403
        assert file_a.read_text(encoding="utf-8") == "ALPHA = 1\n"
        assert file_b.read_text(encoding="utf-8") == "BETA = 10\n"

        # Positive: matching expected_preview_hash approves and applies both files
        ch2 = (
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
        ok_dec = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_id}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch2["nonce"],
                        "expected_binding_hash": preview["binding_hash"],
                        "expected_version": preview["version"],
                        "expected_preview_hash": preview["preview_hash"],
                    }
                ),
            )
        )
        assert ok_dec.status_code == 200
        wait_for(lambda: local_api_env[3].snapshot(local_api_env[1], task)["state"] == "SUCCEEDED")
        assert file_a.read_text(encoding="utf-8") == "ALPHA = 2\n"
        assert file_b.read_text(encoding="utf-8") == "BETA = 20\n"
    finally:
        runtime.close()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="Requires POSIX O_NOFOLLOW")
def test_c5_rejects_approve_on_precondition_drift_binary_or_truncated_diff(
    local_api_env: Any, tmp_path: Path
) -> None:
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ_WRITE")

    # 1. Precondition drift on one file in a multi-file patch blocks APPROVE
    f1 = tmp_path / "f1.txt"
    f2 = tmp_path / "f2.txt"
    f1.write_text("one = 1\n", encoding="utf-8")
    f2.write_text("two = 2\n", encoding="utf-8")
    drift_edits = [
        {"path": "f1.txt", "old_snippet": "one = 1\n", "new_snippet": "one = 11\n"},
        {"path": "f2.txt", "old_snippet": "two = 2\n", "new_snippet": "two = 22\n"},
    ]
    rt_drift = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _StepsModel(
            b,
            [
                ToolCall(
                    "c_drift", "workspace.apply_patch", json.dumps({"edits": drift_edits}).encode()
                ),
                Text("Done"),
            ],
        ),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt_drift)
    t_drift = submit(local_api_env, "Drift test")
    try:
        rt_drift.start(t_drift)
        wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, t_drift)))
        apr_drift = next(e for e in all_events(state, t_drift) if e["kind"] == "WAITING_APPROVAL")[
            "data"
        ]["approval_id"]
        # External edit to f2.txt while awaiting approval
        f2.write_text("two = 999\n", encoding="utf-8")
        prev_drift = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "GET", f"/v1/approvals/{apr_drift}/preview", headers=_headers(local_api_env[7])
                )
            )
            .json()
        )
        assert prev_drift["approvable"] is False
        assert prev_drift["unapprovable_reason"] == "PRECONDITION_DRIFT"
        assert prev_drift["files"][1]["precondition_drift"] is True

        ch_d = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "POST",
                    f"/v1/approvals/{apr_drift}/challenge",
                    headers=_headers(local_api_env[7]),
                    body="{}",
                )
            )
            .json()
        )
        res_d = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_drift}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch_d["nonce"],
                        "expected_binding_hash": prev_drift["binding_hash"],
                        "expected_version": prev_drift["version"],
                    }
                ),
            )
        )
        assert res_d.status_code == 403
        assert f1.read_text(encoding="utf-8") == "one = 1\n"
        assert f2.read_text(encoding="utf-8") == "two = 999\n"
        snap_d = local_api_env[3].snapshot(local_api_env[1], t_drift)
        local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t_drift}/cancel",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"expected_version": snap_d["version"]}),
            )
        )
    finally:
        rt_drift.close()

    # 2. Binary file on disk marks preview binary=True, approvable=False, and blocks APPROVE
    f_bin = tmp_path / "bin.dat"
    f_bin.write_text("text_before\n", encoding="utf-8")
    rt_bin = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _StepsModel(
            b,
            [
                ToolCall(
                    "c_bin",
                    "workspace.apply_patch",
                    json.dumps(
                        {
                            "path": "bin.dat",
                            "old_snippet": "text_before\n",
                            "new_snippet": "text_after\n",
                        }
                    ).encode(),
                ),
                Text("Done"),
            ],
        ),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt_bin)
    t_bin = submit(local_api_env, "Binary preview test")
    try:
        rt_bin.start(t_bin)
        wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, t_bin)))
        apr_bin = next(e for e in all_events(state, t_bin) if e["kind"] == "WAITING_APPROVAL")[
            "data"
        ]["approval_id"]
        f_bin.write_bytes(b"binary\x00content")
        prev_bin = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "GET", f"/v1/approvals/{apr_bin}/preview", headers=_headers(local_api_env[7])
                )
            )
            .json()
        )
        assert prev_bin["approvable"] is False
        assert prev_bin["unapprovable_reason"] == "BINARY_FILE"
        assert prev_bin["files"][0]["binary"] is True

        ch_b = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "POST",
                    f"/v1/approvals/{apr_bin}/challenge",
                    headers=_headers(local_api_env[7]),
                    body="{}",
                )
            )
            .json()
        )
        res_b = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_bin}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch_b["nonce"],
                        "expected_binding_hash": prev_bin["binding_hash"],
                        "expected_version": prev_bin["version"],
                    }
                ),
            )
        )
        assert res_b.status_code == 403
        snap_b = local_api_env[3].snapshot(local_api_env[1], t_bin)
        local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t_bin}/cancel",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"expected_version": snap_b["version"]}),
            )
        )
    finally:
        rt_bin.close()

    # 3. Diff exceeding MAX_PREVIEW_DIFF_BYTES (256 KiB) marks truncated=True and blocks APPROVE
    f_huge = tmp_path / "huge.txt"
    f_huge.write_text("header\n", encoding="utf-8")
    huge_new = "header\n" + ("line_data_" + ("x" * 70) + "\n") * 3600
    assert len(huge_new.encode("utf-8")) > MAX_PREVIEW_DIFF_BYTES
    rt_huge = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[5],
        artifacts=local_api_env[0]._artifacts,
        registry=local_api_env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        model_factory=lambda cfg, b: _StepsModel(
            b,
            [
                ToolCall(
                    "c_huge",
                    "workspace.apply_patch",
                    json.dumps(
                        {
                            "path": "huge.txt",
                            "old_snippet": "header\n",
                            "new_snippet": huge_new,
                        }
                    ).encode(),
                ),
                Text("Done"),
            ],
        ),
        tool=None,
    )
    _attach_client_routes(local_api_env, state, rt_huge)
    t_huge = submit(local_api_env, "Huge diff test")
    try:
        rt_huge.start(t_huge)
        wait_for(lambda: any(e["kind"] == "WAITING_APPROVAL" for e in all_events(state, t_huge)))
        apr_huge = next(e for e in all_events(state, t_huge) if e["kind"] == "WAITING_APPROVAL")[
            "data"
        ]["approval_id"]
        prev_huge = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "GET", f"/v1/approvals/{apr_huge}/preview", headers=_headers(local_api_env[7])
                )
            )
            .json()
        )
        assert prev_huge["approvable"] is False
        assert prev_huge["unapprovable_reason"] == "DIFF_TRUNCATED"
        assert prev_huge["files"][0]["truncated"] is True

        ch_h = (
            local_api_env[0]
            .handle(
                ApiRequest(
                    "POST",
                    f"/v1/approvals/{apr_huge}/challenge",
                    headers=_headers(local_api_env[7]),
                    body="{}",
                )
            )
            .json()
        )
        res_h = local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/approvals/{apr_huge}/decide",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "decision": "APPROVE",
                        "nonce": ch_h["nonce"],
                        "expected_binding_hash": prev_huge["binding_hash"],
                        "expected_version": prev_huge["version"],
                    }
                ),
            )
        )
        assert res_h.status_code == 403
        assert f_huge.read_text(encoding="utf-8") == "header\n"
        snap_h = local_api_env[3].snapshot(local_api_env[1], t_huge)
        local_api_env[0].handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t_huge}/cancel",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"expected_version": snap_h["version"]}),
            )
        )
    finally:
        rt_huge.close()
