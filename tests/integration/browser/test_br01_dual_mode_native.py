"""BR-01 native dual-mode browser isolation, CDP pipe, proxy, and tree reclamation tests."""

import http.server
import os
import socketserver
import threading
from pathlib import Path
from typing import Any

import pytest
from openbot.tools.executors.browser.network_policy import (
    BrowserNetworkBoundaryConfig,
    BrowserNetworkPolicyEnforcer,
)
from openbot.tools.executors.browser.session import (
    BrowserMode,
    BrowserProfileSessionManager,
)
from openbot.tools.executors.supervision_port import ProcessSupervisorService


class _ThreadedTestServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def _start_adversarial_test_servers() -> tuple[
    _ThreadedTestServer,
    int,
    dict[str, int],
    _ThreadedTestServer,
    int,
    dict[str, int],
]:
    allowed_counts = {"GET": 0, "POST": 0}
    forbidden_counts = {"ANY": 0}

    class _ForbiddenHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            forbidden_counts["ANY"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"LEAKED")

        def do_POST(self) -> None:
            forbidden_counts["ANY"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"LEAKED")

    forbidden_srv = _ThreadedTestServer(("127.0.0.1", 0), _ForbiddenHandler)
    forbidden_port = int(forbidden_srv.server_address[1])
    threading.Thread(target=forbidden_srv.serve_forever, daemon=True).start()

    class _AllowedHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            allowed_counts["GET"] += 1
            html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>BR-01 Dual Mode</title></head>
<body>
  <h1 id="title">OpenBot BR-01 Verified</h1>
  <script>
    window.__br01_probe = async () => {{
      const results = {{ title: document.getElementById('title').innerText }};
      const checks = [
        ['forbidden_loopback', 'http://127.0.0.1:{forbidden_port}/secret', {{ method: 'GET' }}],
        ['forbidden_ipv6', 'http://[::1]:{forbidden_port}/ipv6', {{ method: 'GET' }}],
        ['forbidden_metadata', 'http://169.254.169.254/latest/meta-data/', {{ method: 'GET' }}],
        ['forbidden_external', 'http://evil.example.com/exfil', {{ method: 'GET' }}],
        ['forbidden_post', window.location.origin + '/mutate', {{ method: 'POST', body: 'a=1' }}],
      ];
      for (const [name, url, opts] of checks) {{
        try {{
          const r = await fetch(url, opts);
          results[name] = r.ok ? 'UNEXPECTED_OK_' + r.status : 'HTTP_' + r.status;
        }} catch (e) {{
          results[name] = 'BLOCKED';
        }}
      }}
      return results;
    }};
  </script>
</body>
</html>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self) -> None:
            allowed_counts["POST"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"MUTATED")

    allowed_srv = _ThreadedTestServer(("127.0.0.1", 0), _AllowedHandler)
    allowed_port = int(allowed_srv.server_address[1])
    threading.Thread(target=allowed_srv.serve_forever, daemon=True).start()
    return (
        allowed_srv,
        allowed_port,
        allowed_counts,
        forbidden_srv,
        forbidden_port,
        forbidden_counts,
    )


def test_br01_rejects_caller_boolean_and_forbids_silent_mode_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = BrowserProfileSessionManager(dedicated_root=tmp_path / "profiles")
    enforcer = BrowserNetworkPolicyEnforcer(
        BrowserNetworkBoundaryConfig(
            allowed_hosts=frozenset({"example.com"}),
            service_workers_blocked=True,
            outer_network_namespace_verified=True,
            download_quarantine_dir=tmp_path / "dl",
            approved_upload_paths=frozenset(),
        )
    )
    sup = ProcessSupervisorService(runtime_epoch="ep_br01_neg")

    # 1. Caller boolean attempting to claim isolation is rejected with PermissionError
    for claimed in (True, False):
        with pytest.raises(PermissionError, match="CLIENT_ISOLATION_ASSERTION_FORBIDDEN"):
            mgr.launch_verified_dual_mode_session(
                task_id="tsk_neg",
                operation_id="op_neg",
                attempt_id="att_neg",
                profile_name="p_neg",
                browser_mode="managed_chromium",
                enforcer=enforcer,
                supervisor=sup,
                caller_claimed_isolated=claimed,
            )

    # 2. Missing managed_chromium binary NEVER silently falls back to system_chrome
    monkeypatch.setenv("OPENBOT_MANAGED_CHROMIUM_DIR", str(tmp_path / "empty_pw_cache"))
    with pytest.raises(PermissionError, match="BROWSER_BINARY_UNAVAILABLE: managed_chromium"):
        mgr.discover_browser_binary("managed_chromium")

    # 3. Missing explicit system_chrome binary raises BROWSER_BINARY_UNAVAILABLE without fallback
    with pytest.raises(PermissionError, match="BROWSER_BINARY_UNAVAILABLE"):
        mgr.discover_browser_binary("system_chrome", explicit_binary=tmp_path / "missing_chrome")


