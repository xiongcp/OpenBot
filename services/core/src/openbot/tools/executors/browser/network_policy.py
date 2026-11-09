"""Browser network, redirect, Service Worker, download, upload, and proxy policy (OB-058, BR-01)."""

import base64
import hashlib
import http.client
import http.server
import ipaddress
import re
import secrets
import shutil
import socket
import socketserver
import ssl
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

MAX_BROWSER_DOWNLOAD_BYTES = 10_485_760
_DANGEROUS_DOWNLOAD_SUFFIXES = frozenset(
    {
        ".app",
        ".pkg",
        ".dmg",
        ".command",
        ".sh",
        ".scpt",
        ".osascript",
        ".exe",
        ".bat",
        ".msi",
        ".dylib",
        ".so",
    }
)

_FORBIDDEN_HOSTS = frozenset(
    {
        "127.0.0.1",
        "::1",
        "[::1]",
        "localhost",
        "0.0.0.0",
        "169.254.169.254",
        "metadata.google.internal",
    }
)


def _is_forbidden_ip(ip_str: str) -> bool:
    cleaned = ip_str.strip().strip("[]")
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return bool(
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
    )


@dataclass(frozen=True, slots=True)
class BrowserNetworkBoundaryConfig:
    allowed_hosts: frozenset[str]
    service_workers_blocked: bool
    outer_network_namespace_verified: bool
    download_quarantine_dir: Path
    approved_upload_paths: frozenset[str]
    allowed_methods: frozenset[str] = frozenset({"GET", "HEAD"})
    allowed_loopback_endpoints: frozenset[tuple[str, int]] = frozenset()


@dataclass(frozen=True, slots=True)
class BrowserQuarantinedDownload:
    download_id: str
    operation_id: str
    approval_id: str
    source_url: str
    suggested_filename: str
    quarantined_path: Path
    size_bytes: int
    sha256: str
    executable_neutralized: bool
    provenance_kind: Literal["TAINTED_EXTERNAL"] = "TAINTED_EXTERNAL"
    auto_execute_permitted: Literal[False] = False


@dataclass(slots=True)
class _ActiveWriteGrant:
    operation_id: str
    allowed_origin: str
    method: str
    expires_monotonic_ms: int
    remaining_cdp: int
    remaining_proxy: int


