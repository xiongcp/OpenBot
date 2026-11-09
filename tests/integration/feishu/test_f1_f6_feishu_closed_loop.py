"""Comprehensive integration tests for Feishu closed loop (F1–F6)."""

import json
import time
from pathlib import Path

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.approval_use_case import RemoteApprovalUseCase
from openbot.application.feishu_ingress import FeishuIngress
from openbot.application.outbox import OutboxEnvelope, OutboxService
from openbot.contracts import canonicalize
from openbot.observability.redaction import RedactionPipeline
from openbot.policy.pairing import PairingService
from openbot.storage.outbox import OutboxStore
from openbot_feishu.approval_callback import FeishuApprovalCallbackHandler
from openbot_feishu.dead_letter import DeadLetterInspectorService
from openbot_feishu.health import ExternalGatewaySupervisor, GatewayStageDeadlines
from openbot_feishu.inbound import FeishuInboundAdapter, FeishuInboundConfig
from openbot_feishu.outbound import (
    FeishuOutboundGatewayAdapter,
    FeishuTaskEventProjector,
    FeishuTransportRequest,
    FeishuTransportResponse,
)

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import make_runtime, wait_for
from tests.integration.test_client_state import apply_config

__all__ = ["local_api_env"]


def _deadline() -> int:
    return int(time.monotonic() * 1000) + 10_000