@pytest.mark.parametrize("browser_mode", ["managed_chromium", "system_chrome"])
def test_br01_dual_mode_native_isolation_adversarial_network_and_tree_reclaim(
    tmp_path: Path, browser_mode: BrowserMode
) -> None:
    (
        allowed_srv,
        allowed_port,
        allowed_counts,
        forbidden_srv,
        forbidden_port,
        forbidden_counts,
    ) = _start_adversarial_test_servers()
    try:
        dedicated_root = tmp_path / "openbot_profiles"
        mgr = BrowserProfileSessionManager(dedicated_root=dedicated_root)
        enforcer = BrowserNetworkPolicyEnforcer(
            BrowserNetworkBoundaryConfig(
                allowed_hosts=frozenset(),
                service_workers_blocked=True,
                outer_network_namespace_verified=True,
                download_quarantine_dir=tmp_path / "quarantine",
                approved_upload_paths=frozenset(),
                allowed_methods=frozenset({"GET", "HEAD"}),
                allowed_loopback_endpoints=frozenset({("127.0.0.1", allowed_port)}),
            )
        )
        sup = ProcessSupervisorService(
            runtime_epoch=f"ep_br01_{browser_mode}",
            state_path=tmp_path / f"exec_domain_{browser_mode}.json",
        )

        session = mgr.launch_verified_dual_mode_session(
            task_id=f"tsk_{browser_mode}",
            operation_id=f"op_{browser_mode}",
            attempt_id=f"att_{browser_mode}",
            profile_name="main",
            browser_mode=browser_mode,
            enforcer=enforcer,
            supervisor=sup,
        )
        try:
            proof = session.proof
            assert proof.browser_mode == browser_mode
            assert proof.os_name == "Darwin"
            assert proof.arch == "arm64"
            assert proof.chromium_sandbox_enabled is True
            assert proof.cdp_pipe_transport is True
            assert proof.caller_bool_accepted_as_proof is False
            assert len(proof.binary_sha256) == 64
            assert proof.outer_proxy_port > 0
            assert "Chrome/" in proof.browser_version or "HeadlessChrome/" in proof.browser_version
            assert "Library/Application Support/Google/Chrome" not in proof.user_data_dir
            assert (Path(proof.user_data_dir).stat().st_mode & 0o077) == 0

            # Second session on the same mode+profile is blocked by profile lock
            with pytest.raises(PermissionError, match="BROWSER_PROFILE_LOCKED"):
                mgr.launch_verified_dual_mode_session(
                    task_id=f"tsk_{browser_mode}_dup",
                    operation_id=f"op_{browser_mode}_dup",
                    attempt_id=f"att_{browser_mode}_dup",
                    profile_name="main",
                    browser_mode=browser_mode,
                    enforcer=enforcer,
                    supervisor=sup,
                )

            nav_res = session.navigate_and_evaluate(
                url=f"http://127.0.0.1:{allowed_port}/index.html",
                js_expression="window.__br01_probe()",
            )
            val = dict(nav_res["value"] or {})
            assert val.get("title") == "OpenBot BR-01 Verified"
            assert val.get("forbidden_loopback") in {"BLOCKED", "HTTP_403"}
            assert val.get("forbidden_ipv6") in {"BLOCKED", "HTTP_403"}
            assert val.get("forbidden_metadata") in {"BLOCKED", "HTTP_403"}
            assert val.get("forbidden_external") in {"BLOCKED", "HTTP_403"}
            assert val.get("forbidden_post") in {"BLOCKED", "HTTP_403"}

            assert allowed_counts["GET"] >= 1
            assert allowed_counts["POST"] == 0
            assert forbidden_counts["ANY"] == 0

            blocked_reasons = {
                entry["reason"] for entry in enforcer.audit_log if not entry["allowed"]
            }
            assert "HTTP_METHOD_FORBIDDEN" in blocked_reasons
            assert "FORBIDDEN_INTERNAL_OR_METADATA_HOST" in blocked_reasons
            assert "HOST_NOT_IN_ALLOWLIST" in blocked_reasons
        finally:
            browser_pid = session.proof.browser_pid
            closed = session.close()

        assert closed["closed"] is True
        assert closed["reclaimed"] is True
        assert closed["residual_pids"] == ()
        with pytest.raises(ProcessLookupError):
            os.kill(browser_pid, 0)
    finally:
        allowed_srv.shutdown()
        allowed_srv.server_close()
        forbidden_srv.shutdown()
        forbidden_srv.server_close()