class BrowserNetworkPolicyEnforcer:
    """Enforce browser navigation/redirect/method/download/upload and Service Worker policy."""

    page_route_alone_is_complete_isolation: Literal[False] = False
    connect_proxy_alone_proves_method_control: Literal[False] = False

    def __init__(self, config: BrowserNetworkBoundaryConfig) -> None:
        # BrowserContext.route / Page.route cannot intercept all Service Worker traffic!
        if not config.service_workers_blocked and not config.outer_network_namespace_verified:
            raise PermissionError(
                "SERVICE_WORKER_BYPASS_RISK: block Service Workers or verify outer isolation"
            )
        self._cfg = config
        self._dl_dir = config.download_quarantine_dir.resolve()
        self._dl_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.Lock()
        self._audit_log: list[dict[str, Any]] = []
        self._write_grants: dict[str, _ActiveWriteGrant] = {}
        self._downloads: dict[str, BrowserQuarantinedDownload] = {}

    def grant_approved_write_window(
        self,
        *,
        operation_id: str,
        allowed_origin: str,
        method: str = "POST",
        max_requests: int = 1,
        ttl_ms: int = 10_000,
    ) -> None:
        if not operation_id or max_requests < 1 or ttl_ms <= 0:
            raise PermissionError("INVALID_BROWSER_WRITE_GRANT")
        parsed = urlsplit(allowed_origin)
        norm_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        now_ms = int(time.monotonic() * 1000)
        with self._lock:
            self._write_grants[operation_id] = _ActiveWriteGrant(
                operation_id=operation_id,
                allowed_origin=norm_origin,
                method=method.upper().strip(),
                expires_monotonic_ms=now_ms + ttl_ms,
                remaining_cdp=max_requests,
                remaining_proxy=max_requests,
            )

    def revoke_write_window(self, operation_id: str) -> None:
        with self._lock:
            self._write_grants.pop(operation_id, None)

    def _consume_write_grant(self, *, request_kind: str, origin: str, method: str) -> str | None:
        now_ms = int(time.monotonic() * 1000)
        is_cdp = request_kind.startswith("cdp_")
        with self._lock:
            for op_id, grant in list(self._write_grants.items()):
                if now_ms >= grant.expires_monotonic_ms:
                    del self._write_grants[op_id]
                    continue
                if grant.allowed_origin == origin and grant.method == method:
                    if is_cdp and grant.remaining_cdp > 0:
                        grant.remaining_cdp -= 1
                        return op_id
                    if not is_cdp and grant.remaining_proxy > 0:
                        grant.remaining_proxy -= 1
                        return op_id
        return None

    @property
    def config(self) -> BrowserNetworkBoundaryConfig:
        return self._cfg

    @property
    def audit_log(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(self._audit_log)

    def _record_audit(
        self,
        *,
        allowed: bool,
        request_kind: str,
        method: str,
        url: str,
        host: str,
        port: int,
        reason: str,
    ) -> None:
        with self._lock:
            self._audit_log.append(
                {
                    "allowed": allowed,
                    "request_kind": request_kind,
                    "method": method,
                    "url": url,
                    "host": host,
                    "port": port,
                    "reason": reason,
                }
            )

    def check_request(
        self,
        *,
        request_kind: str,
        url: str,
        method: str = "GET",
        resolve_dns: bool = False,
    ) -> dict[str, Any]:
        norm_method = method.upper().strip() or "GET"
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            self._record_audit(
                allowed=False,
                request_kind=request_kind,
                method=norm_method,
                url=url,
                host=host,
                port=0,
                reason="INVALID_PORT",
            )
            raise PermissionError(f"Invalid port in {request_kind}: {url}") from exc

        if scheme not in {"https", "http"}:
            self._record_audit(
                allowed=False,
                request_kind=request_kind,
                method=norm_method,
                url=url,
                host=host,
                port=port,
                reason="FORBIDDEN_SCHEME",
            )
            raise PermissionError(f"Forbidden URL scheme '{scheme}' in {request_kind}")

        allowed_methods_upper = {m.upper() for m in self._cfg.allowed_methods}
        req_origin = f"{scheme}://{parsed.netloc.lower()}"
        granted_op_id: str | None = None
        if norm_method not in allowed_methods_upper:
            granted_op_id = self._consume_write_grant(
                request_kind=request_kind,
                origin=req_origin,
                method=norm_method,
            )
            if granted_op_id is None:
                self._record_audit(
                    allowed=False,
                    request_kind=request_kind,
                    method=norm_method,
                    url=url,
                    host=host,
                    port=port,
                    reason="HTTP_METHOD_FORBIDDEN",
                )
                raise PermissionError(f"HTTP_METHOD_FORBIDDEN: '{norm_method}' in {request_kind}")

        loopback_allowed = (host, port) in {
            (h.lower(), int(p)) for h, p in self._cfg.allowed_loopback_endpoints
        }
        if not loopback_allowed:
            if (
                not host
                or host in _FORBIDDEN_HOSTS
                or host.startswith(("10.", "192.168.", "169.254."))
                or _is_forbidden_ip(host)
            ):
                self._record_audit(
                    allowed=False,
                    request_kind=request_kind,
                    method=norm_method,
                    url=url,
                    host=host,
                    port=port,
                    reason="FORBIDDEN_INTERNAL_OR_METADATA_HOST",
                )
                raise PermissionError(
                    f"Forbidden internal/metadata host '{host}' in {request_kind}"
                )
            if host not in {h.lower() for h in self._cfg.allowed_hosts}:
                self._record_audit(
                    allowed=False,
                    request_kind=request_kind,
                    method=norm_method,
                    url=url,
                    host=host,
                    port=port,
                    reason="HOST_NOT_IN_ALLOWLIST",
                )
                raise PermissionError(f"Host '{host}' not in browser allowlist for {request_kind}")
            if resolve_dns:
                try:
                    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                except OSError as exc:
                    self._record_audit(
                        allowed=False,
                        request_kind=request_kind,
                        method=norm_method,
                        url=url,
                        host=host,
                        port=port,
                        reason="DNS_RESOLUTION_FAILED",
                    )
                    raise PermissionError(f"DNS resolution failed for '{host}'") from exc
                for info in infos:
                    resolved_ip = str(info[4][0])
                    if _is_forbidden_ip(resolved_ip):
                        self._record_audit(
                            allowed=False,
                            request_kind=request_kind,
                            method=norm_method,
                            url=url,
                            host=host,
                            port=port,
                            reason=f"DNS_REBIND_OR_INTERNAL_IP:{resolved_ip}",
                        )
                        raise PermissionError(
                            f"Forbidden resolved IP '{resolved_ip}' for '{host}' in {request_kind}"
                        )

        self._record_audit(
            allowed=True,
            request_kind=request_kind,
            method=norm_method,
            url=url,
            host=host,
            port=port,
            reason="ALLOWED",
        )
        return {
            "allowed": True,
            "request_kind": request_kind,
            "method": norm_method,
            "host": host,
            "port": port,
        }

    def validate_download_target(self, *, suggested_filename: str) -> Path:
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(suggested_filename).name).lstrip(".")
        if not safe_name:
            safe_name = "download.bin"
        target = (self._dl_dir / safe_name).resolve()
        if target.parent != self._dl_dir:
            raise PermissionError("Download target escaped quarantine directory")
        return target

    def quarantine_download_bytes(
        self,
        *,
        operation_id: str,
        approval_id: str,
        source_url: str,
        suggested_filename: str,
        content: bytes,
        max_bytes: int = MAX_BROWSER_DOWNLOAD_BYTES,
    ) -> BrowserQuarantinedDownload:
        if not operation_id.strip() or not approval_id.strip():
            raise PermissionError("DOWNLOAD_APPROVAL_REQUIRED")
        self.check_request(
            request_kind="download",
            url=source_url,
            method="GET",
            resolve_dns=False,
        )
        if len(content) > max_bytes:
            raise PermissionError(
                f"DOWNLOAD_QUOTA_EXCEEDED: {len(content)} bytes > {max_bytes} bytes"
            )
        target = self.validate_download_target(suggested_filename=suggested_filename)
        lower_name = target.name.lower()
        neutralized = False
        if any(lower_name.endswith(suf) for suf in _DANGEROUS_DOWNLOAD_SUFFIXES):
            target = (self._dl_dir / f"{target.name}.quarantine").resolve()
            neutralized = True
        if target.exists() and target.is_symlink():
            raise PermissionError("DOWNLOAD_SYMLINK_FORBIDDEN")
        target.write_bytes(content)
        target.chmod(0o600)
        digest = hashlib.sha256(content).hexdigest()
        rec = BrowserQuarantinedDownload(
            download_id="bdl_" + secrets.token_hex(10),
            operation_id=operation_id,
            approval_id=approval_id,
            source_url=source_url,
            suggested_filename=suggested_filename,
            quarantined_path=target,
            size_bytes=len(content),
            sha256=digest,
            executable_neutralized=neutralized,
        )
        with self._lock:
            self._downloads[rec.download_id] = rec
        return rec

    def export_quarantined_download(
        self,
        *,
        download_id: str,
        destination_dir: Path,
        owner_export_approved: bool,
    ) -> Path:
        if not owner_export_approved:
            raise PermissionError("DOWNLOAD_EXPORT_APPROVAL_REQUIRED")
        with self._lock:
            rec = self._downloads.get(download_id)
        if rec is None or not rec.quarantined_path.is_file():
            raise PermissionError("DOWNLOAD_QUARANTINE_RECORD_MISSING")
        raw = rec.quarantined_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != rec.sha256:
            raise PermissionError("DOWNLOAD_QUARANTINE_HASH_MISMATCH")
        dest_root = destination_dir.resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        out_path = (dest_root / rec.quarantined_path.name).resolve()
        if out_path.parent != dest_root:
            raise PermissionError("DOWNLOAD_EXPORT_PATH_ESCAPE")
        shutil.copy2(rec.quarantined_path, out_path)
        out_path.chmod(0o600)
        return out_path

    def validate_upload_path(self, path: Path) -> Path:
        resolved = str(path.resolve())
        if resolved not in self._cfg.approved_upload_paths:
            raise PermissionError(f"UNAPPROVED_UPLOAD_FILE: {resolved}")
        return Path(resolved)


