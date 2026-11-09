"""BR-02..BR-07 dual-mode browser stack, snapshot, bound actions, quarantine, and runtime tests."""

from __future__ import annotations

import hashlib
import http.server
import json
import socketserver
import threading
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.agent_runtime import AgentRuntime
from openbot.contracts import canonicalize
from openbot.domain.providers import (
    ModelRequest,
    ModelResponse,
    ModelTransport,
    RequestBudget,
    Text,
    ToolCall,
)
from openbot.tools.browser.actions import BrowserActionProposal
from openbot.tools.browser.read import BrowserReadTool
from openbot.tools.executors.browser.network_policy import (
    BrowserNetworkBoundaryConfig,
    BrowserNetworkPolicyEnforcer,
)
from openbot.tools.executors.browser.session import (
    BrowserMode,
    BrowserProfileSessionManager,
    DualModeBrowserToolAdapter,
    ManagedBrowserManifest,
)
from openbot.tools.executors.supervision_port import ProcessSupervisorService

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import submit, wait_for
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


class _ThreadedTestServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def _start_interactive_browser_test_servers() -> tuple[
    _ThreadedTestServer,
    int,
    dict[str, Any],
    _ThreadedTestServer,
    int,
    dict[str, int],
]:
    state: dict[str, Any] = {
        "GET": 0,
        "POST": 0,
        "post_bodies": [],
        "amount": "$42.00",
        "button_label": "Confirm Payment",
    }
    forbidden_counts = {"ANY": 0}

    class _ForbiddenHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            forbidden_counts["ANY"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"FORBIDDEN_REACHED")

    forbidden_srv = _ThreadedTestServer(("127.0.0.1", 0), _ForbiddenHandler)
    forbidden_port = int(forbidden_srv.server_address[1])
    threading.Thread(target=forbidden_srv.serve_forever, daemon=True).start()

    class _AppHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            state["GET"] += 1
            if self.path == "/redirect-metadata":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
                return
            if self.path == "/redirect-forbidden-port":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{forbidden_port}/secret")
                self.end_headers()
                return
            btn_lbl = state["button_label"]
            html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>OpenBot Checkout</title></head>
<body>
  <h1 id="heading">Checkout Review</h1>
  <div id="amount" data-openbot-amount="true">{state["amount"]}</div>
  <label for="memo">Payment Memo</label>
  <input id="memo" name="memo" aria-label="Payment Memo" value="Initial" />
  <button id="pay-btn" role="button" aria-label="{btn_lbl}">{btn_lbl}</button>
  <a id="next-link" href="/page2.html">Next Page</a>
  <script>
    document.getElementById('pay-btn').addEventListener('click', () => {{
      const memoVal = document.getElementById('memo').value;
      window.__openbot_last_action_promise = (async () => {{
        const r1 = await fetch(window.location.origin + '/submit', {{
          method: 'POST',
          body: 'memo=' + encodeURIComponent(memoVal)
        }});
        // Attempt an unapproved 2nd background POST in the same click handler:
        let secondStatus = 'BLOCKED';
        try {{
          const r2 = await fetch(window.location.origin + '/submit-extra', {{
            method: 'POST',
            body: 'extra=1'
          }});
          secondStatus = r2.ok ? 'UNEXPECTED_OK' : 'HTTP_' + r2.status;
        }} catch (e) {{
          secondStatus = 'BLOCKED';
        }}
        window.__secondPostStatus = secondStatus;
        return r1.status;
      }})();
    }});
  </script>
