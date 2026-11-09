"""R02: approval output boundaries never expose secret argument material."""

import json
import time

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.contracts import canonicalize
from openbot.storage.writer import WriterCommand

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import make_runtime, submit

__all__ = ["local_api_env"]
CANARY = "synthetic-review-sensitive-canary"


@pytest.mark.parametrize(
    "tool,args",
    [
        ("exec.run", {"argv": ["echo", CANARY], "image": CANARY}),
        (
            "browser.act",
            {
                "page_id": "page_test",
                "frame_id": "main",
                "snapshot_revision": 1,
                "final_origin": "https://example.test/" + CANARY,
                "element_index": 1,
                "tag": "input",
                "action_kind": "FILL_INPUT",
                "input_value": CANARY,
                "expected_label": CANARY,
            },
        ),
        (
            "workspace.apply_patch",
            {
                "edits": [
                    {"path": CANARY + ".txt", "old_snippet": CANARY, "new_snippet": CANARY + "new"}
                ]
            },
        ),
    ],
)
@pytest.mark.parametrize("data_class,registered", [("WORKSPACE", True), ("SECRET", False)])
def test_entire_approval_response_scrubs_arguments(
    local_api_env, tmp_path, tool, args, data_class, registered
):
    env = local_api_env
    runtime, state, _ = make_runtime(env, tmp_path, model_tool=False)
    if registered:
        state.redactor.register_secret(CANARY)
    env[0]._client = ClientRoutes(state, runtime)

    def deadline():
        return int(time.monotonic() * 1000) + 5000

    try:
        task = submit(env)
        env[2].submit(
            env[3].command(env[1], task, 0, "RUNNING", "security-running", deadline())
        ).result(5)
        proposed = json.loads(
            env[4].propose(
                env[1],
                task,
                tool,
                canonicalize(
                    args
                    if registered
                    else json.loads(json.dumps(args).replace(CANARY, "public-value"))
                ),
                {"workspace_generation": 1, "files": []},
                "WORKSPACE",
                {"kind": "LOCAL", "resource_ref": "wsp_test1"},
                "security-propose",
                deadline(),
            )
        )
        if data_class == "SECRET":
            # Exercise persisted SECRET rows defensively; proposal API correctly rejects new ones.
            def mark_secret(db):
                for table, identity, updates in [
                    (
                        "operations",
                        "operation_id",
                        {
                            "operation_id": proposed["operation_id"] + "_s",
                            "data_class": "SECRET",
                            "ordinal": 2,
                            "provider_idempotency_key": None,
                            "canonical_args_json": canonicalize(args).decode(),
                        },
                    ),
                    (
                        "approvals",
                        "approval_id",
                        {
                            "approval_id": proposed["approval_id"] + "_s",
                            "nonce_hash": "0" * 64,
                            "operation_id": proposed["operation_id"] + "_s",
                        },
                    ),
                ]:
                    cursor = db.execute(
                        f"SELECT * FROM {table} WHERE {identity}=?", (proposed[identity],)
                    )
                    row = dict(
                        zip([c[0] for c in cursor.description], cursor.fetchone(), strict=True)
                    )
                    row.update(updates)
                    db.execute(
                        f"INSERT INTO {table} ({','.join(row)}) "
                        f"VALUES ({','.join('?' for _ in row)})",
                        tuple(row.values()),
                    )
                return b"{}"

            env[2].submit(
                WriterCommand(
                    "fixture-secret", "secret", "normal", deadline(), mark_secret, lambda db: None
                )
            ).result(5)
            proposed["approval_id"] += "_s"
        for path in ["/v1/client/approvals", f"/v1/approvals/{proposed['approval_id']}/preview"]:
            response = env[0].handle(ApiRequest("GET", path, headers=_headers(env[9])))
            assert response.status_code == 200
            assert CANARY not in json.dumps(response.json())
        preview = env[0]._client.preview(proposed["approval_id"])
        if data_class == "SECRET":
            assert preview["exec_preview"] is None
            assert preview["browser_act_preview"] is None
            assert preview["target_path"] == ""
        assert preview["data_class"] == "SENSITIVE"
    finally:
        runtime.close()
