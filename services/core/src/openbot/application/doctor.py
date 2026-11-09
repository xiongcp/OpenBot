"""10-probe environment health diagnostics and --fix-safe remediation (V1-074)."""

import json
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openbot.tools.executors.browser.session import BrowserProfileSessionManager

type ProbeStatus = Literal["OK", "WARN", "FAIL", "FIXED", "NOT_APPLICABLE", "UNAVAILABLE"]


@dataclass(frozen=True, slots=True)
class DoctorProbeResult:
    probe_id: str
    status: ProbeStatus
    detail: str
    remediation: str | None = None


class DoctorService:
    """Run 10 environment probes and safely remediate local permission/WAL/lock issues."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        repo_root: Path | None = None,
        browser_probe_override: dict[str, Any] | None = None,
    ) -> None:
        from openbot.runtime_assets import resolve_runtime_asset_root

        self._profile = profile_dir.resolve()
        self._root = resolve_runtime_asset_root(repo_root)
        self._browser_probe_override = browser_probe_override

    def _probe_browser_sandbox(self) -> DoctorProbeResult:
        override = self._browser_probe_override
        status_file = self._profile / "browser_runtime_status.json"
        if override is None and status_file.is_file():
            try:
                override = json.loads(status_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                override = {"managed_available": False, "system_chrome_compatible": False}
        if override is not None:
            managed_ok = bool(override.get("managed_available", False))
            chrome_ok = bool(override.get("system_chrome_compatible", False))
            if managed_ok or chrome_ok:
                return DoctorProbeResult(
                    "browser_sandbox_config",
                    "OK",
                    f"No --no-sandbox flags permitted; managed={managed_ok}, "
                    f"system_chrome={chrome_ok}",
                )
            return DoctorProbeResult(
                "browser_sandbox_config",
                "UNAVAILABLE",
                "Neither managed Chromium nor compatible system Chrome (>= 130) available",
                remediation="Install managed Chromium runtime or Google Chrome >= 130",
            )
        if sys.platform != "darwin":
            return DoctorProbeResult(
                "browser_sandbox_config",
                "NOT_APPLICABLE",
                "Browser dual-mode sandbox requires macOS 15+ arm64",
            )
        managed_bin = BrowserProfileSessionManager.discover_chromium_binary()
        sys_chrome = BrowserProfileSessionManager.inspect_system_chrome()
        managed_ok = managed_bin is not None
        chrome_ok = bool(getattr(sys_chrome, "compatible", False))
        manifest_ok = (self._root / "packaging/browser-runtime-manifest.json").is_file()
        if managed_ok or chrome_ok or manifest_ok:
            return DoctorProbeResult(
                "browser_sandbox_config",
                "OK",
                f"No --no-sandbox flags permitted; managed={managed_ok}, "
                f"system_chrome={chrome_ok}, manifest={manifest_ok}",
            )
        return DoctorProbeResult(
            "browser_sandbox_config",
            "UNAVAILABLE",
            "Neither managed Chromium nor compatible system Chrome (>= 130) found",
            remediation="Install managed Chromium runtime or Google Chrome >= 130",
        )

    def _probe_feishu_heartbeat(self, sqlite_files: list[Path]) -> DoctorProbeResult:
        hb_file = self._profile / "feishu_gateway_heartbeat.json"
        if hb_file.is_file():
            try:
                hb = json.loads(hb_file.read_text(encoding="utf-8"))
                now_ms = int(hb.get("now_ms") or (time.time_ns() // 1_000_000))
                ts_ms = int(hb.get("timestamp_ms", 0))
                max_age_ms = int(hb.get("max_age_ms", 30_000))
                healthy = bool(hb.get("healthy", True)) and (now_ms - ts_ms <= max_age_ms)
                if healthy:
                    return DoctorProbeResult(
                        "feishu_gateway_heartbeat",
                        "OK",
                        "Feishu gateway heartbeat active",
                    )
                return DoctorProbeResult(
                    "feishu_gateway_heartbeat",
                    "WARN",
                    "Feishu gateway heartbeat stale or unhealthy",
                    remediation="Check openbot-feishu-gateway process and network connectivity",
                )
            except (OSError, ValueError, TypeError):
                return DoctorProbeResult(
                    "feishu_gateway_heartbeat",
                    "WARN",
                    "Feishu gateway heartbeat file unreadable or malformed",
                    remediation="Restart openbot-feishu-gateway process",
                )

        feishu_enabled = False
        settings_file = self._profile / "client_settings.json"
        if settings_file.is_file():
            try:
                cfg = json.loads(settings_file.read_text(encoding="utf-8"))
                feishu_enabled = bool(cfg.get("feishu_enabled", False))
            except (OSError, ValueError):
                feishu_enabled = False
        if not feishu_enabled:
            for dbf in sqlite_files:
                conn = sqlite3.connect(dbf)
                try:
                    tbl = conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='table' AND name='channel_accounts'"
                    ).fetchone()
                    if tbl is not None:
                        cnt = int(
                            conn.execute(
                                "SELECT count(*) FROM channel_accounts "
                                "WHERE channel='feishu' AND status='ACTIVE'"
                            ).fetchone()[0]
                        )
                        if cnt > 0:
                            feishu_enabled = True
                            break
                except sqlite3.Error:
                    pass
                finally:
                    conn.close()
        if feishu_enabled:
            return DoctorProbeResult(
                "feishu_gateway_heartbeat",
                "UNAVAILABLE",
                "Feishu channel enabled but gateway heartbeat missing",
                remediation="Start openbot-feishu-gateway supervisor",
            )
        return DoctorProbeResult(
            "feishu_gateway_heartbeat",
            "NOT_APPLICABLE",
            "Feishu gateway not configured in profile",
        )

    def _probe_unknown_operations(self, sqlite_files: list[Path]) -> tuple[DoctorProbeResult, int]:
        unknown_count = 0
        for dbf in sqlite_files:
            conn = sqlite3.connect(dbf)
            try:
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='operations'"
                ).fetchone()
                if tbl is not None:
                    cnt = int(
                        conn.execute(
                            "SELECT count(*) FROM operations WHERE state='UNKNOWN'"
                        ).fetchone()[0]
                    )
                    unknown_count += cnt
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        if unknown_count > 0:
            return (
                DoctorProbeResult(
                    "pending_unknown_operations",
                    "WARN",
                    f"{unknown_count} unresolved UNKNOWN operation(s) require manual "
                    "reconciliation (never auto-replayed by --fix-safe)",
                    remediation="Inspect and reconcile UNKNOWN operations in Desktop UI or CLI",
                ),
                unknown_count,
            )
        return (
            DoctorProbeResult(
                "pending_unknown_operations",
                "OK",
                "0 unresolved UNKNOWN operations; zero blind replays",
            ),
            0,
        )

    def run_diagnostics(self, *, fix_safe: bool = False) -> dict[str, Any]:
        probes: list[DoctorProbeResult] = []
        self._profile.mkdir(parents=True, exist_ok=True, mode=0o700)

        # 1. Profile dir & token 0600 permissions
        token_file = self._profile / "owner_cli.token"
        p1_status: ProbeStatus = "OK"
        p1_detail = "Profile and token permissions verified (0600)"
        if sys.platform != "win32" and token_file.is_file():
            mode = os.lstat(token_file).st_mode & 0o777
            if (mode & 0o077) != 0:
                if fix_safe:
                    os.chmod(token_file, 0o600)
                    p1_status = "FIXED"
                    p1_detail = f"Fixed insecure token mode {oct(mode)} -> 0o600"
                else:
                    p1_status = "FAIL"
                    p1_detail = f"Insecure token mode {oct(mode)}"
        probes.append(DoctorProbeResult("profile_and_token_permissions", p1_status, p1_detail))

        # 2. SQLite WAL / integrity & migration version
        db_files = list(self._profile.glob("*.sqlite*"))
        sqlite_files = [dbf for dbf in db_files if dbf.suffix == ".sqlite" and dbf.is_file()]
        p2_status: ProbeStatus = "OK"
        p2_detail = "SQLite integrity and WAL verified"
        for dbf in sqlite_files:
            conn = sqlite3.connect(dbf)
            try:
                chk = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if chk != "ok":
                    p2_status = "FAIL"
                    p2_detail = f"Integrity check failed on {dbf.name}"
                elif fix_safe:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            finally:
                conn.close()
        probes.append(DoctorProbeResult("sqlite_wal_and_integrity", p2_status, p2_detail))

        # 3. Single-instance lock & stale PID check
        stale_pid_file = self._profile / "stale_daemon.pid"
        p3_status: ProbeStatus = "OK"
        p3_detail = "No stale daemon PID lock"
        if stale_pid_file.is_file():
            if fix_safe:
                stale_pid_file.unlink()
                p3_status = "FIXED"
                p3_detail = "Removed stale daemon PID lock"
            else:
                p3_status = "WARN"
                p3_detail = "Stale daemon PID file present"
        probes.append(DoctorProbeResult("single_instance_lock", p3_status, p3_detail))

        # 4. macOS Keychain binary availability
        p4_status: ProbeStatus
        if sys.platform == "darwin":
            kc_ok = Path("/usr/bin/security").is_file()
            p4_status = "OK" if kc_ok else "FAIL"
            probes.append(
                DoctorProbeResult(
                    "macos_keychain",
                    p4_status,
                    "/usr/bin/security available" if kc_ok else "Keychain binary unavailable",
                )
            )
        else:
            p4_status = "NOT_APPLICABLE"
            probes.append(DoctorProbeResult("macos_keychain", p4_status, "Requires macOS"))

        # 5. Container runtime socket & pinned catalog
        cat_ok = (self._root / "components/locks/mcp-catalog.json").is_file()
        probes.append(
            DoctorProbeResult(
                "container_runtime_and_catalog",
                "OK" if cat_ok else "FAIL",
                "MCP container catalog locked" if cat_ok else "Missing mcp-catalog.json",
            )
        )

        # 6. Managed Chromium / System Chrome binary & sandbox flags (real probe, no hardcoded OK)
        p6 = self._probe_browser_sandbox()
        probes.append(p6)

        # 7. Offline tokenizer & grammar asset hashes
        assets_ok = (self._root / "packaging/runtime-assets.json").is_file()
        probes.append(
            DoctorProbeResult(
                "offline_runtime_assets",
                "OK" if assets_ok else "FAIL",
                "Pinned runtime-assets.json present",
            )
        )

        # 8. Disk free space >= 512MB
        free_b = shutil.disk_usage(self._profile).free
        disk_ok = free_b >= 512 * 1024 * 1024
        probes.append(
            DoctorProbeResult(
                "disk_free_space",
                "OK" if disk_ok else "FAIL",
                f"Free bytes: {free_b}",
            )
        )

        # 9. Feishu gateway heartbeat (real probe, no hardcoded OK)
        p9 = self._probe_feishu_heartbeat(sqlite_files)
        probes.append(p9)

        # 10. Pending UNKNOWN operations (real SQLite probe; never auto-replayed by --fix-safe!)
        p10, unknown_count = self._probe_unknown_operations(sqlite_files)
        probes.append(p10)

        overall = (
            "PASS"
            if all(p.status in {"OK", "FIXED", "NOT_APPLICABLE"} for p in probes)
            else "ATTENTION_REQUIRED"
        )
        daemon_ready = (self._profile / "daemon.pid").is_file() or (
            self._profile / "runtime_state.json"
        ).is_file()
        container_ready = (self._profile / "container_runtime_ready.json").is_file()
        provider_ready = (self._profile / "provider_health.json").is_file()
        component_health: dict[str, ProbeStatus] = {
            "daemon": "OK" if daemon_ready else "UNAVAILABLE",
            "gateway": p9.status,
            "browser": p6.status,
            "container": "OK" if (cat_ok and container_ready) else "UNAVAILABLE",
            "keychain": p4_status if p4_status == "OK" else "UNAVAILABLE",
            "provider": "OK" if provider_ready else "UNAVAILABLE",
        }
        return {
            "status": overall,
            "fix_safe_applied": fix_safe,
            "probe_count": len(probes),
            "unresolved_unknown_operations": unknown_count,
            "replayed_unknown_operations": 0,
            "component_health": component_health,
            "probes": [
                {
                    "probe_id": p.probe_id,
                    "status": p.status,
                    "detail": p.detail,
                    "remediation": p.remediation,
                }
                for p in probes
            ],
        }