class _ThreadedProxyHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


class BrowserLoopbackBoundaryProxy:
    """Outer loopback HTTP proxy enforcing destination, IP, and method policy for browser trees."""

    def __init__(
        self, enforcer: BrowserNetworkPolicyEnforcer, *, tls_context: ssl.SSLContext | None = None
    ) -> None:
        self._enforcer = enforcer
        self._tls_context = tls_context or ssl.create_default_context()
        if (
            not self._tls_context.check_hostname
            or self._tls_context.verify_mode != ssl.CERT_REQUIRED
        ):
            raise PermissionError("BROWSER_TLS_VERIFICATION_REQUIRED")
        self._server: _ThreadedProxyHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0

    @property
    def port(self) -> int:
        if self._port <= 0:
            raise PermissionError("BrowserLoopbackBoundaryProxy is not started")
        return self._port

    @property
    def enforcer(self) -> BrowserNetworkPolicyEnforcer:
        return self._enforcer

    def launch_flags(self) -> tuple[str, ...]:
        port = self.port
        return (
            f"--proxy-server=http://127.0.0.1:{port}",
            "--proxy-bypass-list=<-loopback>",
            "--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE 127.0.0.1",
            "--disable-quic",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--enforce-webrtc-ip-permission-check",
            "--dns-over-https-mode=off",
        )

    def forward_https_request(
        self, *, url: str, method: str, headers: dict[str, str], body: bytes | None
    ) -> dict[str, Any]:
        """Forward one paused request, with DNS pinning and normal TLS verification.

        Redirects return to Chromium and are intercepted as new requests. No opaque
        tunnel is exposed to the browser or to uninstrumented targets.
        """
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise PermissionError("BROWSER_HTTPS_TARGET_INVALID")
        checked = self._enforcer.check_request(
            request_kind="outer_https", url=url, method=method, resolve_dns=False
        )
        host, port = str(checked["host"]), int(checked["port"])
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        loopback_allowed = (host, port) in self._enforcer.config.allowed_loopback_endpoints
        if not infos or (
            not loopback_allowed and any(_is_forbidden_ip(str(x[4][0])) for x in infos)
        ):
            raise PermissionError("BROWSER_HTTPS_DNS_BOUNDARY")
        if body is not None and len(body) > MAX_BROWSER_DOWNLOAD_BYTES:
            raise PermissionError("BROWSER_REQUEST_TOO_LARGE")
        family, socktype, proto, _, address = infos[0]
        raw = socket.socket(family, socktype, proto)
        raw.settimeout(5.0)
        conn = http.client.HTTPSConnection(host, port, context=self._tls_context, timeout=5.0)
        try:
            raw.connect(address)
            conn.sock = self._tls_context.wrap_socket(raw, server_hostname=host)
            clean_headers = {
                k: v
                for k, v in headers.items()
                if k.lower()
                not in {
                    "host",
                    "connection",
                    "proxy-connection",
                    "proxy-authorization",
                    "transfer-encoding",
                    "content-length",
                    "upgrade",
                }
            }
            clean_headers["Connection"] = "close"
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            conn.request(method, path, body=body, headers=clean_headers)
            response = conn.getresponse()
            payload = response.read(MAX_BROWSER_DOWNLOAD_BYTES + 1)
            if len(payload) > MAX_BROWSER_DOWNLOAD_BYTES:
                raise PermissionError("BROWSER_RESPONSE_TOO_LARGE")
            if response.status == 101:
                raise PermissionError("BROWSER_PROTOCOL_UPGRADE_FORBIDDEN")
            response_headers = [
                {"name": k, "value": v}
                for k, v in response.getheaders()
                if k.lower()
                not in {"connection", "transfer-encoding", "content-length", "keep-alive"}
            ]
            response_headers.append({"name": "Content-Length", "value": str(len(payload))})
            return {
                "responseCode": response.status,
                "responseHeaders": response_headers,
                "body": base64.b64encode(payload).decode("ascii"),
            }
        finally:
            conn.close()
            raw.close()

    def start(self) -> int:
        if self._server is not None:
            return self._port
        enforcer = self._enforcer

        class _ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle_proxy_http(self) -> None:
                target_url = self.path
                try:
                    checked = enforcer.check_request(
                        request_kind="outer_proxy",
                        url=target_url,
                        method=self.command,
                        resolve_dns=True,
                    )
                except PermissionError as exc:
                    body = f"OPENBOT_NETWORK_POLICY_BLOCKED: {exc}".encode()
                    self.send_response(403)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(body)
                    self.close_connection = True
                    return

                parsed = urlsplit(target_url)
                host = str(checked["host"])
                port = int(checked["port"])
                req_path = parsed.path or "/"
                if parsed.query:
                    req_path = f"{req_path}?{parsed.query}"
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                req_body = self.rfile.read(content_len) if content_len > 0 else None
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in {"proxy-connection", "connection", "keep-alive"}
                }
                fwd_headers["Connection"] = "close"
                conn = http.client.HTTPConnection(host, port, timeout=5.0)
                try:
                    conn.request(self.command, req_path, body=req_body, headers=fwd_headers)
                    resp = conn.getresponse()
                    resp_body = resp.read()
                    if resp.status in {301, 302, 303, 307, 308}:
                        loc = resp.getheader("Location")
                        if loc:
                            redir_url = urljoin(target_url, loc)
                            redir_method = "GET" if resp.status in {301, 302, 303} else self.command
                            try:
                                enforcer.check_request(
                                    request_kind="redirect",
                                    url=redir_url,
                                    method=redir_method,
                                    resolve_dns=True,
                                )
                            except PermissionError as exc:
                                body = f"OPENBOT_REDIRECT_POLICY_BLOCKED: {exc}".encode()
                                self.send_response(403)
                                self.send_header("Content-Type", "text/plain; charset=utf-8")
                                self.send_header("Content-Length", str(len(body)))
                                self.send_header("Connection", "close")
                                self.end_headers()
                                if self.command != "HEAD":
                                    self.wfile.write(body)
                                self.close_connection = True
                                return
                    self.send_response(resp.status)
                    for hk, hv in resp.getheaders():
                        if hk.lower() in {
                            "transfer-encoding",
                            "connection",
                            "keep-alive",
                            "content-length",
                        }:
                            continue
                        self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(resp_body)
                    self.close_connection = True
                except Exception as exc:
                    err_bytes = f"OPENBOT_UPSTREAM_ERROR: {exc}".encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(err_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(err_bytes)
                    self.close_connection = True
                finally:
                    conn.close()

            def do_GET(self) -> None:
                self._handle_proxy_http()

            def do_HEAD(self) -> None:
                self._handle_proxy_http()

            def do_POST(self) -> None:
                self._handle_proxy_http()

            def do_PUT(self) -> None:
                self._handle_proxy_http()

            def do_DELETE(self) -> None:
                self._handle_proxy_http()

            def do_PATCH(self) -> None:
                self._handle_proxy_http()

            def do_OPTIONS(self) -> None:
                self._handle_proxy_http()

            def handle(self) -> None:
                try:
                    super().handle()
                except (ConnectionResetError, BrokenPipeError):
                    self.close_connection = True

            def do_CONNECT(self) -> None:
                # HTTPS CONNECT cannot inspect inner HTTP methods without TLS termination;
                # reject raw CONNECT unless target host is allowed AND method is verified via CDP.
                host_port = self.path
                host, _, port_str = host_port.partition(":")
                fake_url = f"https://{host}:{port_str or '443'}/"
                try:
                    enforcer.check_request(
                        request_kind="outer_proxy_connect",
                        url=fake_url,
                        method="CONNECT",
                        resolve_dns=True,
                    )
                except PermissionError as exc:
                    body = f"OPENBOT_CONNECT_BLOCKED: {exc}".encode()
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    self.close_connection = True
                    return
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

        self._server = _ThreadedProxyHTTPServer(("127.0.0.1", 0), _ProxyHandler)
        self._port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"openbot-browser-proxy-{self._port}",
            daemon=True,
        )
        self._thread.start()
        return self._port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._port = 0
