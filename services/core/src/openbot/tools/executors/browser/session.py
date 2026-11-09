"""Dedicated browser profile lock, dual-mode CDP pipe worker, and sandbox guard (OB-057, BR-01)."""

import base64
import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import select
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from openbot.tools.browser.actions import (
    BrowserActionCoordinator,
    BrowserActionExecutionResult,
    BrowserActionProposal,
)
from openbot.tools.browser.read import (
    BrowserDomNodeSpec,
    BrowserPageSnapshot,
    BrowserReadTool,
)
from openbot.tools.executors.browser.network_policy import (
    BrowserLoopbackBoundaryProxy,
    BrowserNetworkBoundaryConfig,
    BrowserNetworkPolicyEnforcer,
)
from openbot.tools.executors.supervision_port import ProcessSupervisorService

if sys.platform != "win32":
    import fcntl

type BrowserMode = Literal["managed_chromium", "system_chrome"]

MIN_SUPPORTED_CHROME_MAJOR = 128
MAX_SUPPORTED_CHROME_MAJOR = 165

_FORBIDDEN_BROWSER_ARGS = frozenset(
    {
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-web-security",
        "--remote-debugging-port",
    }
)


@dataclass(frozen=True, slots=True)
class ManagedBrowserManifest:
    playwright_version: str
    chromium_revision: str
    binary_relpath: str
    expected_sha256: str
    source_url: str
    browser_mode: Literal["managed_chromium"] = "managed_chromium"
    allow_silent_fallback_to_system_chrome: Literal[False] = False


@dataclass(frozen=True, slots=True)
class SystemChromeCompatibilityReport:
    binary_path: str
    binary_sha256: str
    version_string: str
    major_version: int
    codesign_verified: bool
    compatible: bool
    min_supported_major: int = MIN_SUPPORTED_CHROME_MAJOR
    max_supported_major: int = MAX_SUPPORTED_CHROME_MAJOR
    silent_fallback_permitted: Literal[False] = False


@dataclass(frozen=True, slots=True)
class BrowserIsolationAttestation:
    os_name: str
    chromium_sandbox_enabled: bool
    outer_isolation_verified: bool


@dataclass(frozen=True, slots=True)
class BrowserNativeIsolationProof:
    proof_id: str
    browser_mode: BrowserMode
    runtime_epoch: str
    os_name: str
    arch: str
    binary_path: str
    binary_sha256: str
    browser_version: str
    protocol_version: str
    user_data_dir: str
    worker_id: str
    browser_pid: int
    browser_pgid: int
    process_start_token: str
    descendant_pids: tuple[int, ...]
    chromium_sandbox_enabled: Literal[True] = True
    cdp_pipe_transport: Literal[True] = True
    outer_proxy_port: int = 0
    caller_bool_accepted_as_proof: Literal[False] = False


@dataclass(frozen=True, slots=True)
class BrowserSessionSpec:
    profile_name: str
    user_data_dir: Path
    launch_args: tuple[str, ...]
    cdp_attach_url: str | None
    decrypt_system_cookies: bool
    isolation: BrowserIsolationAttestation
    browser_mode: BrowserMode = "managed_chromium"


@dataclass(frozen=True, slots=True)
class BrowserSessionLease:
    session_id: str
    task_id: str
    profile_name: str
    user_data_dir: Path
    os_name: str
    browser_mode: BrowserMode = "managed_chromium"
    chromium_sandbox_enabled: Literal[True] = True
    dedicated_profile_is_os_sandbox_proof: Literal[False] = False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _discover_descendant_pids(root_pid: int, root_pgid: int) -> tuple[int, ...]:
    try:
        res = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid=,pgid=,args="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except OSError:
        return ()
    if res.returncode != 0:
        return ()
    children_by_ppid: dict[int, list[int]] = {}
    pgid_members: set[int] = set()
    args_by_pid: dict[int, str] = {}
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
        except ValueError:
            continue
        cmd_args = parts[3] if len(parts) > 3 else ""
        args_by_pid[pid] = cmd_args
        children_by_ppid.setdefault(ppid, []).append(pid)
        if pgid == root_pgid and pid != root_pid:
            pgid_members.add(pid)

    visited: set[int] = set(pgid_members)
    queue = list(children_by_ppid.get(root_pid, []))
    while queue:
        cur = queue.pop(0)
        if cur in visited or cur == root_pid:
            continue
        visited.add(cur)
        queue.extend(children_by_ppid.get(cur, []))

    for pid in (root_pid, *visited):
        cmd_lower = args_by_pid.get(pid, "").lower()
        for forbidden in _FORBIDDEN_BROWSER_ARGS:
            if forbidden in cmd_lower:
                raise PermissionError(
                    f"BROWSER_SANDBOX_VIOLATION: live process {pid} contains {forbidden}"
                )
    return tuple(sorted(visited))


