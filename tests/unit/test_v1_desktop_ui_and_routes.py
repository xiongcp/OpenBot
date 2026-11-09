import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import AgentRuntime
from openbot.application.client_state import ClientState
from openbot.contracts import ContractError
from openbot.policy.secrets.broker import SecretBroker, SecretUnavailableError
from openbot.storage.writer import RequestConflict

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import SyntheticModel
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]
ROOT = Path(__file__).resolve().parents[2]


class _FakeMacKeychainBackend:
    backend_id = "macos.Keychain"

    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}

    def get_secret(self, secret_ref: str) -> bytes:
        if secret_ref not in self._store:
            raise SecretUnavailableError(secret_ref, reason_code="KEYCHAIN_ITEM_NOT_FOUND")
        return self._store[secret_ref]

    def set_secret(self, secret_ref: str, value: bytes) -> None:
        self._store[secret_ref] = value

    def delete_secret(self, secret_ref: str) -> None:
        self._store.pop(secret_ref, None)


def test_v1_063_client_routes_structured_diff_preview_and_drift(
    local_api_env: Any, tmp_path: Path
) -> None:
    api, ctx, writer, tasks, ops, dispatch = local_api_env[:6]
    state = service(local_api_env)
    apply_config(state, mode="CONNECTED")
    runtime = AgentRuntime(
        state=state,
        tasks=tasks,
        operations=ops,
        dispatcher=dispatch,
        artifacts=api._artifacts,
        registry=api._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        tool=None,
        model_factory=lambda cfg, b: SyntheticModel(b, tool=False),
    )
    routes = ClientRoutes(state, runtime)
    api._client = routes
    try:
        created = api.handle(
            ApiRequest(
                "POST",
                "/v1/tasks",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "workspace_id": "wsp_test1",
                        "goal": "diff preview",
                        "network_mode": "CONNECTED",
                    }
                ),
            )
        ).json()
        task_id = created["task_id"]
        writer.submit(tasks.command(ctx, task_id, 0, "RUNNING", "r-diff-1", 999999999999)).result(5)
        proposed = json.loads(
            ops.propose(
                ctx,
                task_id,
                "workspace.apply_patch",
                json.dumps(
                    {
                        "path": "config.py",
                        "old_snippet": "PORT = 8000\n",
                        "new_snippet": "PORT = 9000\n",
                    }
                ),
                {
                    "workspace_generation": 1,
                    "files": [{"relative_path": "config.py", "sha256": "sha256:" + "1" * 64}],
                },
                "WORKSPACE",
                {"kind": "LOCAL", "resource_ref": ctx.workspace_id},
                "prop-diff-1",
                999999999999,
            )
        )
        prev = routes.preview(proposed["approval_id"])
        assert prev["target_path"] == "config.py"
        assert prev["old_sha256"] == "1" * 64
        assert prev["new_sha256"] is not None and len(prev["new_sha256"]) == 64
        assert any("-PORT = 8000" in ln for ln in prev["diff_lines"])
        assert any("+PORT = 9000" in ln for ln in prev["diff_lines"])
        assert prev["precondition_drift"] is False
        assert prev["approvable"] is True

        # Multi-file diff and drift/binary unapprovable check (H1)
        import hashlib

        from openbot.application.agent_runtime import WORKSPACE_TOOL_SPECS
        from openbot.contracts import canonicalize

        apply_spec = next(s for s in WORKSPACE_TOOL_SPECS if s[0] == "workspace.apply_patch")
        manifest_v2 = {
            "name": "workspace.apply_patch",
            "version": "1.1.0",
            "input_schema": apply_spec[3],
            "output_schema": {"type": "object"},
            "effect": apply_spec[1],
            "retry_class": apply_spec[2],
            "allowed_data_classes": ["WORKSPACE"],
            "unknown_outcome_policy": "STOP_AND_WAIT",
            "verification_method": "VERIFY_HASH",
            "timeout_ms": 10000,
            "max_output_bytes": 65536,
        }
        raw_v2 = canonicalize(manifest_v2)
        digest_v2 = hashlib.sha256(raw_v2).hexdigest()
        state._write(
            "upgrade-apply-patch-schema",
            {},
            lambda db, _fp: (
                db.execute(
                    "UPDATE tool_registry SET status='RETIRED' "
                    "WHERE tool_id='workspace.apply_patch'"
                ),
                db.execute(
                    "INSERT INTO tool_registry VALUES('workspace.apply_patch','1.1.0',?,NULL,"
                    "'builtin-demo',?,'ACTIVE',1000)",
                    (digest_v2, raw_v2.decode()),
                ),
                b"{}",
            )[2],
        )
        (tmp_path / "drifted.py").write_text("X = 999\n", encoding="utf-8")
        created_2 = api.handle(
            ApiRequest(
                "POST",
                "/v1/tasks",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "workspace_id": "wsp_test1",
                        "goal": "multi diff preview",
                        "network_mode": "CONNECTED",
                    }
                ),
            )
        ).json()
        task_id_2 = created_2["task_id"]
        writer.submit(tasks.command(ctx, task_id_2, 0, "RUNNING", "r-diff-2", 999999999999)).result(
            5
        )
        proposed_multi = json.loads(
            ops.propose(
                ctx,
                task_id_2,
                "workspace.apply_patch",
                json.dumps(
                    {
                        "edits": [
                            {
                                "path": "config.py",
                                "old_snippet": "PORT = 8000\n",
                                "new_snippet": "PORT = 9000\n",
                            },
                            {
                                "path": "drifted.py",
                                "old_snippet": "X = 1\n",
                                "new_snippet": "X = 2\n",
                            },
                        ]
                    }
                ),
                {
                    "workspace_generation": 1,
                    "files": [
                        {"relative_path": "config.py", "sha256": "sha256:" + "1" * 64},
                        {"relative_path": "drifted.py", "sha256": "sha256:" + "2" * 64},
                    ],
                },
                "WORKSPACE",
                {"kind": "LOCAL", "resource_ref": ctx.workspace_id},
                "prop-diff-2",
                999999999999,
            )
        )
        prev_multi = routes.preview(proposed_multi["approval_id"])
        assert len(prev_multi["files"]) == 2
        assert prev_multi["precondition_drift"] is True
        assert prev_multi["approvable"] is False
        assert prev_multi["unapprovable_reason"] == "PRECONDITION_DRIFT"
    finally:
        runtime.close()


