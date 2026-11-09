"""Controlled web.fetch tool with EgressGuard, DNS/IP validation, redirect re-check, and bounds."""

import hashlib
import http.client
import ipaddress
import socket
import ssl
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from openbot.policy.egress import EgressGuard, EgressRequest

MAX_WEB_FETCH_BYTES = 65_536
MAX_WEB_FETCH_REDIRECTS = 3
_ALLOWED_CONTENT_PREFIXES = (
    "text/",
    "application/json",
    "application/xml",
    "application/xhtml+xml",
)


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.strip("[]"))
    except ValueError:
        return True
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or str(addr) == "169.254.169.254"
    )


def default_dns_resolver(host: str) -> Sequence[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str) and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    return tuple(ips)


@dataclass(frozen=True, slots=True)
class WebFetchHttpResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes


def default_https_requester(url: str, pinned_ip: str) -> WebFetchHttpResponse:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").strip()
    if parsed.scheme != "https" or not host:
        raise PermissionError("WEB_FETCH_HTTPS_REQUIRED")
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    ctx = ssl.create_default_context()
    raw_sock = socket.create_connection((pinned_ip, port), timeout=10.0)
    tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
    conn = http.client.HTTPSConnection(host, port=port, timeout=10.0, context=ctx)
    conn.sock = tls_sock
    try:
        conn.request(
            "GET",
            path,
            headers={
                "Host": host if parsed.port is None else f"{host}:{port}",
                "User-Agent": "OpenBot-WebFetch/1.0",
                "Accept": "text/plain, text/markdown, text/html, application/json",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        body = resp.read(MAX_WEB_FETCH_BYTES + 4096)
        headers = {str(k): str(v) for k, v in resp.getheaders()}
        return WebFetchHttpResponse(status_code=int(resp.status), headers=headers, body=body)
    finally:
        conn.close()


@dataclass(frozen=True, slots=True)
class WebFetchResult:
    final_url: str
    status_code: int
    content_type: str
    text: str
    sha256: str
    truncated: bool
    redirect_chain: tuple[str, ...]
    provenance_kind: Literal["TAINTED_EXTERNAL"] = "TAINTED_EXTERNAL"
    grants_authority: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_url": self.final_url,
            "status_code": self.status_code,
            "content_type": self.content_type,
            "text": self.text,
            "sha256": self.sha256,
            "truncated": self.truncated,
            "redirect_chain": list(self.redirect_chain),
            "provenance_kind": self.provenance_kind,
            "grants_authority": False,
        }


class WebFetchTool:
    """Bounded web.fetch enforcing EgressGuard, DNS IP validation, and redirect re-verification."""

    def __init__(
        self,
        *,
        egress_guard: EgressGuard | Callable[[], EgressGuard],
        dns_resolver: Callable[[str], Sequence[str]] = default_dns_resolver,
        http_requester: Callable[[str, str], WebFetchHttpResponse] | None = None,
        max_bytes: int = MAX_WEB_FETCH_BYTES,
        max_redirects: int = MAX_WEB_FETCH_REDIRECTS,
    ) -> None:
        self._egress = egress_guard
        self._dns = dns_resolver
        self._requester = http_requester
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects

    def available(self) -> bool:
        return self._requester is not None

    def _resolve_egress(self) -> EgressGuard:
        return self._egress() if callable(self._egress) else self._egress

    def _validate_target(self, url: str, *, task_network_mode: str) -> str:
        decision = self._resolve_egress().evaluate(
            EgressRequest(
                surface="WEB_FETCH",
                task_network_mode=task_network_mode,
                data_class="PUBLIC",
                destination_url=url,
            )
        )
        if decision.decision != "ALLOW":
            raise PermissionError(f"WEB_FETCH_EGRESS_DENIED:{decision.reason_code}")
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if not host:
            raise PermissionError("WEB_FETCH_EGRESS_DENIED:INVALID_DESTINATION_URL")
        resolved_ips = list(self._dns(host))
        if not resolved_ips:
            raise PermissionError("WEB_FETCH_DNS_RESOLUTION_FAILED")
        for ip_str in resolved_ips:
            if _is_forbidden_ip(ip_str):
                raise PermissionError(f"WEB_FETCH_FORBIDDEN_IP:{ip_str}")
        return resolved_ips[0]

    def fetch(self, url: str, *, task_network_mode: str = "CONNECTED") -> WebFetchResult:
        current_url = url
        visited: list[str] = []
        for hop in range(self._max_redirects + 1):
            pinned_ip = self._validate_target(current_url, task_network_mode=task_network_mode)
            visited.append(current_url)
            if self._requester is None:
                raise PermissionError("WEB_FETCH_TRANSPORT_UNCONFIGURED")
            resp = self._requester(current_url, pinned_ip)
            if resp.status_code in {301, 302, 303, 307, 308}:
                if hop >= self._max_redirects:
                    raise PermissionError("WEB_FETCH_TOO_MANY_REDIRECTS")
                loc = resp.headers.get("location") or resp.headers.get("Location")
                if not loc:
                    raise PermissionError("WEB_FETCH_REDIRECT_MISSING_LOCATION")
                current_url = urljoin(current_url, loc)
                continue
            if not (200 <= resp.status_code < 300):
                raise PermissionError(f"WEB_FETCH_HTTP_ERROR:{resp.status_code}")
            ctype = (
                resp.headers.get("content-type") or resp.headers.get("Content-Type") or "text/plain"
            ).lower()
            if not any(ctype.startswith(p) for p in _ALLOWED_CONTENT_PREFIXES):
                raise PermissionError(f"WEB_FETCH_UNSUPPORTED_CONTENT_TYPE:{ctype}")
            raw = resp.body
            if b"\x00" in raw[:4096]:
                raise PermissionError("WEB_FETCH_BINARY_CONTENT_FORBIDDEN")
            truncated = len(raw) > self._max_bytes
            clipped = raw[: self._max_bytes]
            text = clipped.decode("utf-8", "replace")
            return WebFetchResult(
                final_url=current_url,
                status_code=resp.status_code,
                content_type=ctype,
                text=text,
                sha256=hashlib.sha256(clipped).hexdigest(),
                truncated=truncated,
                redirect_chain=tuple(visited),
            )
        raise PermissionError("WEB_FETCH_TOO_MANY_REDIRECTS")
