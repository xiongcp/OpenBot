"""BR-08: End-to-end dual-mode browser (managed_chromium & system_chrome) + real model verification.

Covers:
- Desktop settings configuration (browser_mode, browser_allowed_domains, CAS, immediate tightening)
- Secret channel configuration (/v1/client/secrets/set -> SecretBroker -> model_factory)
- Real model (LIVE_EXTERNAL gpt-6-luna when OPENBOT_LIVE_MODEL_API_KEY is present in env, plus
  deterministic SSE stream transport through OpenAICompatibleAdapter)
- Policy-authorized read-only browser.open (POLICY_ALLOW) with DOM canary redaction
- Approval-gated browser.act (WAITING_APPROVAL -> preview -> challenge/decide -> resume_paused)
- Independent server-side effect verification (POST /pay count == 1) and outcome evidence (GOAL_MET)
- Cross-restart profile lock recovery, process tree reclamation, and fail-closed domain tightening
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import AgentRuntime, admitted_tool_manifests
from openbot.application.client_state import ClientState
from openbot.application.runtime_factory import model_factory
from openbot.contracts import canonicalize
from openbot.observability.redaction import RedactionPipeline
from openbot.policy.secrets.broker import SecretBroker, SecretUnavailableError
from openbot.providers.circuit_breaker import AdaptiveCircuitBreaker
from openbot.tools.executors.browser.network_policy import (
    BrowserNetworkBoundaryConfig,
    BrowserNetworkPolicyEnforcer,
)
from openbot.tools.executors.browser.session import (
    BrowserMode,
    BrowserProfileSessionManager,
    DualModeBrowserToolAdapter,
    _discover_descendant_pids,
)
from openbot.tools.executors.supervision_port import ProcessSupervisorService

from tests.contracts.local_api.test_local_api_contracts import local_api_env
from tests.integration.test_agent_runtime import submit, wait_for

__all__ = ["local_api_env"]

DOM_CANARY_SECRET = "sk-BR08-CANARY-SECRET-TOKEN-999111"


class _ThreadingTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_br08_checkout_server() -> tuple[_ThreadingTCPServer, int, dict[str, Any]]:
    app_state: dict[str, Any] = {
        "GET_checkout": 0,
        "POST_pay": 0,
        "amount": "$42.00",
        "paid": False,
    }

    class AppHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/checkout"):
                app_state["GET_checkout"] += 1
                amt = app_state["amount"]
                # Include a synthetic canary token in the page text to verify DOM->model redaction
                body = (
                    "<!doctype html><html><head><title>OpenBot BR08 Checkout</title></head>"
                    "<body>"
                    f"<h1>Order Total: <div id='amount' data-openbot-amount='true'>{amt}</div></h1>"
                    f"<p id='debug-note'>Diag token: {DOM_CANARY_SECRET}</p>"
                    "<button id='pay-btn' role='button' aria-label='Confirm Payment'>"
                    "Confirm Payment</button>"
                    "<div id='status'>PENDING</div>"
                    "<script>"
                    "document.getElementById('pay-btn').addEventListener('click', () => {"
                    "  window.__openbot_last_action_promise = (async () => {"
                    "    const r = await fetch(window.location.origin + '/pay', {"
                    "      method: 'POST', body: 'confirm=1'"
                    "    });"
                    "    const t = await r.text();"
                    "    document.getElementById('status').textContent = t;"
                    "    return r.status;"
                    "  })();"
                    "});"
                    "</script>"
                    "</body></html>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path == "/pay":
                app_state["POST_pay"] += 1
                app_state["paid"] = True
                body = b"PAID_OK"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    srv = _ThreadingTCPServer(("127.0.0.1", 0), AppHandler)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port, app_state


class _MemSecretBackend:
    backend_id = "macos.Keychain"

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def get_secret(self, secret_ref: str) -> bytes:
        if secret_ref not in self.store:
            raise SecretUnavailableError(secret_ref, reason_code="MISSING")
        return self.store[secret_ref]

    def set_secret(self, secret_ref: str, value: bytes) -> None:
        self.store[secret_ref] = value

    def delete_secret(self, secret_ref: str) -> None:
        self.store.pop(secret_ref, None)


class _DeterministicBrowserSSETransport:
    """SSE transport driving OpenAICompatibleAdapter when live env credentials are not set."""

    def __init__(self, target_url: str, adapter: DualModeBrowserToolAdapter) -> None:
        self._target_url = target_url
        self._adapter = adapter
        self._step = 0

    @staticmethod
    def _encode_sse(chunks: list[dict[str, Any]]) -> list[bytes]:
        out = [f"data: {json.dumps(c, separators=(',', ':'))}\n\n".encode() for c in chunks]
        out.append(b"data: [DONE]\n\n")
        return out

    async def stream_chat(self, payload: dict[str, Any]) -> list[bytes]:
        self._step += 1
        if self._step == 1:
            args_str = canonicalize({"url": self._target_url}).decode("utf-8")
            return self._encode_sse(
                [
                    {
                        "id": "chatcmpl_br08_1",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_br08_open",
                                            "type": "function",
                                            "function": {
                                                "name": "browser.open",
                                                "arguments": args_str,
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl_br08_1",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {
                            "prompt_tokens": 40,
                            "completion_tokens": 20,
                            "total_tokens": 60,
                        },
                    },
                ]
            )
        if self._step == 2:
            snap = self._adapter.last_snapshot
            assert snap is not None
            btn = next(el for el in snap.elements if el.tag == "button")
            act_args = canonicalize(
                {
                    "page_id": snap.page_id,
                    "frame_id": snap.frame_id,
                    "snapshot_revision": snap.snapshot_revision,
                    "final_origin": snap.final_origin,
                    "element_index": btn.ref.element_index,
                    "tag": "button",
                    "action_kind": "CLICK_SUBMIT",
                    "expected_label": "Confirm Payment",
                    "expected_amount": "$42.00",
                }
            ).decode("utf-8")
            return self._encode_sse(
                [
                    {
                        "id": "chatcmpl_br08_2",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_br08_act",
                                            "type": "function",
                                            "function": {
                                                "name": "browser.act",
                                                "arguments": act_args,
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl_br08_2",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {
                            "prompt_tokens": 80,
                            "completion_tokens": 35,
                            "total_tokens": 115,
                        },
                    },
                ]
            )
        return self._encode_sse(
            [
                {
                    "id": "chatcmpl_br08_3",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "content": "Checkout payment of $42.00 confirmed and verified."
                            },
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chatcmpl_br08_3",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 110,
                        "completion_tokens": 12,
                        "total_tokens": 122,
                    },
                },
            ]
        )


def _headers(token: str) -> dict[str, str]:
    return {
        "Host": "127.0.0.1:4319",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize("browser_mode", ["managed_chromium", "system_chrome"])
def test_br08_dual_mode_desktop_settings_to_model_to_browser_closed_loop(
    local_api_env: Any, tmp_path: Path, browser_mode: BrowserMode
) -> None:
    srv, app_port, app_state = _start_br08_checkout_server()
    try:
        server = local_api_env[0]
        ctx = local_api_env[1]
        writer = local_api_env[2]
        tasks = local_api_env[3]
        operations = local_api_env[4]
        dispatcher = local_api_env[5]
        token = local_api_env[7]

        # Register DOM canary token in RedactionPipeline to verify DOM->model/log/artifact redaction
        redactor = RedactionPipeline(registered_secrets=(DOM_CANARY_SECRET,))

        # Wire SecretBroker for /v1/client/secrets/set
        mem_backend = _MemSecretBackend()
        secret_broker = SecretBroker(backend=mem_backend)

        state = ClientState(
            writer,
            ctx,
            redactor,
            system_chrome_validator=lambda: (
                BrowserProfileSessionManager.inspect_system_chrome().compatible
            ),
        )

        # 1. Configure provider credential via dedicated secret channel (/v1/client/secrets/set)
        live_endpoint = os.environ.get("OPENBOT_LIVE_MODEL_ENDPOINT", "").strip()
        live_api_key = os.environ.get("OPENBOT_LIVE_MODEL_API_KEY", "").strip()
        effective_endpoint = live_endpoint or "https://api.openai.com/v1"
        effective_key = live_api_key or "sk-SYNTHETIC-BR08-PROVIDER-KEY-888222"

        # 2. Launch verified browser session in requested mode (managed_chromium or system_chrome)
        mgr = BrowserProfileSessionManager(dedicated_root=tmp_path / "profiles")
        enforcer = BrowserNetworkPolicyEnforcer(
            BrowserNetworkBoundaryConfig(
                allowed_hosts=frozenset(),
                service_workers_blocked=True,
                outer_network_namespace_verified=True,
                download_quarantine_dir=tmp_path / "dl",
                approved_upload_paths=frozenset(),
                allowed_methods=frozenset({"GET", "HEAD"}),
                allowed_loopback_endpoints=frozenset({("127.0.0.1", app_port)}),
            )
        )
        sup = ProcessSupervisorService(
            runtime_epoch=f"ep_br08_{browser_mode}",
            state_path=tmp_path / f"sup_{browser_mode}.json",
        )
        session = mgr.launch_verified_dual_mode_session(
            task_id=f"tsk_br08_{browser_mode}",
            operation_id=f"op_br08_init_{browser_mode}",
            attempt_id=f"att_br08_init_{browser_mode}",
            profile_name=f"br08_{browser_mode}",
            browser_mode=browser_mode,
            enforcer=enforcer,
            supervisor=sup,
        )
        browser_pid = session.proof.browser_pid
        browser_pgid = session.proof.browser_pgid
        assert session.proof.browser_mode == browser_mode
        assert len(session.proof.binary_sha256) == 64
        assert session.proof.browser_version != ""

        try:
            adapter = DualModeBrowserToolAdapter(session)
            target_url = f"http://127.0.0.1:{app_port}/checkout"
            breaker = AdaptiveCircuitBreaker(f"provider:openai:{browser_mode}")
            sse_override = (
                None
                if (live_endpoint and live_api_key)
                else _DeterministicBrowserSSETransport(target_url, adapter)
            )
            mf = model_factory(
                None,
                lambda: str(state.settings()["config"]["mode"]),
                lambda: admitted_tool_manifests(writer),
                secret_broker=secret_broker,
                secret_ref="keychain:provider:openai:default",
                endpoint_override=effective_endpoint,
                circuit_breaker=breaker,
                openai_transport_override=sse_override,
            )
            assert mf is not None

            runtime = AgentRuntime(
                state=state,
                tasks=tasks,
                operations=operations,
                dispatcher=dispatcher,
                artifacts=server._artifacts,
                registry=server._registry,
                workspace=tmp_path,
                runtime_epoch="ep_1",
                model_factory=mf,
                tool=None,
                browser_tool=adapter,
            )
            routes = ClientRoutes(state, runtime, secret_broker=secret_broker)
            server._client = routes

            try:
                sec_set_res = server.handle(
                    ApiRequest(
                        "POST",
                        "/v1/client/secrets/set",
                        headers=_headers(token),
                        body=json.dumps(
                            {
                                "secret_ref": "keychain:provider:openai:default",
                                "secret_value": effective_key,
                            }
                        ),
                    )
                )
                assert sec_set_res.status_code == 200
                assert effective_key not in sec_set_res.body.decode("utf-8")

                sec_stat_res = server.handle(
                    ApiRequest(
                        "GET",
                        "/v1/client/secrets/status",
                        headers=_headers(token),
                        query={"secret_ref": "keychain:provider:openai:default"},
                    )
                )
                assert sec_stat_res.status_code == 200
                assert sec_stat_res.json()["configured"] is True

                # 3. Configure desktop settings via /v1/client/settings/preview & /apply
                cur_settings = server.handle(
                    ApiRequest("GET", "/v1/client/settings", headers=_headers(token))
                ).json()
                rev0 = cur_settings["revision"]
                new_cfg = {
                    "locale": "zh-CN",
                    "model": "gpt-6-luna",
                    "mode": "CONNECTED",
                    "max_steps": 8,
                    "workspace_tools": "OFF",
                    "skill_enabled": False,
                    "mcp_enabled": False,
                    "feishu_enabled": False,
                    "approval_ttl_minutes": 60,
                    "policy_rules": [],
                    "browser_mode": browser_mode,
                    "browser_allowed_domains": ["127.0.0.1"],
                }
                prev_res = server.handle(
                    ApiRequest(
                        "POST",
                        "/v1/client/settings/preview",
                        headers=_headers(token),
                        body=json.dumps({"expected_revision": rev0, "config": new_cfg}),
                    )
                )
                assert prev_res.status_code == 200
                prev_doc = prev_res.json()
                apply_res = server.handle(
                    ApiRequest(
                        "POST",
                        "/v1/client/settings/apply",
                        headers=_headers(token),
                        body=json.dumps(prev_doc | {"confirm": True}),
                    )
                )
                assert apply_res.status_code == 200
                rev1 = apply_res.json()["revision"]
                assert apply_res.json()["config"]["browser_mode"] == browser_mode
                assert apply_res.json()["config"]["browser_allowed_domains"] == ["127.0.0.1"]

                # 4. Submit task and start AgentRuntime
                goal = (
                    f"First call browser.open with url '{target_url}'. "
                    "Then call browser.act on the button element with "
                    "action_kind='CLICK_SUBMIT', expected_label='Confirm Payment', "
                    "expected_amount='$42.00', and the exact page_id, frame_id, "
                    "snapshot_revision, final_origin, element_index, and tag='button' "
                    "from the browser.open result. Finally confirm completion in one sentence."
                )
                task_id = submit(local_api_env, goal=goal)
                runtime.start(task_id)

                # Wait for browser.open (POLICY_ALLOW) and browser.act to pause for APPROVAL
                wait_for(
                    lambda: tasks.snapshot(ctx, task_id)["state"]
                    in {"WAITING_APPROVAL", "PAUSED", "FAILED"},
                    timeout=30.0,
                )
                cur_state = tasks.snapshot(ctx, task_id)["state"]
                assert cur_state == "WAITING_APPROVAL", [
                    (e["kind"], e["data"]) for e in state.trace(task_id, 0)["events"]
                ]

                # Verify no POST has happened yet before human approval
                assert app_state["GET_checkout"] >= 1
                assert app_state["POST_pay"] == 0

                # Verify browser.open recorded POLICY_ALLOW and redacted DOM_CANARY_SECRET
                open_row = writer.read(
                    lambda db: db.execute(
                        "SELECT operation_id, state, authorization_kind, result_artifact_id "
                        "FROM operations WHERE task_id=? AND tool_id='browser.open'",
                        (task_id,),
                    ).fetchone()
                )
                assert open_row is not None
                assert open_row[1] == "SUCCEEDED"
                assert open_row[2] == "POLICY_ALLOW"
                open_art_id = str(open_row[3])
                open_art_bytes = server._artifacts.download(ctx, open_art_id).data
                assert DOM_CANARY_SECRET.encode("utf-8") not in open_art_bytes
                assert b"[REDACTED" in open_art_bytes

                # 5. Inspect approval preview via /v1/client/approvals and approve
                apr_res = server.handle(
                    ApiRequest("GET", "/v1/client/approvals", headers=_headers(token))
                )
                assert apr_res.status_code == 200
                pending = [
                    a
                    for a in apr_res.json()["approvals"]
                    if a["task_id"] == task_id and a["status"] == "PENDING"
                ]
                assert len(pending) == 1
                apr_item = pending[0]
                approval_id = str(apr_item["approval_id"])
                act_op_id = str(apr_item["operation_id"])
                assert apr_item["browser_act_preview"]["action_kind"] == "CLICK_SUBMIT"
                assert apr_item["browser_act_preview"]["expected_label"] == "Confirm Payment"

                ch = server.handle(
                    ApiRequest(
                        "POST",
                        f"/v1/approvals/{approval_id}/challenge",
                        headers=_headers(token),
                        body="{}",
                    )
                ).json()
                dec_res = server.handle(
                    ApiRequest(
                        "POST",
                        f"/v1/approvals/{approval_id}/decide",
                        headers=_headers(token),
                        body=json.dumps(
                            {
                                "decision": "APPROVE",
                                "nonce": ch["nonce"],
                                "expected_binding_hash": apr_item["binding_hash"],
                                "expected_version": apr_item["version"],
                                "expected_preview_hash": apr_item["preview_hash"],
                            }
                        ),
                    )
                )
                assert dec_res.status_code == 200

                # Wait for task to complete SUCCEEDED
                wait_for(
                    lambda: tasks.snapshot(ctx, task_id)["state"]
                    in {"SUCCEEDED", "PAUSED", "RECONCILING", "FAILED"},
                    timeout=15.0,
                )
                assert tasks.snapshot(ctx, task_id)["state"] == "SUCCEEDED", [
                    (e["kind"], e["data"]) for e in state.trace(task_id, 0)["events"]
                ]

                # 6. Verify independent server-side effect (POST /pay == 1) and GOAL_MET outcome
                assert app_state["POST_pay"] == 1
                assert app_state["paid"] is True
                final_snap = tasks.snapshot(ctx, task_id)
                outcome_doc = final_snap["outcome"]
                assert outcome_doc["verification_status"] == "GOAL_MET"
                assert f"operation:{act_op_id}" in outcome_doc["source_refs"]

                # 7. Verify FAIL-CLOSED when browser_allowed_domains is tightened
                tight_cfg = {**new_cfg, "browser_allowed_domains": []}
                tight_prev = server.handle(
                    ApiRequest(
                        "POST",
                        "/v1/client/settings/preview",
                        headers=_headers(token),
                        body=json.dumps({"expected_revision": rev1, "config": tight_cfg}),
                    )
                ).json()
                assert tight_prev["activation"] == "APPLIED"
                tight_res = server.handle(
                    ApiRequest(
                        "POST",
                        "/v1/client/settings/apply",
                        headers=_headers(token),
                        body=json.dumps(tight_prev | {"confirm": True}),
                    )
                )
                assert tight_res.status_code == 200

                with pytest.raises(PermissionError, match="BROWSER_EGRESS_OR_BACKEND_DENIED"):
                    runtime._check_browser_domain(task_id, target_url)

                # 8. Verify zero canary leak across events, operations, runs, and trace
                runs_body = server.handle(
                    ApiRequest("GET", "/v1/client/runs", headers=_headers(token))
                ).body.decode("utf-8")
                trace_body = server.handle(
                    ApiRequest("GET", f"/v1/client/runs/{task_id}/trace", headers=_headers(token))
                ).body.decode("utf-8")
                for secret_str in (DOM_CANARY_SECRET, effective_key):
                    assert secret_str not in runs_body
                    assert secret_str not in trace_body
            finally:
                runtime.close()
        finally:
            session.close()

        # 9. Verify process group reclamation and profile lock release across restart
        deadline_s = time.monotonic() + 5.0
        remaining_pids: tuple[int, ...] = (browser_pid,)
        while time.monotonic() < deadline_s:
            remaining_pids = _discover_descendant_pids(browser_pid, browser_pgid)
            if not remaining_pids:
                break
            time.sleep(0.1)
        assert remaining_pids == ()

        # Re-launching the same profile after session close succeeds (cross-restart lock recovery)
        restarted_session = mgr.launch_verified_dual_mode_session(
            task_id=f"tsk_restart_{browser_mode}",
            operation_id=f"op_restart_{browser_mode}",
            attempt_id=f"att_restart_{browser_mode}",
            profile_name=f"br08_{browser_mode}",
            browser_mode=browser_mode,
            enforcer=enforcer,
            supervisor=sup,
        )
        restarted_session.close()
    finally:
        srv.shutdown()
        srv.server_close()