def test_f1_f2_outbox_worker_idempotency_and_unknown_disconnect(local_api_env) -> None:
    _, context, writer, _, _, _, _, _, _, _ = local_api_env
    store = OutboxStore(writer)
    outbox = OutboxService(writer, store)

    calls: list[FeishuTransportRequest] = []
    mode = "RATE_LIMIT_ONCE"

    def _transport(req: FeishuTransportRequest) -> FeishuTransportResponse:
        calls.append(req)
        if mode == "RATE_LIMIT_ONCE" and len(calls) == 1:
            return FeishuTransportResponse(code=429, retry_after_ms=0, error_code="RATE_LIMITED")
        if mode == "DISCONNECT_AFTER_SEND":
            return FeishuTransportResponse(
                code=0,
                disconnected_after_send=True,
                error_code="SOCKET_EOF_AFTER_WRITE",
            )
        return FeishuTransportResponse(code=0, message_id=f"om_delivered_{len(calls)}")

    redactor = RedactionPipeline(registered_secrets=("sk-canary-f2-secret",))
    gateway = FeishuOutboundGatewayAdapter(transport=_transport, redactor=redactor)
    assert gateway.sdk_max_retries == 0

    # 1. Enqueue PROVIDER_IDEMPOTENT message; first attempt hits 429, second succeeds with SAME uuid
    enq1 = json.loads(
        writer.submit(
            outbox.enqueue(
                context,
                target_key="feishu:oc_chat_1",
                target={"channel": "feishu", "chat_id": "oc_chat_1", "open_id": "ou_1"},
                semantic_key="msg:1",
                payload={"text": "Result with sk-canary-f2-secret redacted"},
                delivery_class="PROVIDER_IDEMPOTENT",
                provider_idempotency_key="feishu_idem_fixed_1",
                request_id="f2-enq-1",
                deadline_monotonic_ms=_deadline(),
            )
        ).result(5)
    )
    r1 = outbox.dispatch_next(
        context,
        runtime_epoch="ep_1",
        gateway=gateway,
        target_key="feishu:oc_chat_1",
        base_backoff_ms=0,
        request_id="f2-disp-1",
        deadline_monotonic_ms=_deadline(),
    )
    assert r1 is not None and r1["state"] == "PENDING"
    r2 = outbox.dispatch_next(
        context,
        runtime_epoch="ep_1",
        gateway=gateway,
        target_key="feishu:oc_chat_1",
        base_backoff_ms=0,
        request_id="f2-disp-2",
        deadline_monotonic_ms=_deadline(),
    )
    assert r2 is not None and r2["state"] == "SENT"
    assert r2["exact_once_guaranteed"] is True
    assert len(calls) == 2
    assert calls[0].uuid == "feishu_idem_fixed_1"
    assert calls[1].uuid == "feishu_idem_fixed_1"
    assert "sk-canary-f2-secret" not in calls[0].content_json
    assert "sk-canary-f2-secret" not in calls[1].content_json

    # Rotating provider_idempotency_key on the same (target_key, semantic_key, revision) is rejected
    forged_env = OutboxEnvelope(
        outbox_id=enq1["outbox_id"],
        task_id=None,
        target_key="feishu:oc_chat_1",
        target={"channel": "feishu", "chat_id": "oc_chat_1"},
        semantic_key="msg:1",
        revision=1,
        payload={"text": "rotated key"},
        payload_ref=None,
        delivery_class="PROVIDER_IDEMPOTENT",
        provider_idempotency_key="feishu_idem_rotated_2",
        attempt_count=3,
        deadline_ms=None,
    )
    rot_res = gateway.send(forged_env)
    assert rot_res.status == "PERMANENT_ERROR"
    assert rot_res.error_code == "IDEMPOTENCY_KEY_ROTATION_FORBIDDEN"

    # 2. Transport disconnect after send transitions record to UNKNOWN and blocks blind resend
    mode = "DISCONNECT_AFTER_SEND"
    enq2 = json.loads(
        writer.submit(
            outbox.enqueue(
                context,
                target_key="feishu:oc_chat_2",
                target={"channel": "feishu", "chat_id": "oc_chat_2", "open_id": "ou_1"},
                semantic_key="msg:2",
                payload={"text": "Uncertain delivery"},
                delivery_class="PROVIDER_IDEMPOTENT",
                provider_idempotency_key="feishu_idem_fixed_2",
                request_id="f2-enq-2",
                deadline_monotonic_ms=_deadline(),
            )
        ).result(5)
    )
    r_unk = outbox.dispatch_next(
        context,
        runtime_epoch="ep_1",
        gateway=gateway,
        target_key="feishu:oc_chat_2",
        base_backoff_ms=0,
        request_id="f2-disp-unk",
        deadline_monotonic_ms=_deadline(),
    )
    assert r_unk is not None and r_unk["state"] == "UNKNOWN"
    count_after_unk = len(calls)

    # Enqueueing a newer revision on the same semantic_key is blocked while UNKNOWN is unresolved
    writer.submit(
        outbox.enqueue(
            context,
            target_key="feishu:oc_chat_2",
            target={"channel": "feishu", "chat_id": "oc_chat_2", "open_id": "ou_1"},
            semantic_key="msg:2",
            payload={"text": "Followup"},
            delivery_class="PROVIDER_IDEMPOTENT",
            provider_idempotency_key="feishu_idem_fixed_3",
            request_id="f2-enq-3",
            deadline_monotonic_ms=_deadline(),
        )
    ).result(5)
    blocked = outbox.dispatch_next(
        context,
        runtime_epoch="ep_1",
        gateway=gateway,
        target_key="feishu:oc_chat_2",
        base_backoff_ms=0,
        request_id="f2-disp-blocked",
        deadline_monotonic_ms=_deadline(),
    )
    assert blocked is None
    assert len(calls) == count_after_unk
    assert store.get(context, enq2["outbox_id"]).state == "UNKNOWN"


