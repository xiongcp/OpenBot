"""R04/R07: synthetic engine and local TLS boundary regressions, not GA qualification."""

import base64
import http.server
import json
import ssl
import subprocess
import threading

import pytest
from openbot.tools.executors.browser.network_policy import (
    BrowserLoopbackBoundaryProxy,
    BrowserNetworkBoundaryConfig,
    BrowserNetworkPolicyEnforcer,
)
from openbot.tools.executors.browser.session import DualModeCdpBrowserWorkSession
from openbot.tools.executors.sandbox import ContainerOwnership
from openbot.tools.executors.supervision_port import ProcessSupervisorService
from openbot.tools.mcp.container_executor import ContainerIntentLedger


def test_missing_or_legacy_empty_domain_is_not_isolation_proof(tmp_path):
    path = tmp_path / "domain.json"
    sup = ProcessSupervisorService(runtime_epoch="new", state_path=path)
    assert not sup.verify_and_isolate_epoch().old_domain_isolated
    path.write_text('{"workers": []}')
    path.chmod(0o600)
    assert not sup.verify_and_isolate_epoch().old_domain_isolated


def test_container_id_without_engine_cannot_be_reclaimed(tmp_path):
    sup = ProcessSupervisorService(runtime_epoch="old", state_path=tmp_path / "domain.json")
    sup.register_worker(
        worker_id="w",
        operation_id="op",
        attempt_id="att",
        pid=0,
        pgid=0,
        process_start_token="synthetic",
        container_id="owned_container",
    )
    assert not sup.verify_and_isolate_epoch().old_domain_isolated
    assert "owned_container" in sup.verify_and_isolate_epoch().unreclaimed_containers


def test_ledger_requires_actual_reclaim_receipt(tmp_path):
    ledger = ContainerIntentLedger(tmp_path / "intents.json")
    ledger.record_intent(
        container_name="owned", ownership=ContainerOwnership("p", "o", "a", "e"), tool_id="read"
    )
    with pytest.raises(PermissionError, match="RECEIPT_REQUIRED"):
        ledger.mark_reclaimed("owned")
    assert "owned" in ledger.pending_intents()


def test_spawn_intent_is_durable_and_unbound_intent_blocks_recovery(tmp_path):
    path = tmp_path / "domain.json"
    sup = ProcessSupervisorService(runtime_epoch="old", state_path=path)
    sup.initialize_fresh_domain()
    sup.record_spawn_intent(worker_id="w", operation_id="o", attempt_id="a")
    assert "w" in json.loads(path.read_text())["spawn_intents"]
    recovered = ProcessSupervisorService(runtime_epoch="new", state_path=path)
    assert not recovered.verify_and_isolate_epoch().old_domain_isolated


@pytest.fixture
def tls_origin(tmp_path):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        [
            "/usr/bin/openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append("GET")
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "https://forbidden.invalid/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "8")
            self.end_headers()
            self.wfile.write(b"TLS_READ")

        def do_POST(self):
            requests.append("POST")
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield (
        f"https://127.0.0.1:{server.server_port}/",
        ssl.create_default_context(cafile=str(cert)),
        requests,
    )
    server.shutdown()
    server.server_close()
    thread.join()


def _proxy(tmp_path, url, context):
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    enforcer = BrowserNetworkPolicyEnforcer(
        BrowserNetworkBoundaryConfig(
            allowed_hosts=frozenset(),
            service_workers_blocked=True,
            outer_network_namespace_verified=False,
            download_quarantine_dir=tmp_path / "downloads",
            approved_upload_paths=frozenset(),
            allowed_loopback_endpoints=frozenset({(parsed.hostname, parsed.port)}),
        )
    )
    return BrowserLoopbackBoundaryProxy(enforcer, tls_context=context)


def test_https_read_and_write_approval_are_enforced_at_outer_boundary(tmp_path, tls_origin):
    url, context, requests = tls_origin
    proxy = _proxy(tmp_path, url, context)
    response = proxy.forward_https_request(url=url, method="GET", headers={}, body=None)
    assert response["responseCode"] == 200
    assert base64.b64decode(response["body"]) == b"TLS_READ"
    with pytest.raises(PermissionError, match="HTTP_METHOD_FORBIDDEN"):
        proxy.forward_https_request(url=url, method="POST", headers={}, body=b"x")
    assert requests == ["GET"]


def test_cdp_https_is_fulfilled_and_unapproved_post_never_reaches_origin(tmp_path, tls_origin):
    url, context, requests = tls_origin
    session = object.__new__(DualModeCdpBrowserWorkSession)
    session._proxy = _proxy(tmp_path, url, context)
    sent = []
    session._send_cdp = lambda method, params, **kw: sent.append((method, params))
    for method in ("GET", "POST"):
        session._handle_cdp_event(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "s",
                "params": {
                    "requestId": method,
                    "resourceType": "Document",
                    "request": {"url": url, "method": method, "headers": {}},
                },
            }
        )
    assert sent[0][0] == "Fetch.fulfillRequest"
    assert base64.b64decode(sent[0][1]["body"]) == b"TLS_READ"
    assert sent[1][0] == "Fetch.failRequest"
    assert requests == ["GET"]