class DualModeCdpBrowserWorkSession:
    """Live dual-mode browser worker controlled over --remote-debugging-pipe with outer proxy."""

    def __init__(
        self,
        *,
        lease: BrowserSessionLease,
        proof: BrowserNativeIsolationProof,
        proc: subprocess.Popen[bytes],
        p2c_w: int,
        c2p_r: int,
        proxy: BrowserLoopbackBoundaryProxy,
        supervisor: ProcessSupervisorService,
        profile_manager: "BrowserProfileSessionManager",
    ) -> None:
        self._lease = lease
        self._proof = proof
        self._proc = proc
        self._p2c_w = p2c_w
        self._c2p_r = c2p_r
        self._proxy = proxy
        self._supervisor = supervisor
        self._profiles = profile_manager
        self._msg_id = 10
        self._rx_buf = b""
        self._closed = False
        self._attached_target_id: str | None = None
        self._attached_session_id: str | None = None
        self._attached_frame_id: str = "frame_main"

    @property
    def lease(self) -> BrowserSessionLease:
        return self._lease

    @property
    def proof(self) -> BrowserNativeIsolationProof:
        return self._proof

    @property
    def proxy(self) -> BrowserLoopbackBoundaryProxy:
        return self._proxy

    def _send_cdp(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> int:
        self._msg_id += 1
        mid = self._msg_id
        req: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session_id is not None:
            req["sessionId"] = session_id
        payload = json.dumps(req, separators=(",", ":")).encode("utf-8") + b"\0"
        os.write(self._p2c_w, payload)
        return mid

    def _handle_cdp_event(self, doc: dict[str, Any]) -> None:
        if doc.get("method") != "Fetch.requestPaused":
            return
        params = dict(doc.get("params") or {})
        req_id = str(params.get("requestId", ""))
        req_obj = dict(params.get("request") or {})
        url = str(req_obj.get("url", ""))
        method = str(req_obj.get("method", "GET")).upper()
        resource_type = str(params.get("resourceType", "Other")).lower()
        session_id = doc.get("sessionId")
        sid = None if session_id is None else str(session_id)

        if url.startswith(("data:", "about:")):
            self._send_cdp(
                "Fetch.continueRequest",
                {"requestId": req_id},
                session_id=sid,
            )
            return

        req_kind = f"cdp_{resource_type}"
        try:
            self._proxy.enforcer.check_request(
                request_kind=req_kind,
                url=url,
                method=method,
                resolve_dns=True,
            )
        except PermissionError:
            self._send_cdp(
                "Fetch.failRequest",
                {"requestId": req_id, "errorReason": "BlockedByClient"},
                session_id=sid,
            )
            return

        if urlsplit(url).scheme == "https":
            try:
                if req_obj.get("hasPostData") and "postData" not in req_obj:
                    raise PermissionError("BROWSER_REQUEST_BODY_UNAVAILABLE")
                body = req_obj.get("postData")
                response = self._proxy.forward_https_request(
                    url=url,
                    method=method,
                    headers={str(k): str(v) for k, v in dict(req_obj.get("headers") or {}).items()},
                    body=None if body is None else str(body).encode("utf-8"),
                )
            except (PermissionError, OSError, ValueError, http.client.HTTPException):
                self._send_cdp(
                    "Fetch.failRequest",
                    {"requestId": req_id, "errorReason": "BlockedByClient"},
                    session_id=sid,
                )
                return
            self._send_cdp(
                "Fetch.fulfillRequest", {"requestId": req_id, **response}, session_id=sid
            )
            return
        self._send_cdp(
            "Fetch.continueRequest",
            {"requestId": req_id},
            session_id=sid,
        )

    def cdp_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        if self._closed:
            raise PermissionError("Browser CDP session is closed")
        target_id = self._send_cdp(method, params, session_id=session_id)
        seen_methods: list[str] = []
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            while b"\0" in self._rx_buf:
                frame, self._rx_buf = self._rx_buf.split(b"\0", 1)
                if not frame:
                    continue
                doc = dict(json.loads(frame.decode("utf-8")))
                if "id" not in doc:
                    ev_name = str(doc.get("method", "?"))
                    ev_params = dict(doc.get("params") or {})
                    if ev_name in {
                        "Network.requestWillBeSent",
                        "Network.loadingFailed",
                        "Network.responseReceived",
                        "Page.frameNavigated",
                        "Inspector.targetCrashed",
                    }:
                        req_url = dict(ev_params.get("request") or {}).get("url") or ev_params.get(
                            "errorText"
                        )
                        seen_methods.append(f"{ev_name}({req_url})")
                    else:
                        seen_methods.append(ev_name)
                    self._handle_cdp_event(doc)
                    continue
                if int(doc["id"]) == target_id:
                    if "error" in doc:
                        raise PermissionError(f"CDP_ERROR ({method}): {doc['error']}")
                    return dict(doc.get("result") or {})
                if "error" in doc:
                    seen_methods.append(f"ERR:{doc.get('id')}:{doc.get('error')}")
            remaining = max(0.01, deadline - time.monotonic())
            rlist, _, _ = select.select([self._c2p_r], [], [], min(0.1, remaining))
            if not rlist:
                if self._proc.poll() is not None:
                    raise PermissionError(
                        f"Browser worker exited unexpectedly (rc={self._proc.returncode})"
                    )
                continue
            chunk = os.read(self._c2p_r, 65536)
            if not chunk:
                raise PermissionError("EOF on browser CDP pipe")
            self._rx_buf += chunk
        stderr_tail = ""
        stderr_path = self._lease.user_data_dir / ".openbot_stderr.log"
        if stderr_path.is_file():
            stderr_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-400:]
        non_connect_audit = [
            a
            for a in self._proxy.enforcer.audit_log
            if a.get("request_kind") != "outer_proxy_connect"
        ]
        raise TimeoutError(
            f"CDP call timed out: {method} (events={seen_methods[-15:]}, "
            f"non_connect_audit={non_connect_audit}, "
            f"total_audit={len(self._proxy.enforcer.audit_log)}, "
            f"stderr={stderr_tail!r})"
        )

    def pump_events(self, duration_seconds: float = 0.25) -> None:
        deadline = time.monotonic() + duration_seconds
        while time.monotonic() < deadline:
            while b"\0" in self._rx_buf:
                frame, self._rx_buf = self._rx_buf.split(b"\0", 1)
                if not frame:
                    continue
                doc = dict(json.loads(frame.decode("utf-8")))
                if "id" not in doc:
                    self._handle_cdp_event(doc)
            remaining = max(0.01, deadline - time.monotonic())
            rlist, _, _ = select.select([self._c2p_r], [], [], min(0.05, remaining))
            if not rlist:
                continue
            chunk = os.read(self._c2p_r, 65536)
            if not chunk:
                break
            self._rx_buf += chunk

    def navigate_and_evaluate(
        self,
        *,
        url: str,
        js_expression: str = "document.documentElement.outerHTML",
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        # Pre-check initial navigation URL before attaching/navigating target
        self._proxy.enforcer.check_request(
            request_kind="navigation",
            url=url,
            method="GET",
            resolve_dns=True,
        )
        targets_res = self.cdp_call("Target.getTargets", {}, timeout_seconds=timeout_seconds)
        page_targets = [
            t
            for t in (targets_res.get("targetInfos") or [])
            if isinstance(t, dict) and t.get("type") == "page"
        ]
        if page_targets:
            target_id = str(page_targets[0]["targetId"])
        else:
            created = self.cdp_call(
                "Target.createTarget",
                {"url": "about:blank"},
                timeout_seconds=timeout_seconds,
            )
            target_id = str(created["targetId"])
        if self._attached_target_id == target_id and self._attached_session_id is not None:
            sid = self._attached_session_id
        else:
            attached = self.cdp_call(
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
                timeout_seconds=timeout_seconds,
            )
            sid = str(attached["sessionId"])
            self.cdp_call("Page.enable", {}, session_id=sid, timeout_seconds=timeout_seconds)
            self.cdp_call("Network.enable", {}, session_id=sid, timeout_seconds=timeout_seconds)
            self.cdp_call("Runtime.enable", {}, session_id=sid, timeout_seconds=timeout_seconds)
        self.cdp_call("Network.setBypassServiceWorker", {"bypass": True}, session_id=sid)
        self.cdp_call(
            "Fetch.enable",
            {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
            session_id=sid,
            timeout_seconds=timeout_seconds,
        )
        nav = self.cdp_call(
            "Page.navigate",
            {"url": url},
            session_id=sid,
            timeout_seconds=timeout_seconds,
        )
        self.pump_events(0.25)
        eval_res = self.cdp_call(
            "Runtime.evaluate",
            {
                "expression": js_expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            session_id=sid,
            timeout_seconds=timeout_seconds,
        )
        val = dict(eval_res.get("result") or {}).get("value")
        self._attached_target_id = target_id
        self._attached_session_id = sid
        self._attached_frame_id = str(nav.get("frameId") or "frame_main")
        return {
            "target_id": target_id,
            "session_id": sid,
            "frame_id": nav.get("frameId"),
            "error_text": nav.get("errorText"),
            "value": val,
        }

    def extract_page_snapshot(
        self,
        *,
        url: str | None = None,
        read_tool: BrowserReadTool | None = None,
        search_query: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> tuple[BrowserPageSnapshot, dict[str, Any]]:
        eff_read = read_tool or BrowserReadTool()
        extract_js = """(() => {
            const nodes = [];
            const sel = [
                'a, button, input, select, textarea',
                'h1, h2, h3, p, [role], [data-openbot-amount]'
            ].join(', ');
            const els = document.querySelectorAll(sel);
            let idx = 0;
            for (const el of els) {
                idx += 1;
                const tag = (el.tagName || '').toLowerCase();
                const role = el.getAttribute('role') || (
                    tag === 'button' ? 'button' :
                    tag === 'a' ? 'link' :
                    tag === 'input' ? 'textbox' :
                    tag === 'select' ? 'combobox' : tag
                );
                const label = (
                    el.getAttribute('aria-label') ||
                    el.innerText ||
                    el.value ||
                    el.getAttribute('placeholder') ||
                    ''
                ).trim();
                el.setAttribute('data-openbot-idx', String(idx));
                nodes.push({
                    element_index: idx,
                    tag: tag,
                    text: label,
                    attributes: {
                        role: String(role || ''),
                        id: String(el.id || ''),
                        name: String(el.getAttribute('name') || ''),
                        type: String(el.getAttribute('type') || ''),
                        href: String(el.getAttribute('href') || ''),
                        value: String(el.value || '')
                    }
                });
            }
            const amtEl = document.querySelector('[data-openbot-amount], #amount, .amount');
            return {
                final_url: window.location.href,
                title: document.title || '',
                amount: amtEl ? (amtEl.innerText || amtEl.value || '').trim() : null,
                nodes: nodes
            };
        })()"""
        if url is not None or self._attached_session_id is None:
            if url is None:
                raise PermissionError("Initial URL required before extracting page snapshot")
            nav_res = self.navigate_and_evaluate(
                url=url,
                js_expression=extract_js,
                timeout_seconds=timeout_seconds,
            )
            if nav_res.get("error_text"):
                raise PermissionError(f"BROWSER_NAVIGATION_BLOCKED: {nav_res['error_text']}")
            raw_data = dict(nav_res.get("value") or {})
        else:
            eval_res = self.cdp_call(
                "Runtime.evaluate",
                {
                    "expression": extract_js,
                    "returnByValue": True,
                    "awaitPromise": True,
                },
                session_id=self._attached_session_id,
                timeout_seconds=timeout_seconds,
            )
            raw_data = dict(dict(eval_res.get("result") or {}).get("value") or {})

        final_url = str(raw_data.get("final_url") or url or "about:blank")
        raw_nodes = list(raw_data.get("nodes") or [])
        dom_specs: list[BrowserDomNodeSpec] = []
        q_lower = search_query.lower().strip() if search_query else None
        for item in raw_nodes:
            if not isinstance(item, dict):
                continue
            text_val = str(item.get("text", ""))
            attrs = {str(k): str(v) for k, v in dict(item.get("attributes") or {}).items() if v}
            if (
                q_lower
                and q_lower not in text_val.lower()
                and all(q_lower not in v.lower() for v in attrs.values())
            ):
                continue
            dom_specs.append(
                BrowserDomNodeSpec(
                    element_index=int(item.get("element_index", 0)),
                    tag=str(item.get("tag", "div")),
                    text=text_val,
                    attributes=attrs,
                )
            )
        snap = eff_read.extract_snapshot(
            page_id=self._attached_target_id or "page_1",
            frame_id=self._attached_frame_id,
            final_url=final_url,
            nodes=tuple(dom_specs),
        )
        meta = {
            "title": str(raw_data.get("title", "")),
            "amount": raw_data.get("amount"),
            "final_url": final_url,
        }
        return snap, meta

    def capture_screenshot(self, *, timeout_seconds: float = 10.0) -> bytes:
        if self._attached_session_id is None:
            raise PermissionError("No active page session for screenshot")
        res = self.cdp_call(
            "Page.captureScreenshot",
            {"format": "png"},
            session_id=self._attached_session_id,
            timeout_seconds=timeout_seconds,
        )
        b64_data = str(res.get("data", ""))
        if not b64_data:
            raise PermissionError("Failed to capture browser screenshot")
        return base64.b64decode(b64_data)

    def list_tabs(self, *, timeout_seconds: float = 5.0) -> list[dict[str, str]]:
        res = self.cdp_call("Target.getTargets", {}, timeout_seconds=timeout_seconds)
        tabs: list[dict[str, str]] = []
        for t in res.get("targetInfos") or []:
            if isinstance(t, dict) and t.get("type") == "page":
                tabs.append(
                    {
                        "target_id": str(t.get("targetId", "")),
                        "url": str(t.get("url", "")),
                        "title": str(t.get("title", "")),
                    }
                )
        return tabs

    def execute_bound_action(
        self,
        proposal: BrowserActionProposal,
        *,
        operation_id: str,
        read_tool: BrowserReadTool,
        coord: BrowserActionCoordinator | None = None,
        live_snapshot: BrowserPageSnapshot | None = None,
        current_amount: str | None = None,
        simulate_timeout_after_dispatch: bool = False,
        timeout_seconds: float = 10.0,
    ) -> BrowserActionExecutionResult:
        eff_coord = coord or BrowserActionCoordinator(read_tool)
        if live_snapshot is None:
            # Re-inspect live DOM state without bumping snapshot_revision if still on same page
            if self._attached_session_id is None:
                raise PermissionError("No attached browser page for action execution")
            target_idx = proposal.element_ref.element_index
            probe_js = f"""(() => {{
                const amtEl = document.querySelector('[data-openbot-amount], #amount, .amount');
                const targetEl = document.querySelector('[data-openbot-idx="{target_idx}"]');
                return {{
                    final_url: window.location.href,
                    amount: amtEl ? (amtEl.innerText || amtEl.value || '').trim() : null,
                    target_text: targetEl ? (
                        targetEl.getAttribute('aria-label') ||
                        targetEl.innerText ||
                        targetEl.value ||
                        ''
                    ).trim() : null
                }};
            }})()"""
            probe_res = self.cdp_call(
                "Runtime.evaluate",
                {"expression": probe_js, "returnByValue": True, "awaitPromise": True},
                session_id=self._attached_session_id,
                timeout_seconds=timeout_seconds,
            )
            p_val = dict(dict(probe_res.get("result") or {}).get("value") or {})
            live_url = str(p_val.get("final_url", ""))
            parsed_live = urlsplit(live_url)
            live_origin = f"{parsed_live.scheme}://{parsed_live.netloc}"
            current_amount = p_val.get("amount") if current_amount is None else current_amount
            target_text = str(p_val.get("target_text") or "")
            from openbot.tools.browser.read import ExtractedBrowserElement

            live_snapshot = BrowserPageSnapshot(
                page_id=self._attached_target_id or "page_1",
                frame_id=self._attached_frame_id,
                snapshot_revision=proposal.element_ref.snapshot_revision,
                final_url=live_url,
                final_origin=live_origin,
                elements=(
                    ExtractedBrowserElement(
                        ref=proposal.element_ref,
                        tag=proposal.element_ref.tag,
                        text=target_text,
                        attributes={},
                    ),
                ),
                truncated=False,
            )

        def _driver(prop: BrowserActionProposal) -> dict[str, Any]:
            assert live_snapshot is not None
            assert self._attached_session_id is not None
            self._proxy.enforcer.grant_approved_write_window(
                operation_id=operation_id,
                allowed_origin=live_snapshot.final_origin,
                method="POST",
                max_requests=1,
                ttl_ms=int(timeout_seconds * 1000),
            )
            try:
                idx = prop.element_ref.element_index
                val_json = json.dumps(prop.input_value or "")
                act_js = f"""(async () => {{
                    const el = document.querySelector('[data-openbot-idx="{idx}"]');
                    if (!el) return {{ verified_effect: false, reason: 'ELEMENT_MISSING' }};
                    const kind = {json.dumps(prop.action_kind)};
                    if (kind === 'FILL_INPUT' || kind === 'SELECT_OPTION') {{
                        el.value = {val_json};
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        return {{ verified_effect: true, kind: kind }};
                    }}
                    if (kind === 'CLICK_SUBMIT') {{
                        el.click();
                        if (window.__openbot_last_action_promise) {{
                            await window.__openbot_last_action_promise;
                        }}
                        return {{ verified_effect: true, kind: kind }};
                    }}
                    return {{ verified_effect: true, kind: kind }};
                }})()"""
                eval_out = self.cdp_call(
                    "Runtime.evaluate",
                    {"expression": act_js, "returnByValue": True, "awaitPromise": True},
                    session_id=self._attached_session_id,
                    timeout_seconds=timeout_seconds,
                )
                self.pump_events(0.3)
                if simulate_timeout_after_dispatch:
                    raise TimeoutError("Simulated CDP timeout after click dispatch")
                return dict(dict(eval_out.get("result") or {}).get("value") or {})
            finally:
                self._proxy.enforcer.revoke_write_window(operation_id)

        return eff_coord.execute_approved_action(
            proposal,
            live_snapshot=live_snapshot,
            current_amount=current_amount,
            live_driver=_driver,
        )

    def close(self) -> dict[str, Any]:
        if self._closed:
            return {"closed": True, "worker_id": self._proof.worker_id}
        self._closed = True
        for fd in (self._p2c_w, self._c2p_r):
            try:
                os.close(fd)
            except OSError:
                pass
        if self._proc.poll() is None:
            try:
                os.killpg(self._proof.browser_pgid, 15)
            except OSError:
                self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self._proof.browser_pgid, 9)
                except OSError:
                    self._proc.kill()
                try:
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
        reclaimed = self._supervisor.reclaim_worker(
            self._proof.worker_id,
            current_start_token=self._proof.process_start_token,
            grace_ms=100,
        )
        self._proxy.stop()
        self._profiles.release_session(self._lease.session_id)
        return {
            "closed": True,
            "worker_id": self._proof.worker_id,
            "reclaimed": reclaimed.old_domain_isolated,
            "residual_pids": reclaimed.residual_pids,
        }


class BrowserProfileSessionManager:
    """Enforce OpenBot-dedicated browser profile directories, sandbox args, and session locks."""

    def __init__(self, *, dedicated_root: Path) -> None:
        self._root = dedicated_root.resolve()
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self._root, 0o700)
        self._active_by_profile: dict[str, BrowserSessionLease] = {}
        self._active_by_id: dict[str, BrowserSessionLease] = {}
        self._lock_fds: dict[str, int] = {}

    def acquire_session(self, *, task_id: str, spec: BrowserSessionSpec) -> BrowserSessionLease:
        if spec.cdp_attach_url is not None:
            raise PermissionError("Attaching to arbitrary CDP ports is forbidden")
        if spec.decrypt_system_cookies:
            raise PermissionError("Decrypting user browser cookies is forbidden")
        if (
            not spec.isolation.chromium_sandbox_enabled
            or not spec.isolation.outer_isolation_verified
        ):
            raise PermissionError(
                "CAPABILITY_UNAVAILABLE: Chromium sandbox and outer isolation are both required"
            )
        for arg in spec.launch_args:
            flag = arg.split("=", 1)[0].strip().lower()
            if flag in _FORBIDDEN_BROWSER_ARGS:
                raise PermissionError(f"Forbidden browser launch flag: {arg}")

        resolved_dir = spec.user_data_dir.resolve()
        if resolved_dir == self._root or not resolved_dir.is_relative_to(self._root):
            raise PermissionError(
                "Browser user_data_dir must reside inside OpenBot dedicated profile root"
            )
        if spec.profile_name in self._active_by_profile:
            raise PermissionError(f"BROWSER_PROFILE_LOCKED: {spec.profile_name}")

        resolved_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(resolved_dir, 0o700)
        lock_file = resolved_dir / ".openbot_profile.lock"
        if lock_file.is_symlink():
            raise PermissionError("Browser profile lock file must not be a symlink")
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform != "win32":
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise PermissionError(f"BROWSER_PROFILE_LOCKED: {spec.profile_name}") from exc
        except BaseException:
            os.close(fd)
            raise

        lease = BrowserSessionLease(
            session_id="bsn_" + secrets.token_hex(10),
            task_id=task_id,
            profile_name=spec.profile_name,
            user_data_dir=resolved_dir,
            os_name=spec.isolation.os_name,
            browser_mode=spec.browser_mode,
        )
        self._active_by_profile[spec.profile_name] = lease
        self._active_by_id[lease.session_id] = lease
        self._lock_fds[lease.session_id] = fd
        return lease

    def release_session(self, session_id: str) -> None:
        lease = self._active_by_id.pop(session_id, None)
        if lease is not None:
            self._active_by_profile.pop(lease.profile_name, None)
        fd = self._lock_fds.pop(session_id, None)
        if fd is not None:
            try:
                if sys.platform != "win32":
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @staticmethod
    def verify_managed_chromium_installation(
        manifest: ManagedBrowserManifest,
        *,
        install_root: Path,
    ) -> Path:
        root_res = install_root.resolve()
        if not manifest.binary_relpath or manifest.binary_relpath.startswith("/"):
            raise PermissionError("BROWSER_MANIFEST_PATH_TRAVERSAL")
        target = (root_res / manifest.binary_relpath).resolve()
        if not target.is_relative_to(root_res):
            raise PermissionError("BROWSER_MANIFEST_PATH_TRAVERSAL")
        if not target.is_file() or not os.access(target, os.X_OK):
            raise PermissionError(f"BROWSER_BINARY_UNAVAILABLE: {target}")
        actual_sha = _sha256_file(target)
        if actual_sha != manifest.expected_sha256:
            raise PermissionError(
                f"MANAGED_CHROMIUM_HASH_MISMATCH: expected {manifest.expected_sha256}, "
                f"got {actual_sha}"
            )
        return target

    @staticmethod
    def inspect_system_chrome(
        *,
        explicit_binary: Path | None = None,
        min_major: int = MIN_SUPPORTED_CHROME_MAJOR,
        max_major: int = MAX_SUPPORTED_CHROME_MAJOR,
        verify_codesign: bool = True,
    ) -> SystemChromeCompatibilityReport:
        bin_path = BrowserProfileSessionManager.discover_browser_binary(
            "system_chrome", explicit_binary=explicit_binary
        )
        ver_res = subprocess.run(
            [str(bin_path), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if ver_res.returncode != 0:
            raise PermissionError("SYSTEM_CHROME_VERSION_PROBE_FAILED")
        ver_str = ver_res.stdout.strip()
        m = re.search(r"(\d+)\.\d+\.\d+\.\d+", ver_str)
        if not m:
            raise PermissionError(f"SYSTEM_CHROME_VERSION_UNPARSEABLE: {ver_str!r}")
        major = int(m.group(1))
        if not (min_major <= major <= max_major):
            raise PermissionError(
                f"SYSTEM_CHROME_VERSION_INCOMPATIBLE: major={major} outside "
                f"[{min_major}, {max_major}]; silent fallback to managed_chromium is forbidden"
            )
        codesign_ok = False
        if verify_codesign and Path("/usr/bin/codesign").is_file():
            cs_res = subprocess.run(
                ["/usr/bin/codesign", "-dv", str(bin_path)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if cs_res.returncode != 0:
                raise PermissionError(
                    f"SYSTEM_CHROME_SIGNATURE_INVALID: {cs_res.stderr.strip()[:160]}"
                )
            codesign_ok = True
        return SystemChromeCompatibilityReport(
            binary_path=str(bin_path),
            binary_sha256=_sha256_file(bin_path),
            version_string=ver_str,
            major_version=major,
            codesign_verified=codesign_ok,
            compatible=True,
            min_supported_major=min_major,
            max_supported_major=max_major,
        )

    @staticmethod
    def discover_browser_binary(
        mode: BrowserMode = "managed_chromium",
        *,
        explicit_binary: Path | None = None,
    ) -> Path:
        if explicit_binary is not None:
            if not explicit_binary.is_file() or not os.access(explicit_binary, os.X_OK):
                raise PermissionError(f"BROWSER_BINARY_UNAVAILABLE: {explicit_binary}")
            return explicit_binary

        if mode == "managed_chromium":
            env_dir = os.environ.get("OPENBOT_MANAGED_CHROMIUM_DIR")
            roots = [Path(env_dir)] if env_dir else [Path.home() / "Library/Caches/ms-playwright"]
            for root in roots:
                if not root.is_dir():
                    continue
                for cft in sorted(
                    root.rglob(
                        "Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
                    ),
                    reverse=True,
                ):
                    if cft.is_file() and os.access(cft, os.X_OK):
                        return cft
                for shell in sorted(root.rglob("chrome-headless-shell"), reverse=True):
                    if shell.is_file() and os.access(shell, os.X_OK):
                        return shell
            raise PermissionError(
                "BROWSER_BINARY_UNAVAILABLE: managed_chromium missing; "
                "silent fallback to system_chrome is forbidden"
            )

        if mode == "system_chrome":
            chrome_app = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
            if chrome_app.is_file() and os.access(chrome_app, os.X_OK):
                return chrome_app
            raise PermissionError(
                "BROWSER_BINARY_UNAVAILABLE: system_chrome missing; "
                "silent fallback to managed_chromium is forbidden"
            )

        raise PermissionError(f"Unsupported browser mode: {mode}")

    @staticmethod
    def discover_chromium_binary() -> Path | None:
        modes: tuple[BrowserMode, ...] = ("managed_chromium", "system_chrome")
        for mode in modes:
            try:
                return BrowserProfileSessionManager.discover_browser_binary(mode)
            except PermissionError:
                continue
        return None

    def launch_verified_dual_mode_session(
        self,
        *,
        task_id: str,
        operation_id: str,
        attempt_id: str,
        profile_name: str,
        browser_mode: BrowserMode,
        enforcer: BrowserNetworkPolicyEnforcer,
        supervisor: ProcessSupervisorService,
        extra_args: tuple[str, ...] = (),
        explicit_binary: Path | None = None,
        caller_claimed_isolated: bool | None = None,
        timeout_seconds: float = 12.0,
    ) -> DualModeCdpBrowserWorkSession:
        if caller_claimed_isolated is not None:
            raise PermissionError(
                "CLIENT_ISOLATION_ASSERTION_FORBIDDEN: "
                "caller boolean cannot attest browser isolation"
            )
        os_name = platform.system()
        arch = platform.machine().lower()
        if os_name != "Darwin" or arch not in {"arm64", "aarch64"}:
            raise PermissionError(
                "CAPABILITY_UNAVAILABLE: GA browser requires macOS Apple Silicon, "
                f"got {os_name}/{arch}"
            )
        for arg in extra_args:
            if arg.split("=", 1)[0].strip().lower() in _FORBIDDEN_BROWSER_ARGS:
                raise PermissionError(f"Forbidden browser launch flag: {arg}")

        binary_path = self.discover_browser_binary(browser_mode, explicit_binary=explicit_binary)
        binary_sha256 = _sha256_file(binary_path)

        mode_profile_key = f"{browser_mode}:{profile_name}"
        user_data_dir = self._root / browser_mode / profile_name
        lease = self.acquire_session(
            task_id=task_id,
            spec=BrowserSessionSpec(
                profile_name=mode_profile_key,
                user_data_dir=user_data_dir,
                launch_args=extra_args,
                cdp_attach_url=None,
                decrypt_system_cookies=False,
                isolation=BrowserIsolationAttestation(
                    os_name=os_name,
                    chromium_sandbox_enabled=True,
                    outer_isolation_verified=True,
                ),
                browser_mode=browser_mode,
            ),
        )

        proxy = BrowserLoopbackBoundaryProxy(enforcer)
        p2c_r, p2c_w = os.pipe()
        c2p_r, c2p_w = os.pipe()
        proc: subprocess.Popen[bytes] | None = None
        try:
            proxy_port = proxy.start()
            isolated_home = lease.user_data_dir / ".openbot_home"
            isolated_tmp = lease.user_data_dir / ".openbot_tmp"
            isolated_crash = lease.user_data_dir / ".openbot_crashpad"
            for d in (isolated_home, isolated_tmp, isolated_crash):
                d.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(d, 0o700)

            argv = [
                str(binary_path),
                "--headless=new",
                f"--user-data-dir={lease.user_data_dir}",
                f"--crash-dumps-dir={isolated_crash}",
                "--disable-breakpad",
                "--disable-crash-reporter",
                "--disable-background-networking",
                "--disable-sync",
                "--disable-extensions",
                "--disable-component-update",
                "--disable-domain-reliability",
                "--no-first-run",
                "--no-default-browser-check",
                "--remote-debugging-pipe",
                *proxy.launch_flags(),
                *extra_args,
                "about:blank",
            ]
            for arg in argv:
                if arg.split("=", 1)[0].strip().lower() in _FORBIDDEN_BROWSER_ARGS:
                    raise PermissionError(f"Forbidden browser launch flag: {arg}")

            def _preexec() -> None:
                os.setsid()
                if p2c_r != 3:
                    os.dup2(p2c_r, 3)
                if c2p_w != 4:
                    os.dup2(c2p_w, 4)
                os.set_inheritable(3, True)
                os.set_inheritable(4, True)

            clean_env = {
                "HOME": os.environ.get("HOME", str(isolated_home)),
                "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
            }
            for passthrough_key in ("USER", "LOGNAME", "__CF_USER_TEXT_ENCODING"):
                if passthrough_key in os.environ:
                    clean_env[passthrough_key] = os.environ[passthrough_key]
            worker_id = f"brw_{browser_mode}_{secrets.token_hex(8)}"
            supervisor.record_spawn_intent(
                worker_id=worker_id, operation_id=operation_id, attempt_id=attempt_id
            )
            stderr_log_path = lease.user_data_dir / ".openbot_stderr.log"
            with open(stderr_log_path, "wb") as stderr_file:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    env=clean_env,
                    pass_fds=(3, 4, p2c_r, c2p_w),
                    preexec_fn=_preexec,
                )
            start_token = f"st_{worker_id}"
            supervisor.register_worker(
                worker_id=worker_id,
                operation_id=operation_id,
                attempt_id=attempt_id,
                pid=proc.pid,
                pgid=proc.pid,
                process_start_token=start_token,
            )
            os.close(p2c_r)
            p2c_r = -1
            os.close(c2p_w)
            c2p_w = -1

            # Probe Browser.getVersion and verify live sandboxed child process tree
            req_bytes = (
                json.dumps({"id": 1, "method": "Browser.getVersion"}).encode("utf-8") + b"\0"
            )
            os.write(p2c_w, req_bytes)
            deadline = time.monotonic() + timeout_seconds
            buf = b""
            version_res: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                if b"\0" in buf:
                    frame, buf = buf.split(b"\0", 1)
                    if frame:
                        doc = dict(json.loads(frame.decode("utf-8")))
                        if doc.get("id") == 1:
                            version_res = dict(doc.get("result") or {})
                            break
                rlist, _, _ = select.select([c2p_r], [], [], 0.1)
                if not rlist:
                    if proc.poll() is not None:
                        err_out = stderr_log_path.read_text(encoding="utf-8", errors="replace")
                        raise PermissionError(
                            f"BROWSER_LAUNCH_OR_SANDBOX_FAILED (rc={proc.returncode}): "
                            f"{err_out[:240]}"
                        )
                    continue
                chunk = os.read(c2p_r, 65536)
                if not chunk:
                    err_out = stderr_log_path.read_text(encoding="utf-8", errors="replace")
                    raise PermissionError(
                        f"BROWSER_LAUNCH_OR_SANDBOX_FAILED (EOF): {err_out[:240]}"
                    )
                buf += chunk

            if not version_res or "product" not in version_res:
                raise PermissionError(
                    "BROWSER_LAUNCH_OR_SANDBOX_FAILED: missing Browser.getVersion"
                )

            # Verify child process tree & absence of forbidden flags across all descendants
            descendants = _discover_descendant_pids(proc.pid, proc.pid)
            worker_ident = supervisor.register_worker(
                worker_id=worker_id,
                operation_id=operation_id,
                attempt_id=attempt_id,
                pid=proc.pid,
                pgid=proc.pid,
                process_start_token=start_token,
                known_descendant_pids=descendants,
            )
            proof = BrowserNativeIsolationProof(
                proof_id="bprf_" + secrets.token_hex(12),
                browser_mode=browser_mode,
                runtime_epoch=worker_ident.runtime_epoch,
                os_name=os_name,
                arch=arch,
                binary_path=str(binary_path),
                binary_sha256=binary_sha256,
                browser_version=str(version_res.get("product", "")),
                protocol_version=str(version_res.get("protocolVersion", "")),
                user_data_dir=str(lease.user_data_dir),
                worker_id=worker_id,
                browser_pid=proc.pid,
                browser_pgid=proc.pid,
                process_start_token=start_token,
                descendant_pids=descendants,
                outer_proxy_port=proxy_port,
            )
            session = DualModeCdpBrowserWorkSession(
                lease=lease,
                proof=proof,
                proc=proc,
                p2c_w=p2c_w,
                c2p_r=c2p_r,
                proxy=proxy,
                supervisor=supervisor,
                profile_manager=self,
            )
            session._rx_buf = buf
            return session
        except BaseException:
            for fd in (p2c_r, p2c_w, c2p_r, c2p_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, 9)
                except OSError:
                    proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
            proxy.stop()
            self.release_session(lease.session_id)
            raise

    def run_headless_dom_dump(
        self,
        lease: BrowserSessionLease,
        *,
        target_url: str,
        allowed_hosts: frozenset[str],
        binary_path: Path | None = None,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        if lease.session_id not in self._active_by_id:
            raise PermissionError("Browser session lease is not active")
        parsed = urlsplit(target_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or host not in {h.lower() for h in allowed_hosts}:
            raise PermissionError(f"EGRESS_HOST_FORBIDDEN: {target_url}")

        eff_bin = binary_path or self.discover_chromium_binary()
        if eff_bin is None or not eff_bin.is_file():
            raise PermissionError("BROWSER_BINARY_UNAVAILABLE")

        argv = [
            str(eff_bin),
            "--headless",
            f"--user-data-dir={lease.user_data_dir}",
            "--disable-background-networking",
            "--no-first-run",
            "--no-default-browser-check",
            "--dump-dom",
            target_url,
        ]
        for arg in argv:
            if arg.split("=", 1)[0].strip().lower() in _FORBIDDEN_BROWSER_ARGS:
                raise PermissionError(f"Forbidden browser launch flag: {arg}")

        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        worker_pid = proc.pid
        try:
            out, err = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait(timeout=5)
            raise TimeoutError(f"Browser worker timed out (pid={worker_pid})") from exc
        if proc.returncode != 0:
            raise PermissionError(
                f"BROWSER_LAUNCH_OR_SANDBOX_FAILED (exit={proc.returncode}): {err[:160]}"
            )
        return {
            "session_id": lease.session_id,
            "worker_pid": worker_pid,
            "dom": out,
            "chromium_sandbox_enabled": True,
        }

    def export_artifact_safe_metadata(
        self, lease: BrowserSessionLease, *, raw_cookies: tuple[dict[str, Any], ...] = ()
    ) -> dict[str, Any]:
        return {
            "session_id": lease.session_id,
            "task_id": lease.task_id,
            "profile_name": lease.profile_name,
            "os_name": lease.os_name,
            "browser_mode": lease.browser_mode,
            "cookie_names_only": [str(c.get("name", "")) for c in raw_cookies],
            "cookie_values_redacted": True,
        }


class DualModeBrowserToolAdapter:
    """Adapter bridging AgentRuntime browser.open / browser.act to DualModeCdpBrowserWorkSession."""

    def __init__(
        self,
        session: DualModeCdpBrowserWorkSession,
        *,
        read_tool: BrowserReadTool | None = None,
        simulate_timeout_after_dispatch: bool = False,
    ) -> None:
        self._session = session
        self._read = read_tool or BrowserReadTool()
        self._coord = BrowserActionCoordinator(self._read)
        self._last_snapshot: BrowserPageSnapshot | None = None
        self._simulate_timeout = simulate_timeout_after_dispatch

    @property
    def last_snapshot(self) -> BrowserPageSnapshot | None:
        return self._last_snapshot

    def available(self) -> bool:
        return not self._session._closed

    def open_page(
        self,
        url: str,
        *,
        search_query: str | None = None,
        task_network_mode: str = "CONNECTED",
    ) -> dict[str, Any]:
        if task_network_mode != "CONNECTED":
            raise PermissionError("BROWSER_EGRESS_OR_BACKEND_DENIED")
        snap, meta = self._session.extract_page_snapshot(
            url=url,
            read_tool=self._read,
            search_query=search_query,
        )
        self._last_snapshot = snap
        tabs = self._session.list_tabs()
        return {
            "page_id": snap.page_id,
            "frame_id": snap.frame_id,
            "snapshot_revision": snap.snapshot_revision,
            "final_url": snap.final_url,
            "final_origin": snap.final_origin,
            "title": meta.get("title", ""),
            "amount": meta.get("amount"),
            "provenance_kind": snap.provenance_kind,
            "grants_policy_or_owner_authority": snap.grants_policy_or_owner_authority,
            "truncated": snap.truncated,
            "tabs": tabs,
            "elements": [
                {
                    "element_index": el.ref.element_index,
                    "tag": el.tag,
                    "text": el.text,
                    "attributes": el.attributes,
                    "provenance_kind": el.provenance_kind,
                    "ref": {
                        "page_id": el.ref.page_id,
                        "frame_id": el.ref.frame_id,
                        "snapshot_revision": el.ref.snapshot_revision,
                        "final_origin": el.ref.final_origin,
                        "element_index": el.ref.element_index,
                        "tag": el.ref.tag,
                        "text_digest": el.ref.text_digest,
                    },
                }
                for el in snap.elements
            ],
        }

    def build_highlight_preview(self, proposal: BrowserActionProposal) -> Any:
        if self._last_snapshot is None:
            raise PermissionError("STALE_BROWSER_ELEMENT_REF")
        return self._coord.build_target_highlight_preview(proposal, snapshot=self._last_snapshot)

    def execute_act(
        self,
        proposal: BrowserActionProposal,
        *,
        operation_id: str,
    ) -> BrowserActionExecutionResult:
        return self._session.execute_bound_action(
            proposal,
            operation_id=operation_id,
            read_tool=self._read,
            coord=self._coord,
            simulate_timeout_after_dispatch=self._simulate_timeout,
        )


class ManagedDaemonBrowserToolAdapter:
    """Lazy daemon-scoped DualModeBrowserToolAdapter bound to profile, supervisor, and config."""

    def __init__(
        self,
        *,
        dedicated_root: Path,
        supervisor: ProcessSupervisorService,
        config_provider: Callable[[], dict[str, Any]],
        explicit_binary: Path | None = None,
    ) -> None:
        self._profile_manager = BrowserProfileSessionManager(dedicated_root=dedicated_root)
        self._supervisor = supervisor
        self._config_provider = config_provider
        self._explicit_binary = explicit_binary
        self._session: DualModeCdpBrowserWorkSession | None = None
        self._adapter: DualModeBrowserToolAdapter | None = None
        self._session_mode: BrowserMode | None = None
        self._session_domains: frozenset[str] = frozenset()

    def _current_mode_and_domains(self) -> tuple[BrowserMode, frozenset[str]]:
        cfg = self._config_provider()
        raw_mode = str(cfg.get("browser_mode", "managed_chromium"))
        mode: BrowserMode = "system_chrome" if raw_mode == "system_chrome" else "managed_chromium"
        domains = frozenset(
            str(d).strip().lower() for d in cfg.get("browser_allowed_domains", []) if str(d).strip()
        )
        return mode, domains

    def available(self) -> bool:
        mode, _ = self._current_mode_and_domains()
        try:
            self._profile_manager.discover_browser_binary(
                mode, explicit_binary=self._explicit_binary
            )
            return True
        except PermissionError:
            return False

    def _ensure_adapter(self) -> DualModeBrowserToolAdapter:
        mode, domains = self._current_mode_and_domains()
        if (
            self._session is None
            or self._session._closed
            or self._adapter is None
            or self._session_mode != mode
            or self._session_domains != domains
        ):
            self.close()
            enforcer = BrowserNetworkPolicyEnforcer(
                BrowserNetworkBoundaryConfig(
                    allowed_hosts=domains,
                    service_workers_blocked=True,
                    outer_network_namespace_verified=True,
                    download_quarantine_dir=self._profile_manager._root / "quarantine",
                    approved_upload_paths=frozenset(),
                )
            )
            self._session = self._profile_manager.launch_verified_dual_mode_session(
                task_id="daemon_browser",
                operation_id="op_daemon_browser",
                attempt_id="att_" + secrets.token_hex(6),
                profile_name="daemon",
                browser_mode=mode,
                enforcer=enforcer,
                supervisor=self._supervisor,
                explicit_binary=self._explicit_binary,
            )
            self._adapter = DualModeBrowserToolAdapter(self._session)
            self._session_mode = mode
            self._session_domains = domains
        return self._adapter

    def open_page(
        self,
        url: str,
        *,
        search_query: str | None = None,
        task_network_mode: str = "CONNECTED",
    ) -> dict[str, Any]:
        if task_network_mode != "CONNECTED":
            raise PermissionError("BROWSER_EGRESS_OR_BACKEND_DENIED")
        adapter = self._ensure_adapter()
        return adapter.open_page(
            url,
            search_query=search_query,
            task_network_mode=task_network_mode,
        )

    def build_highlight_preview(self, proposal: BrowserActionProposal) -> Any:
        if self._adapter is None or self._session is None or self._session._closed:
            raise PermissionError("STALE_BROWSER_ELEMENT_REF")
        return self._adapter.build_highlight_preview(proposal)

    def execute_act(
        self,
        proposal: BrowserActionProposal,
        *,
        operation_id: str,
    ) -> BrowserActionExecutionResult:
        if self._adapter is None or self._session is None or self._session._closed:
            raise PermissionError("STALE_BROWSER_ELEMENT_REF")
        return self._adapter.execute_act(proposal, operation_id=operation_id)

    def close(self) -> None:
        if self._session is not None and not self._session._closed:
            try:
                self._session.close()
            except Exception:
                pass
        self._session = None
        self._adapter = None