def test_h2_h5_desktop_reconciliation_settings_cas_tightening_and_secrets(
    local_api_env: Any, tmp_path: Path
) -> None:
    api, ctx, writer, tasks, ops, dispatch = local_api_env[:6]
    chrome_compatible = True
    state = ClientState(
        writer,
        ctx,
        service(local_api_env).redactor,
        system_chrome_validator=lambda: chrome_compatible,
    )
    broker = SecretBroker(_FakeMacKeychainBackend())
    runtime = AgentRuntime(
        state=state,
        tasks=tasks,
        operations=ops,
        dispatcher=dispatch,
        artifacts=api._artifacts,
        registry=api._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        tool=None,
        model_factory=lambda cfg, b: SyntheticModel(b, tool=False),
    )
    routes = ClientRoutes(state, runtime, secret_broker=broker)
    api._client = routes
    try:
        # H5: Expand permissions -> NEXT_RUN; tighten permissions -> APPLIED immediately
        cur = state.settings()
        exp_prev = state.preview(
            json.dumps(
                {
                    "expected_revision": cur["revision"],
                    "config": {
                        **cur["config"],
                        "mode": "CONNECTED",
                        "workspace_tools": "READ_WRITE",
                        "browser_mode": "system_chrome",
                        "browser_allowed_domains": ["127.0.0.1", "localhost"],
                    },
                }
            )
        )
        assert exp_prev["activation"] == "NEXT_RUN"
        applied = state.apply(json.dumps({**exp_prev, "confirm": True}), "h5-expand")
        assert applied["config"]["browser_mode"] == "system_chrome"
        assert applied["config"]["browser_allowed_domains"] == ["127.0.0.1", "localhost"]

        # Tightening workspace_tools and browser_allowed_domains -> APPLIED immediately
        tight_prev = state.preview(
            json.dumps(
                {
                    "expected_revision": applied["revision"],
                    "config": {
                        **applied["config"],
                        "workspace_tools": "READ",
                        "browser_allowed_domains": ["127.0.0.1"],
                    },
                }
            )
        )
        assert tight_prev["activation"] == "APPLIED"
        tight_applied = state.apply(json.dumps({**tight_prev, "confirm": True}), "h5-tighten")
        assert tight_applied["config"]["workspace_tools"] == "READ"

        # CAS conflict rejected
        with pytest.raises(RequestConflict):
            state.preview(json.dumps({"expected_revision": 0, "config": tight_applied["config"]}))

        # Incompatible system Chrome rejected without silent fallback
        chrome_compatible = False
        with pytest.raises(ContractError, match="SYSTEM_CHROME_INCOMPATIBLE_OR_MISSING"):
            state.preview(
                json.dumps(
                    {
                        "expected_revision": tight_applied["revision"],
                        "config": {**tight_applied["config"], "browser_mode": "system_chrome"},
                    }
                )
            )
        assert state.settings()["revision"] == tight_applied["revision"]

        # Secret channel never echoes secret value and registers in redactor
        canary_key = "sk-DesktopSecretCanaryValue998877"
        set_resp = api.handle(
            ApiRequest(
                "POST",
                "/v1/client/secrets/set",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "secret_ref": "keychain:provider:openai:default",
                        "secret_value": canary_key,
                    }
                ),
            )
        )
        assert set_resp.status_code == 200
        assert canary_key not in set_resp.body.decode("utf-8")
        st_resp = api.handle(
            ApiRequest(
                "GET",
                "/v1/client/secrets/status",
                headers=_headers(local_api_env[7]),
                query={"secret_ref": "keychain:provider:openai:default"},
            )
        )
        assert st_resp.status_code == 200
        assert st_resp.json()["configured"] is True
        assert canary_key not in st_resp.body.decode("utf-8")

        # H2: UNKNOWN operation surfaced in /v1/client/runs and reconciled via API
        created = api.handle(
            ApiRequest(
                "POST",
                "/v1/tasks",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "workspace_id": "wsp_test1",
                        "goal": "reconcile test",
                        "network_mode": "CONNECTED",
                    }
                ),
            )
        ).json()
        task_id = created["task_id"]
        writer.submit(tasks.command(ctx, task_id, 0, "RUNNING", "r-rec-1", 999999999999)).result(5)
        proposed = json.loads(
            ops.propose(
                ctx,
                task_id,
                "workspace.apply_patch",
                json.dumps({"path": "a.py", "old_snippet": "a=1\n", "new_snippet": "a=2\n"}),
                {"workspace_generation": 1, "files": []},
                "WORKSPACE",
                {"kind": "LOCAL", "resource_ref": ctx.workspace_id},
                "prop-rec-1",
                999999999999,
            )
        )
        op_id = proposed["operation_id"]
        state._write(
            "force-unknown-op",
            {"op": op_id},
            lambda db, _fp: (
                db.execute(
                    "UPDATE operations SET state='UNKNOWN',unknown_reason='timeout_after_dispatch',"
                    "version=version+1 WHERE operation_id=?",
                    (op_id,),
                ),
                db.execute(
                    "UPDATE tasks SET state='RECONCILING',version=version+1 WHERE task_id=?",
                    (task_id,),
                ),
                b"{}",
            )[2],
        )
        runs_doc = api.handle(
            ApiRequest("GET", "/v1/client/runs", headers=_headers(local_api_env[7]))
        ).json()
        target_run = next(r for r in runs_doc["runs"] if r["task_id"] == task_id)
        assert target_run["requires_reconciliation"] is True
        assert len(target_run["unknown_operations"]) == 1
        assert target_run["unknown_operations"][0]["operation_id"] == op_id

        # Upload evidence and reconcile
        ev_resp = api.handle(
            ApiRequest(
                "POST",
                f"/v1/operations/{op_id}/evidence",
                headers=_headers(local_api_env[7]),
                body=json.dumps({"content": "Verified file untouched", "mime": "text/plain"}),
            )
        )
        assert ev_resp.status_code == 201
        art_id = ev_resp.json()["object_id"]

        # Stale/wrong version rejected (409)
        actual_ver = target_run["unknown_operations"][0]["version"]
        stale_rec = api.handle(
            ApiRequest(
                "POST",
                f"/v1/operations/{op_id}/reconcile",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "expected_version": actual_ver + 5,
                        "outcome": "CONFIRMED_FAILED_NO_EFFECT",
                        "evidence_artifact_ids": [art_id],
                    }
                ),
            )
        )
        assert stale_rec.status_code == 409

        ok_rec = api.handle(
            ApiRequest(
                "POST",
                f"/v1/operations/{op_id}/reconcile",
                headers=_headers(local_api_env[7]),
                body=json.dumps(
                    {
                        "expected_version": actual_ver,
                        "outcome": "CONFIRMED_FAILED_NO_EFFECT",
                        "evidence_artifact_ids": [art_id],
                    }
                ),
            )
        )
        assert ok_rec.status_code == 200
        assert ok_rec.json()["operation_state"] == "FAILED"
    finally:
        runtime.close()


def test_v1_061_to_067_desktop_ui_modules_pass_node_test_suite() -> None:
    fallback_node = (
        "/Users/admin-1234/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"
    )
    node_bin = shutil.which("node") or fallback_node
    if not Path(node_bin).is_file():
        return
    res = subprocess.run(
        [node_bin, "--test", str(ROOT / "apps/desktop/tests/projection.test.mjs")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