def test_reclaim_rechecks_labels_stop_wait_remove_and_absence(tmp_path):
    from openbot.tools.mcp.container_executor import DockerContainerReclaimer

    ownership = ContainerOwnership("p", "o", "a", "e")
    ledger = ContainerIntentLedger(tmp_path / "intents.json")
    ledger.record_intent(container_name="owned", ownership=ownership, tool_id="read")
    calls = []
    state = {"exists": True, "running": True}

    def engine(args):
        calls.append(args)
        if args[:2] == ["container", "ls"]:
            return b"a" * 64 + b"\n" if state["exists"] else b""
        if args[:2] == ["container", "inspect"]:
            return json.dumps(
                [
                    {
                        "Id": "a" * 64,
                        "Config": {"Labels": ownership.labels()},
                        "State": {"Running": state["running"]},
                    }
                ]
            ).encode()
        if args[:2] == ["container", "stop"]:
            state["running"] = False
            return b""
        if args[:2] == ["container", "wait"]:
            assert not state["running"]
            return b"137\n"
        if args[:2] == ["container", "rm"]:
            assert not state["running"]
            state["exists"] = False
            return b""
        raise AssertionError(args)

    reclaimer = DockerContainerReclaimer(command=engine)
    assert ledger.reclaim_pending(reclaimer) == ("owned",)
    assert not ledger.pending_intents()
    assert [x[1] for x in calls] == ["ls", "inspect", "stop", "wait", "inspect", "rm", "ls"]


def test_reclaimer_preserves_foreign_and_engine_unavailable_intents(tmp_path):
    from openbot.tools.mcp.container_executor import DockerContainerReclaimer

    ledger = ContainerIntentLedger(tmp_path / "intents.json")
    ledger.record_intent(
        container_name="owned", ownership=ContainerOwnership("p", "o", "a", "e"), tool_id="read"
    )

    def foreign(args):
        if args[1] == "ls":
            return b"a" * 64 + b"\n"
        if args[1] == "inspect":
            return json.dumps(
                [{"Id": "a" * 64, "Config": {"Labels": {}}, "State": {"Running": True}}]
            ).encode()
        raise AssertionError("must not mutate foreign container")

    with pytest.raises(PermissionError, match="OWNERSHIP"):
        ledger.reclaim_pending(DockerContainerReclaimer(command=foreign))
    assert "owned" in ledger.pending_intents()


def test_real_worker_survives_parent_exit_and_is_reclaimed_from_durable_identity(tmp_path):
    import os
    import sys

    from openbot.tools.executors.supervision_port import _pid_alive

    state = tmp_path / "domain.json"
    script = f"""
import os, subprocess, sys
from pathlib import Path
from openbot.tools.executors.supervision_port import ProcessSupervisorService
sup = ProcessSupervisorService(runtime_epoch="old", state_path=Path({str(state)!r}))
sup.initialize_fresh_domain()
sup.record_spawn_intent(worker_id="worker", operation_id="op", attempt_id="att")
proc = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
sup.register_worker(
    worker_id="worker", operation_id="op", attempt_id="att",
    pid=proc.pid, pgid=proc.pid, process_start_token="ticket",
)
print(proc.pid, flush=True)
os._exit(0)
"""
    parent = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    pid = int(parent.stdout.strip())
    try:
        assert _pid_alive(pid)
        sup = ProcessSupervisorService(runtime_epoch="new", state_path=state)
        proof = sup.verify_and_isolate_epoch()
        assert proof.old_domain_isolated
        assert not _pid_alive(pid)
    finally:
        if _pid_alive(pid):
            os.kill(pid, 9)