</body>
</html>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
            state["POST"] += 1
            state["post_bodies"].append((self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    app_srv = _ThreadedTestServer(("127.0.0.1", 0), _AppHandler)
    app_port = int(app_srv.server_address[1])
    threading.Thread(target=app_srv.serve_forever, daemon=True).start()
    return app_srv, app_port, state, forbidden_srv, forbidden_port, forbidden_counts


def test_br02_managed_manifest_and_system_chrome_compatibility_matrix(
    tmp_path: Path,
) -> None:
    # 1. Verify real managed_chromium binary with ManagedBrowserManifest
    managed_bin = BrowserProfileSessionManager.discover_browser_binary("managed_chromium")
    expected_sha = hashlib.sha256(managed_bin.read_bytes()).hexdigest()
    install_root = managed_bin.parents[3]
    relpath = str(managed_bin.relative_to(install_root))
    manifest = ManagedBrowserManifest(
        playwright_version="1.51.0",
        chromium_revision="chromium-1243",
        binary_relpath=relpath,
        expected_sha256=expected_sha,
        source_url="https://playwright.azureedge.net/builds/chromium/1243/chromium-mac-arm64.zip",
    )
    verified_path = BrowserProfileSessionManager.verify_managed_chromium_installation(
        manifest, install_root=install_root
    )
    assert verified_path == managed_bin.resolve()

    # Tampered SHA-256 is rejected
    bad_manifest = ManagedBrowserManifest(
        playwright_version="1.51.0",
        chromium_revision="chromium-1243",
        binary_relpath=relpath,
        expected_sha256="0" * 64,
        source_url="https://playwright.azureedge.net/builds/chromium/1243/chromium-mac-arm64.zip",
    )
    with pytest.raises(PermissionError, match="MANAGED_CHROMIUM_HASH_MISMATCH"):
        BrowserProfileSessionManager.verify_managed_chromium_installation(
            bad_manifest, install_root=install_root
        )

    # Path traversal in manifest is rejected
    traversal_manifest = ManagedBrowserManifest(
        playwright_version="1.51.0",
        chromium_revision="chromium-1243",
        binary_relpath="../../etc/passwd",
        expected_sha256=expected_sha,
        source_url="https://playwright.azureedge.net/builds/chromium/1243/chromium-mac-arm64.zip",
    )
    with pytest.raises(PermissionError, match="BROWSER_MANIFEST_PATH_TRAVERSAL"):
        BrowserProfileSessionManager.verify_managed_chromium_installation(
            traversal_manifest, install_root=install_root
        )

    # 2. Verify real system_chrome compatibility report & codesign
    report = BrowserProfileSessionManager.inspect_system_chrome()
    assert report.compatible is True
    assert report.codesign_verified is True
    assert report.min_supported_major <= report.major_version <= report.max_supported_major
    assert len(report.binary_sha256) == 64

    # Out-of-window version rejects without silent fallback to managed_chromium
    with pytest.raises(PermissionError, match="SYSTEM_CHROME_VERSION_INCOMPATIBLE"):
        BrowserProfileSessionManager.inspect_system_chrome(min_major=999, max_major=1000)


def test_br06_download_quarantine_and_owner_approved_export(tmp_path: Path) -> None:
    quarantine_dir = tmp_path / "quarantine"
    enforcer = BrowserNetworkPolicyEnforcer(
        BrowserNetworkBoundaryConfig(
            allowed_hosts=frozenset({"example.com"}),
            service_workers_blocked=True,
            outer_network_namespace_verified=True,
            download_quarantine_dir=quarantine_dir,
            approved_upload_paths=frozenset(),
        )
    )

    # 1. Unapproved download is rejected
    with pytest.raises(PermissionError, match="DOWNLOAD_APPROVAL_REQUIRED"):
        enforcer.quarantine_download_bytes(
            operation_id="op_dl_1",
            approval_id="",
            source_url="https://example.com/report.pdf",
            suggested_filename="report.pdf",
            content=b"%PDF-1.7",
        )

    # 2. Dangerous executable extension (.app / .sh) is neutralized with .quarantine and 0600 mode
    q_item = enforcer.quarantine_download_bytes(
        operation_id="op_dl_2",
        approval_id="apr_dl_2",
        source_url="https://example.com/EvilPay.app",
        suggested_filename="../../EvilPay.app",
        content=b"#!/bin/sh\necho pwn\n",
    )
    assert q_item.executable_neutralized is True
    assert q_item.quarantined_path.parent == quarantine_dir.resolve()
    assert q_item.quarantined_path.name.endswith(".app.quarantine")
    assert (q_item.quarantined_path.stat().st_mode & 0o777) == 0o600

    # 3. Quota exceeded is rejected
    with pytest.raises(PermissionError, match="DOWNLOAD_QUOTA_EXCEEDED"):
        enforcer.quarantine_download_bytes(
            operation_id="op_dl_3",
            approval_id="apr_dl_3",
            source_url="https://example.com/huge.bin",
            suggested_filename="huge.bin",
            content=b"x" * 2048,
            max_bytes=1024,
        )

    # 4. Exporting out of quarantine requires explicit owner approval
    export_dir = tmp_path / "exported"
    with pytest.raises(PermissionError, match="DOWNLOAD_EXPORT_APPROVAL_REQUIRED"):
        enforcer.export_quarantined_download(
            download_id=q_item.download_id,
            destination_dir=export_dir,
            owner_export_approved=False,
        )

    exported = enforcer.export_quarantined_download(
        download_id=q_item.download_id,
        destination_dir=export_dir,
        owner_export_approved=True,
    )
    assert exported.read_bytes() == b"#!/bin/sh\necho pwn\n"


@pytest.mark.parametrize("browser_mode", ["managed_chromium", "system_chrome"])
def test_br03_br04_br05_br07_dual_mode_snapshot_redirect_and_bound_actions(
    tmp_path: Path, browser_mode: BrowserMode
) -> None:
    (
        app_srv,
        app_port,
        app_state,
        forbidden_srv,
        forbidden_port,
        forbidden_counts,
    ) = _start_interactive_browser_test_servers()
    try:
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
        assert enforcer.connect_proxy_alone_proves_method_control is False
        sup = ProcessSupervisorService(
            runtime_epoch=f"ep_br04_{browser_mode}",
            state_path=tmp_path / f"sup_{browser_mode}.json",
        )
        session = mgr.launch_verified_dual_mode_session(
            task_id=f"tsk_{browser_mode}",
            operation_id=f"op_{browser_mode}",
            attempt_id=f"att_{browser_mode}",
            profile_name="work",
            browser_mode=browser_mode,
            enforcer=enforcer,
            supervisor=sup,
        )
        try:
            read_tool = BrowserReadTool()
            # 1. Extract snapshot with DOM + ARIA semantics (BR-04)
            snap1, meta1 = session.extract_page_snapshot(
                url=f"http://127.0.0.1:{app_port}/checkout",
                read_tool=read_tool,
            )
            assert snap1.provenance_kind == "TAINTED_EXTERNAL"
            assert snap1.grants_policy_or_owner_authority is False
            assert meta1["title"] == "OpenBot Checkout"
            assert meta1["amount"] == "$42.00"
            assert any(
                el.tag == "button"
                and el.text == "Confirm Payment"
                and el.attributes.get("role") == "button"
                for el in snap1.elements
            )

            # Search filter on snapshot
            snap_filtered, _ = session.extract_page_snapshot(
                read_tool=read_tool,
                search_query="Payment Memo",
            )
            assert len(snap_filtered.elements) >= 1
            assert all("payment memo" in el.text.lower() for el in snap_filtered.elements)

            # Re-extract full snapshot to get fresh revision
            snap2, _ = session.extract_page_snapshot(read_tool=read_tool)
            assert snap2.snapshot_revision > snap1.snapshot_revision

            # Stale ref from snap1 is rejected
            old_btn = next(el for el in snap1.elements if el.tag == "button")
            with pytest.raises(PermissionError, match="STALE_BROWSER_ELEMENT_REF"):
                read_tool.resolve_element_ref(old_btn.ref, current_snapshot=snap2)

            # Screenshot & tab listing
            png_bytes = session.capture_screenshot()
            assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            tabs = session.list_tabs()
            assert any(f"127.0.0.1:{app_port}" in t["url"] for t in tabs)

            # 2. Redirect hop-by-hop blocking (BR-03)
            redir_probe = session.navigate_and_evaluate(
                url=f"http://127.0.0.1:{app_port}/checkout",
                js_expression="""(async () => {
                    const out = {};
                    for (const [k, path] of [
                        ['meta', '/redirect-metadata'],
                        ['port', '/redirect-forbidden-port']
                    ]) {
                        try {
                            const r = await fetch(window.location.origin + path);
                            out[k] = r.ok ? 'UNEXPECTED_OK' : 'HTTP_' + r.status;
                        } catch (e) {
                            out[k] = 'BLOCKED';
                        }
                    }
                    return out;
                })()""",
            )
            r_val = dict(redir_probe["value"] or {})
            assert r_val["meta"] in {"BLOCKED", "HTTP_403"}
            assert r_val["port"] in {"BLOCKED", "HTTP_403"}
            assert forbidden_counts["ANY"] == 0
            assert any(
                not e["allowed"] and e["request_kind"] == "redirect" for e in enforcer.audit_log
            )

            # 3. Bound actions: FILL_INPUT then CLICK_SUBMIT (BR-05)
            snap3, _ = session.extract_page_snapshot(read_tool=read_tool)
            input_el = next(el for el in snap3.elements if el.tag == "input")
            btn_el = next(el for el in snap3.elements if el.tag == "button")

            fill_prop = BrowserActionProposal(
                element_ref=input_el.ref,
                action_kind="FILL_INPUT",
                input_value="Invoice #9001",
                expected_label="Payment Memo",
                expected_amount="$42.00",
            )
            fill_res = session.execute_bound_action(
                fill_prop,
                operation_id=f"op_fill_{browser_mode}",
                read_tool=read_tool,
            )
            assert fill_res.operation_state == "SUCCEEDED"

            # Precondition drift: if expected_amount mismatches live page amount ($42.00 != $99.00)
            drift_prop = BrowserActionProposal(
                element_ref=btn_el.ref,
                action_kind="CLICK_SUBMIT",
                input_value=None,
                expected_label="Confirm Payment",
                expected_amount="$99.00",
            )
            with pytest.raises(PermissionError, match="BROWSER_PRECONDITION_DRIFT"):
                session.execute_bound_action(
                    drift_prop,
                    operation_id=f"op_drift_{browser_mode}",
                    read_tool=read_tool,
                )
            assert app_state["POST"] == 0

            # Approved CLICK_SUBMIT allows 1 POST and blocks the 2nd unapproved POST
            click_prop = BrowserActionProposal(
                element_ref=btn_el.ref,
                action_kind="CLICK_SUBMIT",
                input_value=None,
                expected_label="Confirm Payment",
                expected_amount="$42.00",
            )
            click_res = session.execute_bound_action(
                click_prop,
                operation_id=f"op_click_{browser_mode}",
                read_tool=read_tool,
            )
            assert click_res.operation_state == "SUCCEEDED"
            assert app_state["POST"] == 1
            assert app_state["post_bodies"] == [("/submit", "memo=Invoice%20%239001")]

            # 4. Timeout after click enters UNKNOWN + RECONCILING without second click
            unknown_res = session.execute_bound_action(
                click_prop,
                operation_id=f"op_unknown_{browser_mode}",
                read_tool=read_tool,
                simulate_timeout_after_dispatch=True,
            )
            assert unknown_res.operation_state == "UNKNOWN"
            assert unknown_res.task_state == "RECONCILING"
            assert unknown_res.second_click_permitted is False
            assert unknown_res.page_text_can_clear_unknown is False
        finally:
            closed = session.close()
            assert closed["closed"] is True
            assert closed["residual_pids"] == ()
    finally:
        app_srv.shutdown()
        app_srv.server_close()
        forbidden_srv.shutdown()
        forbidden_srv.server_close()


class _ScriptedBrowserModel(ModelTransport):
    def __init__(
        self,
        budget: RequestBudget,
        responses: list[list[Any]],
        call_counter: list[int],
    ) -> None:
        self._budget = budget
        self._responses = responses
        self._counter = call_counter

    async def generate(self, request: ModelRequest) -> ModelResponse:
        self._budget.reserve(request.request_id, request.reserved_cost_units)
        idx = self._counter[0]
        self._counter[0] += 1
        blocks = tuple(self._responses[min(idx, len(self._responses) - 1)])
        self._budget.settle(request.request_id, 16, 16)
        return ModelResponse(blocks, 16, 16, False)

    async def cancel(self, request_id: str) -> None:
        return None

    async def close(self) -> None:
        return None


def test_br04_br05_agent_runtime_browser_open_and_act_with_unknown_reconciliation(
    local_api_env: Any,
    tmp_path: Path,
) -> None:
    (
        app_srv,
        app_port,
        app_state,
        forbidden_srv,
        _,
        _,
    ) = _start_interactive_browser_test_servers()
    try:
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
            runtime_epoch="ep_rt_browser",
            state_path=tmp_path / "sup_rt.json",
        )
        session = mgr.launch_verified_dual_mode_session(
            task_id="tsk_rt_br",
            operation_id="op_rt_init",
            attempt_id="att_rt_init",
            profile_name="rt_profile",
            browser_mode="managed_chromium",
            enforcer=enforcer,
            supervisor=sup,
        )
        try:
            adapter = DualModeBrowserToolAdapter(
                session,
                simulate_timeout_after_dispatch=True,
            )
            state = service(local_api_env)
            apply_config(state, mode="CONNECTED", mcp_enabled=False, workspace_tools="READ")
            writer = state.writer

            target_url = f"http://127.0.0.1:{app_port}/checkout"
            call_counter = [0]

            def _dynamic_model_factory(
                cfg: dict[str, Any], budget: RequestBudget
            ) -> ModelTransport:
                del cfg
                snap = adapter.last_snapshot
                btn_idx = 1
                page_id = "page_1"
                frame_id = "main_frame"
                rev = 1
                origin = f"http://127.0.0.1:{app_port}"
                if snap is not None:
                    page_id = snap.page_id
                    frame_id = snap.frame_id
                    rev = snap.snapshot_revision
                    origin = snap.final_origin
                    for el in snap.elements:
                        if el.tag == "button":
                            btn_idx = el.ref.element_index
                            break
                responses: list[list[Any]] = [
                    [
                        ToolCall(
                            "call_br_open",
                            "browser.open",
                            canonicalize({"url": target_url}),
                        )
                    ],
                    [
                        ToolCall(
                            "call_br_act",
                            "browser.act",
                            canonicalize(
                                {
                                    "page_id": page_id,
                                    "frame_id": frame_id,
                                    "snapshot_revision": rev,
                                    "final_origin": origin,
                                    "element_index": btn_idx,
                                    "tag": "button",
                                    "action_kind": "CLICK_SUBMIT",
                                    "expected_label": "Confirm Payment",
                                    "expected_amount": "$42.00",
                                }
                            ),
                        )
                    ],
                    [Text("Done")],
                ]
                return _ScriptedBrowserModel(budget, responses, call_counter)

            runtime = AgentRuntime(
                state=state,
                tasks=local_api_env[3],
                operations=local_api_env[4],
                dispatcher=local_api_env[5],
                artifacts=local_api_env[0]._artifacts,
                registry=local_api_env[0]._registry,
                workspace=tmp_path,
                runtime_epoch="ep_1",
                model_factory=_dynamic_model_factory,
                tool=None,
                browser_tool=adapter,
            )
            routes = ClientRoutes(state, runtime)
            local_api_env[0]._client = routes
            try:
                task_id = submit(local_api_env, goal="Open checkout and submit payment")
                runtime.start(task_id)

                wait_for(
                    lambda: local_api_env[3].snapshot(local_api_env[1], task_id)["state"]
                    == "WAITING_APPROVAL"
                )

                # Verify browser.open recorded POLICY_ALLOW Operation + Artifact
                open_op_row = writer.read(
                    lambda db: db.execute(
                        "SELECT operation_id, state, authorization_kind, result_artifact_id "
                        "FROM operations WHERE task_id=? AND tool_id='browser.open'",
                        (task_id,),
                    ).fetchone()
                )
                assert open_op_row is not None
                assert open_op_row[1] == "SUCCEEDED"
                assert open_op_row[2] == "POLICY_ALLOW"
                assert open_op_row[3] is not None

                # Verify browser.act proposed APPROVAL and ClientRoutes returns browser_act_preview
                apr_res = local_api_env[0].handle(
                    ApiRequest("GET", "/v1/client/approvals", headers=_headers(local_api_env[7]))
                )
                assert apr_res.status_code == 200
                items = apr_res.json()["approvals"]
                pending = [i for i in items if i["task_id"] == task_id and i["status"] == "PENDING"]
                assert len(pending) == 1
                act_op_id = str(pending[0]["operation_id"])
                approval_id = str(pending[0]["approval_id"])
                br_preview = pending[0]["browser_act_preview"]
                assert br_preview["action_kind"] == "CLICK_SUBMIT"
                assert br_preview["expected_label"] == "Confirm Payment"
                assert br_preview["expected_amount"] == "$42.00"

                preview_art = writer.read(
                    lambda db: db.execute(
                        "SELECT object_id FROM artifact_refs "
                        "WHERE operation_id=? AND purpose='browser-target-highlight-preview'",
                        (act_op_id,),
                    ).fetchone()
                )
                assert preview_art is not None

                # Approve browser.act; simulated timeout enters UNKNOWN + RECONCILING
                ch = (
                    local_api_env[0]
                    .handle(
                        ApiRequest(
                            "POST",
                            f"/v1/approvals/{approval_id}/challenge",
                            headers=_headers(local_api_env[7]),
                            body="{}",
                        )
                    )
                    .json()
                )
                dec_res = local_api_env[0].handle(
                    ApiRequest(
                        "POST",
                        f"/v1/approvals/{approval_id}/decide",
                        headers=_headers(local_api_env[7]),
                        body=json.dumps(
                            {
                                "decision": "APPROVE",
                                "nonce": ch["nonce"],
                                "expected_binding_hash": pending[0]["binding_hash"],
                                "expected_version": pending[0]["version"],
                                "expected_preview_hash": pending[0]["preview_hash"],
                            }
                        ),
                    )
                )
                assert dec_res.status_code == 200

                wait_for(
                    lambda: local_api_env[3].snapshot(local_api_env[1], task_id)["state"]
                    == "RECONCILING"
                )

                final_op = writer.read(
                    lambda db: db.execute(
                        "SELECT state FROM operations WHERE operation_id=?",
                        (act_op_id,),
                    ).fetchone()
                )
                assert final_op is not None and final_op[0] == "UNKNOWN"
                # Exactly 1 POST occurred; no automatic retry happened
                assert app_state["POST"] == 1
            finally:
                runtime.close()
        finally:
            session.close()
    finally:
        app_srv.shutdown()
        app_srv.server_close()
        forbidden_srv.shutdown()
        forbidden_srv.server_close()