def test_f3_task_result_card_projection_dedup_and_redaction(local_api_env) -> None:
    api, context, writer, tasks, ops, dispatcher, recovery, _, _, _ = local_api_env
    store = OutboxStore(writer)
    outbox = OutboxService(writer, store)
    canary = "sk-feishu-canary-secret-999"
    redactor = RedactionPipeline(registered_secrets=(canary,))
    projector = FeishuTaskEventProjector(writer=writer, outbox=outbox, redactor=redactor)

    sent_requests: list[FeishuTransportRequest] = []
    gateway = FeishuOutboundGatewayAdapter(
        transport=lambda req: (
            sent_requests.append(req) or FeishuTransportResponse(code=0, message_id="om_proj_1")
        ),
        redactor=redactor,
    )

    task_id = json.loads(
        api._inbox.submit(
            context,
            "f3-t1",
            json.dumps(
                {
                    "workspace_id": "wsp_test1",
                    "goal": f"Analyze {canary}",
                    "network_mode": "OFFLINE",
                }
            ),
            _deadline(),
        ).result(5)
    )["task_id"]
    writer.submit(tasks.command(context, task_id, 0, "RUNNING", "f3-r1", _deadline())).result(5)

    # 1. Propose operation containing secret canary -> redacts canary
    proposed = json.loads(
        ops.propose(
            context,
            task_id,
            "gui.click",
            json.dumps({"arg": f"btn_{canary}"}),
            {"workspace_generation": 1, "files": []},
            "WORKSPACE",
            {"kind": "LOCAL", "resource_ref": "wsp_test1"},
            "f3-p1",
            _deadline(),
        )
    )
    apr_id = proposed["approval_id"]
    proj_apr = projector.project_approval_card(
        context,
        approval_id=apr_id,
        target_chat_id="oc_f3",
        target_open_id="ou_f3",
        nonce="n_f3",
        deadline_monotonic_ms=_deadline(),
    )
    assert proj_apr["mode"] == "REMOTE_INTERACTIVE"
    # Projecting same approval card a second time is deduplicated
    proj_apr_dup = projector.project_approval_card(
        context,
        approval_id=apr_id,
        target_chat_id="oc_f3",
        target_open_id="ou_f3",
        nonce="n_f3",
        deadline_monotonic_ms=_deadline(),
    )
    assert proj_apr_dup["status"] == "ALREADY_PROJECTED"

    outbox.dispatch_next(
        context,
        runtime_epoch="ep_1",
        gateway=gateway,
        target_key="feishu:oc_f3",
        request_id="f3-d1",
        deadline_monotonic_ms=_deadline(),
    )
    assert len(sent_requests) == 1
    assert canary not in sent_requests[0].content_json

    # 2. Transition operation to UNKNOWN -> projected state shows RECONCILIATION_REQUIRED (UNKNOWN)
    nonce = api._challenges.get(apr_id).decode("utf-8")
    api._approvals.decide(
        context,
        apr_id,
        json.dumps(
            {
                "expected_version": 1,
                "expected_binding_hash": proposed["binding_hash"],
                "decision": "APPROVE",
                "nonce": nonce,
            }
        ),
        "f3-dec-1",
        _deadline(),
    )
    writer.submit(tasks.command(context, task_id, 3, "RUNNING", "f3-r2", _deadline())).result(5)
    from openbot.application.resources import ResourceRequest

    claimed = json.loads(
        writer.submit(
            dispatcher.claim(
                context,
                proposed["operation_id"],
                "ep_1",
                "exec_1",
                [ResourceRequest("WORKSPACE", "wsp_test1", expected_generation=1)],
                30_000,
                "f3-clm-1",
                _deadline(),
            )
        ).result(5)
    )
    writer.submit(
        dispatcher.begin_dispatch(
            context,
            proposed["operation_id"],
            claimed["attempt_id"],
            "ep_1",
            "exec_1",
            "f3-bd-1",
            _deadline(),
        )
    ).result(5)
    writer.submit(
        recovery.recover_epoch(
            context,
            "ep_2",
            "boot_2",
            "sup_2",
            old_epoch_isolated=True,
            request_id="f3-rec-ep2",
            deadline_monotonic_ms=_deadline(),
        )
    ).result(5)

    proj_unk = projector.project_task_state(
        context,
        task_id=task_id,
        target_chat_id="oc_f3",
        target_open_id="ou_f3",
        summary=f"Operation interrupted with {canary}",
        now_ms=5000,
        deadline_monotonic_ms=_deadline(),
    )
    assert proj_unk is not None
    outbox.dispatch_next(
        context,
        runtime_epoch="ep_2",
        gateway=gateway,
        target_key="feishu:oc_f3",
        request_id="f3-d2",
        deadline_monotonic_ms=_deadline(),
    )
    assert len(sent_requests) == 2
    assert "RECONCILIATION_REQUIRED (UNKNOWN)" in sent_requests[1].content_json
    assert canary not in sent_requests[1].content_json