def test_missing_historical_container_ledger_is_not_created(tmp_path):
    with pytest.raises(PermissionError, match="HISTORICAL_CONTAINER_LEDGER_MISSING"):
        ContainerIntentLedger(tmp_path / "missing.json", create_if_missing=False)


def test_https_redirect_is_not_followed_and_untrusted_tls_fails(tmp_path, tls_origin):
    url, context, requests = tls_origin
    proxy = _proxy(tmp_path, url, context)
    result = proxy.forward_https_request(url=url + "redirect", method="GET", headers={}, body=None)
    assert result["responseCode"] == 302
    assert requests == ["GET"]
    untrusted = _proxy(tmp_path, url, ssl.create_default_context())
    with pytest.raises(ssl.SSLCertVerificationError):
        untrusted.forward_https_request(url=url, method="GET", headers={}, body=None)
    assert requests == ["GET"]


def test_https_approved_post_is_one_request_only(tmp_path, tls_origin):
    url, context, requests = tls_origin
    session = object.__new__(DualModeCdpBrowserWorkSession)
    session._proxy = _proxy(tmp_path, url, context)
    session._proxy.enforcer.grant_approved_write_window(
        operation_id="op", allowed_origin=url, method="POST"
    )
    sent = []
    session._send_cdp = lambda method, params, **kw: sent.append((method, params))
    event = {
        "method": "Fetch.requestPaused",
        "params": {
            "requestId": "r",
            "resourceType": "Document",
            "request": {"url": url, "method": "POST", "postData": "fixture", "headers": {}},
        },
    }
    session._handle_cdp_event(event)
    session._handle_cdp_event(event)
    assert [x[0] for x in sent] == ["Fetch.fulfillRequest", "Fetch.failRequest"]
    assert requests == ["POST"]


@pytest.mark.parametrize("mode", ["managed_chromium", "system_chrome"])
def test_native_browser_https_read_and_unapproved_write(tmp_path, tls_origin, monkeypatch, mode):
    import os

    if os.environ.get("OPENBOT_RUN_NATIVE_BROWSER_TESTS") != "1":
        pytest.skip("Native browser gate requires explicit installed-browser test environment")
    from openbot.tools.executors.browser import session as browser_session

    url, context, requests = request.getfixturevalue("tls_origin")
    proxy = _proxy(tmp_path, url, context)
    monkeypatch.setattr(
        browser_session,
        "BrowserLoopbackBoundaryProxy",
        lambda enforcer: BrowserLoopbackBoundaryProxy(enforcer, tls_context=context),
    )
    supervisor = ProcessSupervisorService(runtime_epoch="test", state_path=tmp_path / "domain.json")
    supervisor.initialize_fresh_domain()
    manager = browser_session.BrowserProfileSessionManager(dedicated_root=tmp_path / "profiles")
    session = manager.launch_verified_dual_mode_session(
        task_id="task",
        operation_id="op",
        attempt_id="attempt",
        profile_name="fixture",
        browser_mode=mode,
        enforcer=proxy.enforcer,
        supervisor=supervisor,
    )
    try:
        result = session.navigate_and_evaluate(url=url, js_expression="document.body.innerText")
        assert result["error_text"] is None
        assert "TLS_READ" in result["value"]
        post = session.cdp_call(
            "Runtime.evaluate",
            {
                "expression": (
                "fetch(location.href,{method:'POST',body:'fixture'})"
                ".then(()=> 'SENT').catch(()=> 'BLOCKED')"
            ),
                "awaitPromise": True,
                "returnByValue": True,
            },
            session_id=result["session_id"],
        )
        assert post["result"]["value"] == "BLOCKED"
        assert "POST" not in requests
    finally:
        session.close()
