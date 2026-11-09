import json

from openbot.adapters.local_api.server import ApiRequest

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env

__all__ = ["local_api_env"]


def test_b4_internal_claim_dispatch_recover_routes_and_executor_identity_blocked_for_all_scopes(
    local_api_env,
):
    api, context, writer, tasks, ops, dispatcher, _, owner_token, gw_token, ro_token = local_api_env

    # Create a real task and operation so the operation_id exists in the ledger
    r_task = api.handle(
        ApiRequest(
            "POST",
            "/v1/tasks",
            headers=_headers(owner_token, **{"Idempotency-Key": "b4-idem-task-1"}),
            body=json.dumps(
                {"workspace_id": "wsp_test1", "goal": "b4-test", "network_mode": "OFFLINE"}
            ),
        )
    )
    assert r_task.status_code == 201
    task_id = r_task.json()["task_id"]

    writer.submit(tasks.command(context, task_id, 0, "RUNNING", "b4-run-1", 999999999999)).result(5)
    proposed = json.loads(
        ops.propose(
            context,
            task_id,
            "gui.click",
            '{"arg":"btn"}',
            {"workspace_generation": 1, "files": []},
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": context.workspace_id},
            "b4-prop-1",
            999999999999,
        )
    )
    op_id, apr_id = proposed["operation_id"], proposed["approval_id"]
    nonce = api.handle(
        ApiRequest("POST", f"/v1/approvals/{apr_id}/challenge", headers=_headers(owner_token))
    ).json()["nonce"]
    dec = api.handle(
        ApiRequest(
            "POST",
            f"/v1/approvals/{apr_id}/decide",
            headers=_headers(owner_token, **{"Idempotency-Key": "b4-apr-1"}),
            body=json.dumps(
                {
                    "expected_version": 1,
                    "expected_binding_hash": proposed["binding_hash"],
                    "decision": "APPROVE",
                    "nonce": nonce,
                }
            ),
        )
    )
    assert dec.status_code == 200
    assert dec.json()["operation_state"] == "READY"
    writer.submit(tasks.command(context, task_id, 3, "RUNNING", "b4-run-2", 999999999999)).result(5)

    # 1. All scopes (owner_cli, webview_readonly, feishu_gateway) and forged bodies/debug headers
    # are rejected with 403 when attempting to call internal claim/dispatch/recover-epoch routes.
    for token in (owner_token, ro_token, gw_token):
        for path, payload in (
            (
                f"/v1/operations/{op_id}/claim",
                {"executor_id": "forged_exec", "runtime_epoch": "ep_1", "fencing_token": 99},
            ),
            (f"/v1/operations/{op_id}/claim", {}),
            (
                f"/v1/operations/{op_id}/dispatch",
                {"attempt_id": "att_forged", "executor_id": "forged_exec", "runtime_epoch": "ep_1"},
            ),
            ("/v1/runtime/recover-epoch", {"new_epoch": "ep_2"}),
            (
                "/v1/runtime/recover-epoch",
                {"new_epoch": "ep_2", "old_epoch_isolated": True, "fencing_proof": "forged"},
            ),
        ):
            resp = api.handle(
                ApiRequest(
                    "POST",
                    path,
                    headers=_headers(
                        token,
                        **{
                            "X-OpenBot-Debug-Internal": "1",
                            "X-OpenBot-Executor": "forged_exec",
                        },
                    ),
                    body=json.dumps(payload),
                )
            )
            assert resp.status_code == 403, f"Expected 403 on {path}, got {resp.status_code}"
            if token == owner_token:
                assert resp.json()["code"] in {
                    "INTERNAL_CONTROL_SURFACE_FORBIDDEN",
                    "CLIENT_ISOLATION_ASSERTION_FORBIDDEN",
                }
            else:
                assert resp.json()["code"] in {
                    "INTERNAL_CONTROL_SURFACE_FORBIDDEN",
                    "CLIENT_ISOLATION_ASSERTION_FORBIDDEN",
                    "READONLY_SCOPE_FORBIDDEN",
                    "GATEWAY_SCOPE_FORBIDDEN",
                }

    # Verify operation remained READY and approval remained APPROVED (no external claim happened)
    snap = api.handle(
        ApiRequest("GET", f"/v1/operations/{op_id}", headers=_headers(owner_token))
    ).json()
    assert snap["state"] == "READY"