def test_f4_f5_f6_remote_callback_guards_cancellation_and_scoped_routes(
    local_api_env, tmp_path: Path
) -> None:
    api, context, writer, tasks, ops, _, _, owner_token, gw_token, ro_token = local_api_env
    runtime, state, _ = make_runtime(local_api_env, tmp_path, model_tool=True)
    try:
        apply_config(state, feishu_enabled=True)
        ingress = FeishuIngress(state, api._inbox, runtime)
        ingress.configure("cli_f4_app", "f4-cfg")
        client_routes = ClientRoutes(state, runtime, ingress)
        api._client = client_routes

        # 1. F6: Scope enforcement on /v1/feishu/* vs /v1/client/feishu*
        assert (
            api.handle(
                ApiRequest(
                    "POST",
                    "/v1/client/feishu/configure",
                    headers=_headers(gw_token),
                    body=json.dumps({"app_id": "cli_evil"}),
                )
            ).status_code
            == 403
        )
        assert (
            api.handle(
                ApiRequest(
                    "POST",
                    "/v1/feishu/events",
                    headers=_headers(owner_token),
                    body=b"{}",
                )
            ).status_code
            == 403
        )
        assert (
            api.handle(
                ApiRequest(
                    "POST",
                    "/v1/feishu/callbacks",
                    headers=_headers(ro_token),
                    body=b"{}",
                )
            ).status_code
            == 403
        )

        # 2. F6: Unconfirmed candidate cannot create task or invoke callback
        unpaired_ev = {
            "event_id": "ev_f6_pair",
            "tenant_key": "ten_f4",
            "app_id": "cli_f4_app",
            "open_id": "ou_f4_owner",
            "chat_id": "oc_f4_chat",
            "text": "hello",
        }
        r_cand = api.handle(
            ApiRequest(
                "POST",
                "/v1/feishu/events",
                headers=_headers(gw_token),
                body=canonicalize(unpaired_ev),
            )
        )
        assert r_cand.status_code == 201
        cand_doc = r_cand.json()
        assert cand_doc["status"] == "PENDING_LOCAL_CONFIRMATION"

        # Confirm candidate via owner_cli token
        r_conf = api.handle(
            ApiRequest(
                "POST",
                "/v1/client/feishu/confirm",
                headers=_headers(owner_token),
                body=canonicalize({"candidate_id": cand_doc["candidate_id"], "confirm": True}),
            )
        )
        assert r_conf.status_code == 200
        assert r_conf.json()["status"] == "ACTIVE_OWNER"

        # 3. F4: Create task via paired Feishu event -> waits for approval on note.txt patch
        ev_run = {**unpaired_ev, "event_id": "ev_f4_run_1", "text": "patch note.txt via feishu"}
        r_task = api.handle(
            ApiRequest(
                "POST",
                "/v1/feishu/events",
                headers=_headers(gw_token),
                body=canonicalize(ev_run),
            )
        )
        assert r_task.status_code == 201
        task_id = r_task.json()["task_id"]
        wait_for(lambda: tasks.snapshot(context, task_id)["state"] == "WAITING_APPROVAL")

        approvals_list = client_routes.handle(
            method="GET",
            path="/v1/client/approvals",
            body=b"",
            query={},
            scope="owner_cli",
            principal_id=context.principal_id,
            request_id="req-aprs",
            min_retained_seq=1,
        )
        assert approvals_list is not None
        apr_preview = approvals_list[1]["approvals"][0]
        apr_id = apr_preview["approval_id"]
        binding_hash = apr_preview["binding_hash"]
        nonce = api._challenges.get(apr_id).decode("utf-8")

        # 3a. Callback from wrong chat_id or unpaired open_id is rejected
        for bad_field in ({"open_id": "ou_stranger"}, {"chat_id": "oc_other_chat"}):
            bad_cb = {
                "event_id": "cb_bad_id",
                "tenant_key": "ten_f4",
                "app_id": "cli_f4_app",
                "open_id": "ou_f4_owner",
                "chat_id": "oc_f4_chat",
                "approval_id": apr_id,
                "expected_version": 1,
                "expected_binding_hash": binding_hash,
                "decision": "APPROVE",
                "nonce": nonce,
                **bad_field,
            }
            resp_bad = api.handle(
                ApiRequest(
                    "POST",
                    "/v1/feishu/callbacks",
                    headers=_headers(gw_token),
                    body=canonicalize(bad_cb),
                )
            )
            assert resp_bad.status_code == 403

        # 3b. Precondition drift on target file rejects remote callback!
        demo_path = runtime.workspace / "demo.txt"
        orig_bytes = demo_path.read_bytes()
        demo_path.write_text("concurrent drift!\n", encoding="utf-8")
        drift_cb = {
            "event_id": "cb_drift_1",
            "tenant_key": "ten_f4",
            "app_id": "cli_f4_app",
            "open_id": "ou_f4_owner",
            "chat_id": "oc_f4_chat",
            "approval_id": apr_id,
            "expected_version": 1,
            "expected_binding_hash": binding_hash,
            "decision": "APPROVE",
            "nonce": nonce,
        }
        resp_drift = api.handle(
            ApiRequest(
                "POST",
                "/v1/feishu/callbacks",
                headers=_headers(gw_token),
                body=canonicalize(drift_cb),
            )
        )
        assert resp_drift.status_code == 403
        assert "FEISHU_PRECONDITION_DRIFT" in resp_drift.json().get("message", "")

        # Restore original file content and approve via valid remote callback -> SUCCEEDS!
        demo_path.write_bytes(orig_bytes)
        valid_cb = {**drift_cb, "event_id": "cb_valid_1"}
        resp_ok = api.handle(
            ApiRequest(
                "POST",
                "/v1/feishu/callbacks",
                headers=_headers(gw_token),
                body=canonicalize(valid_cb),
            )
        )
        assert resp_ok.status_code == 200
        assert resp_ok.json()["operation_state"] == "READY"
        wait_for(lambda: tasks.snapshot(context, task_id)["state"] == "SUCCEEDED")
        assert runtime.tool.calls == 1

        # Replaying the consumed callback is rejected (409) and does not re-dispatch
        resp_replay = api.handle(
            ApiRequest(
                "POST",
                "/v1/feishu/callbacks",
                headers=_headers(gw_token),
                body=canonicalize({**valid_cb, "event_id": "cb_replay_2"}),
            )
        )
        assert resp_replay.status_code in {403, 409}
        assert runtime.tool.calls == 1

        # 4. F4: SENSITIVE and truncated previews are rejected (REQUIRE_LOCAL_APPROVAL)
        pairing = PairingService(writer)
        assert pairing.is_active_owner("ou_f4_owner") is True
        use_case = RemoteApprovalUseCase(
            default_context=context,
            writer=writer,
            pairing=pairing,
            approvals=api._approvals,
            tasks=tasks,
            preview_provider=client_routes.preview,
        )
        cb_handler = FeishuApprovalCallbackHandler(
            expected_tenant_key="ten_f4",
            expected_app_id="cli_f4_app",
            expected_chat_id="oc_f4_chat",
            use_case=use_case,
        )

        t_sens = json.loads(
            api._inbox.submit(
                context,
                "f4-t-sens",
                json.dumps(
                    {"workspace_id": "wsp_test1", "goal": "sens", "network_mode": "OFFLINE"}
                ),
                _deadline(),
            ).result(5)
        )["task_id"]
        writer.submit(tasks.command(context, t_sens, 0, "RUNNING", "f4-rs", _deadline())).result(5)
        prop_sens = json.loads(
            ops.propose(
                context,
                t_sens,
                "gui.click",
                '{"arg":"Bearer secret_token_value_123456"}',
                {"workspace_generation": 1, "files": []},
                "WORKSPACE",
                {"kind": "LOCAL", "resource_ref": "wsp_test1"},
                "f4-ps",
                _deadline(),
            )
        )
        apr_sens = prop_sens["approval_id"]
        nonce_sens = api._challenges.get(apr_sens).decode("utf-8")
        res_sens = cb_handler.handle_callback(
            {
                "header": {"event_id": "cb_s1", "tenant_key": "ten_f4", "app_id": "cli_f4_app"},
                "event": {
                    "operator": {"open_id": "ou_f4_owner"},
                    "context": {"open_chat_id": "oc_f4_chat"},
                    "action": {
                        "value": {
                            "approval_id": apr_sens,
                            "expected_version": 1,
                            "expected_binding_hash": prop_sens["binding_hash"],
                            "decision": "APPROVE",
                            "nonce": nonce_sens,
                        }
                    },
                },
            }
        )
        assert res_sens.approved is False
        assert res_sens.status_code == "REQUIRE_LOCAL_APPROVAL"

        # Truncated preview (> 4096 bytes) also forces REQUIRE_LOCAL_APPROVAL
        t_trunc = json.loads(
            api._inbox.submit(
                context,
                "f4-t-trunc",
                json.dumps(
                    {"workspace_id": "wsp_test1", "goal": "trunc", "network_mode": "OFFLINE"}
                ),
                _deadline(),
            ).result(5)
        )["task_id"]
        writer.submit(tasks.command(context, t_trunc, 0, "RUNNING", "f4-rs2", _deadline())).result(
            5
        )
        huge_arg = "x" * 5000
        prop_trunc = json.loads(
            ops.propose(
                context,
                t_trunc,
                "gui.click",
                json.dumps({"arg": huge_arg}),
                {"workspace_generation": 1, "files": []},
                "WORKSPACE",
                {"kind": "LOCAL", "resource_ref": "wsp_test1"},
                "f4-pt",
                _deadline(),
            )
        )
        apr_trunc = prop_trunc["approval_id"]
        nonce_trunc = api._challenges.get(apr_trunc).decode("utf-8")
        res_trunc = cb_handler.handle_callback(
            {
                "header": {"event_id": "cb_t1", "tenant_key": "ten_f4", "app_id": "cli_f4_app"},
                "event": {
                    "operator": {"open_id": "ou_f4_owner"},
                    "context": {"open_chat_id": "oc_f4_chat"},
                    "action": {
                        "value": {
                            "approval_id": apr_trunc,
                            "expected_version": 1,
                            "expected_binding_hash": prop_trunc["binding_hash"],
                            "decision": "APPROVE",
                            "nonce": nonce_trunc,
                        }
                    },
                },
            }
        )
        assert res_trunc.approved is False
        assert res_trunc.status_code == "REQUIRE_LOCAL_APPROVAL"

        # 5. F5: Cancellation stops new dispatches (0 new dispatches) and never claims rollback
        t_ver = tasks.snapshot(context, t_sens)["version"]
        api.handle(
            ApiRequest(
                "POST",
                f"/v1/tasks/{t_sens}/cancel",
                headers=_headers(owner_token),
                body=json.dumps({"expected_version": t_ver}),
            )
        )
        assert tasks.snapshot(context, t_sens)["state"] == "CANCELLED"
        assert runtime.tool.calls == 1  # Still 1 (zero new dispatches after cancel)

        store = OutboxStore(writer)
        outbox = OutboxService(writer, store)
        projector = FeishuTaskEventProjector(writer=writer, outbox=outbox)
        proj_can = projector.project_task_state(
            context,
            task_id=t_sens,
            target_chat_id="oc_f4_chat",
            target_open_id="ou_f4_owner",
            now_ms=9000,
            deadline_monotonic_ms=_deadline(),
        )
        assert proj_can is not None
        rec_can = store.get(context, proj_can["outbox_id"])
        assert rec_can.payload["cancelled_new_dispatches"] is True
        assert rec_can.payload["claims_external_effects_rolled_back"] is False

        # 6. F5: Group chat is rejected unless explicitly scoped in allowed_group_chat_ids
        class _DummyClient:
            def post_task(self, idempotency_key: str, body: dict[str, object]):
                from openbot.adapters.local_api.server import ApiResponse

                return ApiResponse(201, b'{"task_id":"tsk_grp_ok"}')

        inbound_scoped = FeishuInboundAdapter(
            config=FeishuInboundConfig(
                tenant_key="ten_f4",
                app_id="cli_f4_app",
                workspace_id="wsp_test1",
                allow_group_chat=True,
                allowed_group_chat_ids=frozenset({"oc_allowed_grp"}),
            ),
            pairing=pairing,
            api_client=_DummyClient(),
        )
        grp_event_blocked = {
            "header": {"event_id": "eg_1", "tenant_key": "ten_f4", "app_id": "cli_f4_app"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_f4_owner"}},
                "message": {
                    "message_id": "om_g1",
                    "chat_id": "oc_unlisted_grp",
                    "chat_type": "group",
                    "content": '{"text":"hi"}',
                },
            },
        }
        assert (
            inbound_scoped.handle_ws_event(grp_event_blocked).rejection_code
            == "GROUP_CHAT_DISABLED"
        )
        grp_event_allowed = {
            **grp_event_blocked,
            "header": {**grp_event_blocked["header"], "event_id": "eg_2"},
            "event": {
                **grp_event_blocked["event"],
                "message": {**grp_event_blocked["event"]["message"], "chat_id": "oc_allowed_grp"},
            },
        }
        assert inbound_scoped.handle_ws_event(grp_event_allowed).task_id == "tsk_grp_ok"

        # 7. F6: Heartbeat timeout & DeadLetterInspectorService
        ingress.heartbeat(json.dumps({"stage": "CONNECTED", "task_ids": [task_id]}))
        assert ingress.snapshot()["stage"] == "CONNECTED"
        ingress._health["at"] = time.monotonic() - 15.0
        assert ingress.snapshot()["stage"] == "NOT_CONNECTED"

        sup = ExternalGatewaySupervisor(deadlines=GatewayStageDeadlines(heartbeat_timeout_ms=5000))
        sup.spawn_consumer(consumer_id="c1", pid=101, now_ms=1000)
        with pytest.raises(PermissionError, match="OLD_CONSUMER_NOT_CONFIRMED_EXITED"):
            sup.spawn_consumer(consumer_id="c2", pid=102, now_ms=2000)
        assert (
            sup.evaluate_health(consumer_id="c1", now_ms=7000, last_business_msg_ms=1000).healthy
            is False
        )
        sup.confirm_consumer_exited(consumer_id="c1", now_ms=7100)
        sup.spawn_consumer(consumer_id="c2", pid=102, now_ms=7200)
        assert sup.active_consumer_count() == 1

        dlq = DeadLetterInspectorService(writer)
        assert isinstance(dlq.list_dead_letters(context), tuple)
    finally:
        runtime.close()
