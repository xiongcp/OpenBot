"""GA review regressions for R06 (daemon tool assembly & MCP) and R09 (Feishu closed loop)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import AgentRuntime, published_tool_manifests
from openbot.application.feishu_ingress import FeishuIngress
from openbot.contracts import canonicalize, strict_json
from openbot.domain.providers import ModelResponse, Text, ToolCall, ToolResult
from openbot.policy.egress import EgressGuard
from openbot.tools.executors.sandbox import ContainerExecRunner, build_default_sandbox_broker
from openbot.tools.mcp.container_executor import ContainerIntentLedger, McpContainerExecutor
from openbot.tools.web.fetch import WebFetchHttpResponse, WebFetchTool
from openbot_feishu.live_gateway import Reactor, forward_callback, normalize_card_action

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import make_runtime, wait_for
from tests.integration.test_client_state import apply_config

__all__ = ["local_api_env"]


class _UnavailableBrowserBackend:
    def available(self) -> bool:
        return False


def test_r06_executable_manifests_and_mcp_catalog_routing(
    local_api_env: Any, tmp_path: Path
) -> None:
    """R06: Runtime only publishes tools with live backends and routes admitted MCP tools."""
    env = local_api_env
    init_rt, state, _ = make_runtime(env, tmp_path, model_tool=False)
    init_rt.close()
    apply_config(
        state,
        mcp_enabled=True,
        web_fetch_enabled=True,
        exec_enabled=True,
        browser_enabled=True,
        browser_allowed_domains=["example.com"],
    )

    ledger = ContainerIntentLedger(tmp_path / "intents.json", create_if_missing=True)

    def _fake_mcp_runner(spec: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        del spec, arguments
        return {"branch": "main", "clean": True}

    mcp_executor = McpContainerExecutor(
        runtime_runner=_fake_mcp_runner,
        intent_ledger=ledger,
        availability_probe=lambda: True,
    )
    web_fetch_tool = WebFetchTool(
        egress_guard=lambda: EgressGuard(
            profile_network_mode="CONNECTED",
            profile_allowed_domains=frozenset({"example.com"}),
            workspace_allowed_domains=frozenset({"example.com"}),
        ),
        dns_resolver=lambda host: ("93.184.216.34",),
        http_requester=lambda url, ip: WebFetchHttpResponse(
            status_code=200,
            headers={"content-type": "text/plain; charset=utf-8"},
            body=f"fetched from {url} ({ip})".encode(),
        ),
    )
    exec_tool = ContainerExecRunner(
        pinned_image="openbot-mcp-demo@sha256:" + "a" * 64,
        broker=lambda: build_default_sandbox_broker(
            profile_id=env[1].profile_id,
            pinned_image="openbot-mcp-demo@sha256:" + "a" * 64,
            container_engine_verified=True,
        ),
    )

    step_counter = 0

    class _Transport:
        def capabilities(self) -> frozenset[str]:
            return frozenset({"TOOL_CALL"})

        async def generate(self, request: Any) -> ModelResponse:
            nonlocal step_counter
            del request
            step_counter += 1
            if step_counter == 1:
                return ModelResponse(
                    (
                        ToolCall(
                            "call_wf",
                            "web.fetch",
                            canonicalize({"url": "https://example.com/info"}),
                        ),
                        ToolCall(
                            "call_mcp",
                            "mcp.git_inspector",
                            canonicalize({"subcommand": "status", "max_count": 5}),
                        ),
                    ),
                    10,
                    10,
                    False,
                )
            return ModelResponse((Text("All tools executed"),), 10, 10, False)

        async def cancel(self, request_id: str) -> None:
            del request_id

        async def close(self) -> None:
            return None

    runtime = AgentRuntime(
        state=state,
        tasks=env[3],
        operations=env[4],
        dispatcher=env[5],
        artifacts=env[0]._artifacts,
        registry=env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        tool=None,
        exec_tool=exec_tool,
        web_fetch_tool=web_fetch_tool,
        browser_tool=_UnavailableBrowserBackend(),
        mcp_executor=mcp_executor,
        model_factory=lambda _cfg, _budget: _Transport(),
    )
    try:
        executable = runtime.load_executable_tool_manifests()
        published = published_tool_manifests(executable, state.settings()["config"])
        assert "web.fetch" in published
        assert "exec.run" in published
        assert "mcp.git_inspector" in published
        # Browser backend is unavailable -> browser schemas must NOT be published
        assert "browser.open" not in published
        assert "browser.act" not in published
        # Demo read tool is None -> demo.read_Note must NOT be published
        assert "demo.read_Note" not in published

        receipt = json.loads(
            env[0]
            ._inbox.submit(
                env[1],
                "evt_r06_1",
                canonicalize(
                    {
                        "workspace_id": env[1].workspace_id,
                        "goal": "run web.fetch and mcp.git_inspector",
                        "network_mode": "CONNECTED",
                    }
                ),
                int(time.monotonic() * 1000) + 5000,
            )
            .result(5)
        )
        task_id = receipt["task_id"]
        runtime.start(task_id)
        wait_for(lambda: env[3].snapshot(env[1], task_id)["state"] not in {"QUEUED", "RUNNING"})
        assert env[3].snapshot(env[1], task_id)["state"] == "SUCCEEDED", (
            env[3].snapshot(env[1], task_id),
            state.trace(task_id),
        )

        ops = env[2].read(
            lambda db: db.execute(
                "SELECT tool_id, state FROM operations WHERE task_id=? ORDER BY ordinal",
                (task_id,),
            ).fetchall()
        )
        assert ops == [
            ("web.fetch", "SUCCEEDED"),
            ("mcp.git_inspector", "SUCCEEDED"),
        ]
    finally:
        runtime.close()


def test_r09_feishu_paired_inbound_approval_card_callback_and_outbound_delivery(
    local_api_env: Any, tmp_path: Path
) -> None:
    """R09: Feishu inbound -> WAITING_APPROVAL outbox -> callback -> SUCCEEDED outbox -> sent."""
    env = local_api_env
    (tmp_path / "target.txt").write_text("before\n", encoding="utf-8")
    init_rt, state, _ = make_runtime(env, tmp_path, model_tool=False)
    init_rt.close()
    apply_config(
        state,
        feishu_enabled=True,
        workspace_tools="READ_WRITE",
    )

    step = 0
    seen_bundle_id: str | None = None

    class _PatchTransport:
        def capabilities(self) -> frozenset[str]:
            return frozenset({"TOOL_CALL"})

        async def generate(self, request: Any) -> ModelResponse:
            nonlocal step, seen_bundle_id
            step += 1
            if step == 1:
                return ModelResponse(
                    (
                        ToolCall(
                            "c_prop",
                            "workspace.propose_patch",
                            canonicalize(
                                {
                                    "path": "target.txt",
                                    "old_snippet": "before\n",
                                    "new_snippet": "after\n",
                                }
                            ),
                        ),
                    ),
                    10,
                    10,
                    False,
                )
            if step == 2:
                for msg in request.blocks:
                    if isinstance(msg, ToolResult):
                        raw_txt = msg.result.decode("utf-8")
                        idx = raw_txt.find("{")
                        if idx >= 0:
                            doc = strict_json(raw_txt[idx:])
                            seen_bundle_id = str(doc["bundle_id"])
                assert seen_bundle_id is not None
                return ModelResponse(
                    (
                        ToolCall(
                            "c_apply",
                            "workspace.apply_patch",
                            canonicalize({"bundle_id": seen_bundle_id}),
                        ),
                    ),
                    10,
                    10,
                    False,
                )
            return ModelResponse((Text("patch applied"),), 10, 10, False)

        async def cancel(self, request_id: str) -> None:
            del request_id

        async def close(self) -> None:
            return None

    runtime = AgentRuntime(
        state=state,
        tasks=env[3],
        operations=env[4],
        dispatcher=env[5],
        artifacts=env[0]._artifacts,
        registry=env[0]._registry,
        workspace=tmp_path,
        runtime_epoch="ep_1",
        tool=None,
        model_factory=lambda _cfg, _budget: _PatchTransport(),
    )
    ingress = FeishuIngress(state, env[0]._inbox, runtime)
    env[0]._client = ClientRoutes(state, runtime, ingress)
    gw_token = env[8]

    class _LocalGatewaySession:
        def call(self, method: str, path: str, *, body: Any = None) -> Any:
            raw_body = canonicalize(body) if body is not None else b""
            resp = env[0].handle(
                ApiRequest(method, path, headers=_headers(gw_token), body=raw_body)
            )

            class _Resp:
                status_code = resp.status_code

                @staticmethod
                def json() -> Any:
                    return resp.json()

            return _Resp()

    sent_messages: list[dict[str, Any]] = []

    def _fake_feishu_post(
        path: str, body: dict[str, Any], token: str, method: str = "POST"
    ) -> dict[str, Any]:
        del method
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return {"code": 0, "tenant_access_token": "t_tok_123", "expire": 7200}
        assert token == "t_tok_123"
        sent_messages.append({"path": path, "body": body})
        return {"code": 0, "data": {"message_id": f"om_sent_{len(sent_messages)}"}}

    reactor = Reactor("cli_review_app", "synthetic-app-secret", post=_fake_feishu_post)
    gw_session = _LocalGatewaySession()

    try:
        ingress.configure("cli_review_app", "r09-cfg")
        pair_event = {
            "event_id": "ev_r09_pair",
            "tenant_key": "tenant_r09",
            "app_id": "cli_review_app",
            "open_id": "ou_r09_owner",
            "chat_id": "oc_r09_chat",
            "text": "update target.txt",
        }
        cand = ingress.receive(canonicalize(pair_event))
        ingress.confirm(cand["candidate_id"], "r09-confirm")

        receipt = ingress.receive(canonicalize({**pair_event, "event_id": "ev_r09_msg"}))
        task_id = receipt["task_id"]

        # 1. Wait for WAITING_APPROVAL and verify approval card outbox is pending
        wait_for(lambda: env[3].snapshot(env[1], task_id)["state"] == "WAITING_APPROVAL")
        hb1 = gw_session.call("POST", "/v1/feishu/health", body={"stage": "CONNECTED"}).json()
        assert hb1["outbox_pending"] is True

        # 2. Claim and deliver approval card via gateway Reactor + /v1/feishu/outbox/*
        claimed1 = gw_session.call("POST", "/v1/feishu/outbox/claim", body={}).json()["records"]
        assert len(claimed1) == 1
        assert claimed1[0]["payload"]["kind"] == "APPROVAL_CARD"
        comp1 = reactor.send_outbox_record(claimed1[0])
        comp1_res = gw_session.call("POST", "/v1/feishu/outbox/complete", body=comp1).json()
        assert comp1_res["state"] == "SENT"
        assert len(sent_messages) == 1

        # 3. Extract button action value from delivered card, normalize, and forward callback
        delivered_card = strict_json(sent_messages[0]["body"]["content"])
        approve_btn = delivered_card["elements"][1]["actions"][0]
        assert approve_btn["value"]["decision"] == "APPROVE"
        raw_card_trigger = {
            "header": {
                "event_id": "ev_r09_card_cb_1",
                "tenant_key": "tenant_r09",
                "app_id": "cli_review_app",
            },
            "event": {
                "operator": {"open_id": "ou_r09_owner"},
                "context": {"open_chat_id": "oc_r09_chat"},
                "action": {"value": approve_btn["value"]},
            },
        }
        normalized_cb = normalize_card_action(raw_card_trigger)
        assert normalized_cb is not None
        cb_receipt = forward_callback(gw_session, canonicalize(normalized_cb))
        assert cb_receipt["approval_status"] == "APPROVED"

        # 4. Task resumes, applies patch, reaches SUCCEEDED, and enqueues RESULT_CARD in outbox
        wait_for(lambda: env[3].snapshot(env[1], task_id)["state"] == "SUCCEEDED")
        assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "after\n"

        hb2 = gw_session.call("POST", "/v1/feishu/health", body={"stage": "CONNECTED"}).json()
        assert hb2["outbox_pending"] is True
        claimed2 = gw_session.call("POST", "/v1/feishu/outbox/claim", body={}).json()["records"]
        assert len(claimed2) == 1
        assert claimed2[0]["payload"]["kind"] == "RESULT_CARD"
        assert claimed2[0]["payload"]["state"] == "SUCCEEDED"
        comp2 = reactor.send_outbox_record(claimed2[0])
        comp2_res = gw_session.call("POST", "/v1/feishu/outbox/complete", body=comp2).json()
        assert comp2_res["state"] == "SENT"
        assert len(sent_messages) == 2
    finally:
        runtime.close()


def test_r06_cli_daemon_serve_entry_point_executes_task_with_assembled_tools(
    tmp_path: Path,
) -> None:
    """R06: Real `openbot.cli daemon serve` entry point wires tools and executes a task."""
    seen_tools: list[list[str]] = []
    call_seq = 0

    class _MockOllamaHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/tags":
                doc = {
                    "models": [
                        {
                            "name": "qwen2.5-coder:7b-local",
                            "digest": "sha256:" + "b" * 64,
                        }
                    ]
                }
                raw = json.dumps(doc).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            nonlocal call_seq
            call_seq += 1
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            tools_in_req = [t.get("function", {}).get("name", "") for t in body.get("tools", [])]
            seen_tools.append(tools_in_req)
            if call_seq == 1:
                reply = {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_todo_1",
                                "function": {
                                    "name": "task.todo",
                                    "arguments": {
                                        "items": [
                                            {
                                                "id": "1",
                                                "title": "Verify daemon tools",
                                                "status": "completed",
                                            }
                                        ]
                                    },
                                },
                            }
                        ],
                    },
                    "prompt_eval_count": 20,
                    "eval_count": 10,
                }
            else:
                reply = {
                    "message": {
                        "role": "assistant",
                        "content": "Daemon task complete.",
                        "tool_calls": [],
                    },
                    "prompt_eval_count": 30,
                    "eval_count": 5,
                }
            raw = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

    server = HTTPServer(("127.0.0.1", 0), _MockOllamaHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    profile_dir = tmp_path / "profile"
    workspace_dir = tmp_path / "ws"
    workspace_dir.mkdir(parents=True)
    (workspace_dir / "README.md").write_text("hello\n", encoding="utf-8")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "openbot.cli",
            "daemon",
            "serve",
            "--profile-dir",
            str(profile_dir),
            "--workspace-root",
            str(workspace_dir),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if (profile_dir / "daemon_session.json").exists() and (
                profile_dir / "owner_cli.token"
            ).exists():
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        if not (profile_dir / "daemon_session.json").exists():
            out_s = proc.stdout.read() if proc.stdout else ""
            err_s = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(
                f"Daemon failed to start: rc={proc.returncode} out={out_s} err={err_s}"
            )

        from openbot.cli import discover_cli_session

        session = discover_cli_session(profile_dir)
        assert session is not None
        cur_settings = session.call("GET", "/v1/client/settings").json()
        new_cfg = {
            **cur_settings["config"],
            "mode": "CONNECTED",
            "provider": "ollama",
            "model": "qwen2.5-coder:7b-local",
            "endpoint": f"http://127.0.0.1:{port}/api/chat",
            "todo_enabled": True,
            "git_tools_enabled": True,
            "web_fetch_enabled": True,
        }
        prev = session.call(
            "POST",
            "/v1/client/settings/preview",
            body={"expected_revision": cur_settings["revision"], "config": new_cfg},
        ).json()
        session.call(
            "POST",
            "/v1/client/settings/apply",
            body={**prev, "confirm": True},
        )

        meta = json.loads((profile_dir / "daemon_session.json").read_text(encoding="utf-8"))
        sub = session.call(
            "POST",
            "/v1/tasks",
            body={
                "workspace_id": meta["workspace_id"],
                "goal": "check assembled tools",
                "network_mode": "CONNECTED",
            },
            idempotency_key="evt_daemon_r06",
        ).json()
        task_id = sub["task_id"]
        started = session.call("POST", f"/v1/client/tasks/{task_id}/start", body={})
        assert started.status_code == 202

        end = time.monotonic() + 10.0
        final_state = ""
        while time.monotonic() < end:
            snap = session.call("GET", f"/v1/tasks/{task_id}").json()
            final_state = snap["state"]
            if final_state in {"SUCCEEDED", "FAILED", "PAUSED"}:
                break
            time.sleep(0.05)
        assert final_state == "SUCCEEDED", session.call(
            "GET", f"/v1/client/tasks/{task_id}/trace"
        ).json()
        assert seen_tools
        assert "task.todo" in seen_tools[0]
        assert "workspace.git_status" in seen_tools[0]
        assert "web.fetch" in seen_tools[0]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        server.shutdown()
