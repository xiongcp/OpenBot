"""Previously executed loopback-only review probe; saved after execution, not rerun."""
import tempfile
import socket
from pathlib import Path
from openbot.tools.executors.browser.network_policy import BrowserNetworkBoundaryConfig, BrowserNetworkPolicyEnforcer, BrowserLoopbackBoundaryProxy

with tempfile.TemporaryDirectory(prefix='openbot-review-connect-', dir='/private/tmp') as td:
    cfg = BrowserNetworkBoundaryConfig(allowed_hosts=frozenset(), service_workers_blocked=True, outer_network_namespace_verified=True, download_quarantine_dir=Path(td) / 'quarantine', approved_upload_paths=frozenset(), allowed_methods=frozenset({'GET', 'HEAD', 'CONNECT'}), allowed_loopback_endpoints=frozenset({('127.0.0.1', 443)}))
    enforcer = BrowserNetworkPolicyEnforcer(cfg)
    proxy = BrowserLoopbackBoundaryProxy(enforcer)
    port = proxy.start()
    try:
        with socket.create_connection(('127.0.0.1', port)) as conn:
            conn.sendall(b'CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n')
            print('CONNECT explicitly allowed:', conn.recv(8192).split(b'\r\n')[0].decode())
        print('CONNECT audit:', enforcer.audit_log[-1])
    finally:
        proxy.stop()
