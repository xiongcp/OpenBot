"""User-session daemon installer forbidding system services and preserving workspaces (OB-068)."""

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openbot.cli import CliApiSession, discover_cli_session
from openbot.storage.profile_files import prepare_profile_directory

_OS_SERVICE_KINDS = {
    "Darwin": "macos_launchd_user_agent",
    "Linux": "linux_systemd_user_unit",
    "Windows": "windows_user_logon_task",
}


@dataclass(frozen=True, slots=True)
class InstalledUserServiceRecord:
    os_name: str
    kind: str
    manifest_path: Path
    scope: str
    label: str = "com.openbot.user-daemon"
    plist_path: Path | None = None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            if waited_pid == pid:
                return False
        except ChildProcessError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class UserDaemonInstaller:
    """Install/uninstall user-session daemon manifests while preserving workspaces."""

    def __init__(
        self,
        *,
        service_dir: Path,
        workspace_dir: Path,
        profile_dir: Path | None = None,
        session_discoverer: Callable[[Path], CliApiSession | None] | None = None,
    ) -> None:
        self._service_dir = service_dir.resolve()
        self._workspace_dir = workspace_dir.resolve()
        self._profile_dir = (
            profile_dir.resolve() if profile_dir is not None else (self._service_dir / "profile")
        )
        self._active_proc: subprocess.Popen[str] | None = None
        self._session_discoverer = session_discoverer

    def install(
        self,
        *,
        os_name: str,
        scope: str,
        spawn_from_tauri_ui: bool,
        profile_id: str = "pro_test1",
    ) -> InstalledUserServiceRecord:
        if scope != "user_session":
            raise PermissionError(f"SYSTEM_SERVICE_SCOPE_FORBIDDEN: {scope}")
        if spawn_from_tauri_ui:
            raise PermissionError("TAURI_DIRECT_DAEMON_SPAWN_FORBIDDEN")
        kind = _OS_SERVICE_KINDS.get(os_name)
        if kind is None:
            raise ValueError(f"Unsupported OS: {os_name}")
        self._service_dir.mkdir(parents=True, exist_ok=True)
        prepare_profile_directory(self._profile_dir)
        label = f"com.openbot.user-daemon.{profile_id}"
        manifest_path = self._service_dir / "openbot-user-daemon.json"
        plist_path: Path | None = None
        if os_name == "Darwin":
            plist_path = self._service_dir / f"{label}.plist"
            plist_doc = {
                "Label": label,
                "ProgramArguments": [
                    sys.executable,
                    "-m",
                    "openbot",
                    "daemon",
                    "serve",
                    "--profile-dir",
                    str(self._profile_dir),
                    "--profile-id",
                    profile_id,
                    "--workspace-root",
                    str(self._workspace_dir),
                ],
                "WorkingDirectory": str(self._workspace_dir),
                "StandardOutPath": str(self._service_dir / "daemon.stdout.log"),
                "StandardErrorPath": str(self._service_dir / "daemon.stderr.log"),
                "RunAtLoad": False,
                "KeepAlive": False,
                "EnvironmentVariables": {
                    "PATH": "/usr/bin:/bin",
                    "PYTHONNOUSERSITE": "1",
                },
            }
            plist_path.write_bytes(plistlib.dumps(plist_doc))
            if Path("/usr/bin/plutil").is_file() and sys.platform == "darwin":
                chk = subprocess.run(
                    ["/usr/bin/plutil", "-lint", str(plist_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if chk.returncode != 0:
                    raise RuntimeError(f"Invalid launchd plist: {chk.stdout} {chk.stderr}")

        manifest_path.write_text(
            json.dumps(
                {
                    "label": label,
                    "profile_id": profile_id,
                    "os_name": os_name,
                    "kind": kind,
                    "scope": "user_session",
                    "workspace_dir": str(self._workspace_dir),
                    "profile_dir": str(self._profile_dir),
                    "plist_path": str(plist_path) if plist_path else None,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return InstalledUserServiceRecord(
            os_name=os_name,
            kind=kind,
            manifest_path=manifest_path,
            scope=scope,
            label=label,
            plist_path=plist_path,
        )

    def status(self) -> dict[str, Any]:
        manifest_path = self._service_dir / "openbot-user-daemon.json"
        manifest_present = manifest_path.is_file()
        session_path = self._profile_dir / "daemon_session.json"
        if not session_path.is_file():
            return {
                "manifest_present": manifest_present,
                "running": False,
                "pid": None,
                "health_ok": False,
                "client_snapshot_ready": False,
            }
        meta = json.loads(session_path.read_text(encoding="utf-8"))
        pid = int(meta.get("pid", 0))
        alive = _pid_alive(pid)
        health_ok = False
        client_snapshot_ready = False
        if alive:
            try:
                ses = (
                    self._session_discoverer(self._profile_dir)
                    if self._session_discoverer is not None
                    else discover_cli_session(self._profile_dir, timeout_seconds=1.5)
                )
                if ses is not None:
                    resp = ses.call("GET", "/v1/health")
                    if resp.status_code == 200 and resp.json().get("status") == "ok":
                        health_ok = True
                        s_resp = ses.call("GET", "/v1/client/settings")
                        r_resp = ses.call("GET", "/v1/client/runs")
                        client_snapshot_ready = (
                            s_resp.status_code == 200 and r_resp.status_code == 200
                        )
            except Exception as exc:
                last_err = str(exc)
                health_ok = False
                client_snapshot_ready = False
        return {
            "manifest_present": manifest_present,
            "running": alive and health_ok and client_snapshot_ready,
            "pid": pid if alive else None,
            "host": meta.get("host"),
            "runtime_epoch": meta.get("runtime_epoch"),
            "health_ok": health_ok,
            "client_snapshot_ready": client_snapshot_ready,
            "last_error": locals().get("last_err"),
        }

    def start_daemon(
        self,
        *,
        profile_id: str = "pro_test1",
        workspace_id: str = "wsp_test1",
        runtime_epoch: str | None = None,
    ) -> dict[str, Any]:
        cur = self.status()
        if cur["running"]:
            raise PermissionError(f"PROFILE_LOCK_HELD: daemon already running (pid={cur['pid']})")
        prepare_profile_directory(self._profile_dir)
        cmd = [
            sys.executable,
            "-m",
            "openbot",
            "daemon",
            "serve",
            "--profile-dir",
            str(self._profile_dir),
            "--profile-id",
            profile_id,
            "--workspace-id",
            workspace_id,
            "--workspace-root",
            str(self._workspace_dir),
        ]
        if runtime_epoch is not None:
            cmd.extend(["--epoch", runtime_epoch])
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self._active_proc = proc
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        if not line:
            err = proc.stderr.read() if proc.stderr else ""
            proc.wait(timeout=5)
            raise PermissionError(f"Daemon failed to start: {err}")
        meta = json.loads(line)
        if meta.get("code") == "DAEMON_LOCK_OR_PERMISSION_ERROR":
            proc.wait(timeout=5)
            raise PermissionError(str(meta.get("message", "PROFILE_LOCK_HELD")))
        deadline = time.monotonic() + 5.0
        last_st: dict[str, Any] = {}
        try:
            while time.monotonic() < deadline:
                last_st = self.status()
                if last_st["running"] and last_st["pid"] == proc.pid:
                    return {
                        "running": True,
                        "pid": proc.pid,
                        "host": meta["host"],
                        "runtime_epoch": str(meta["runtime_epoch"]),
                        "client_snapshot_ready": True,
                    }
                time.sleep(0.02)
        except BaseException:
            self.stop_daemon()
            raise
        self.stop_daemon()
        raise RuntimeError(
            f"Daemon process started but health endpoint did not become ready: {last_st}"
        )

    def _verify_trusted_daemon_pid(self, pid: int, expected_epoch: str | None) -> bool:
        if pid <= 0 or not _pid_alive(pid):
            return False
        if (
            self._active_proc is not None
            and self._active_proc.pid == pid
            and self._active_proc.poll() is None
        ):
            return True
        lock_path = self._profile_dir / "daemon.lock"
        if lock_path.is_file():
            try:
                lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
                if int(lock_doc.get("pid", 0)) != pid:
                    return False
                if expected_epoch and lock_doc.get("runtime_epoch") != expected_epoch:
                    return False
            except Exception:
                return False
        if sys.platform != "win32" and Path("/bin/ps").is_file():
            res = subprocess.run(
                ["/bin/ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                check=False,
            )
            cmdline = res.stdout.strip()
            if "openbot" not in cmdline or str(self._profile_dir) not in cmdline:
                return False
        return True

    def stop_daemon(self) -> dict[str, Any]:
        session_path = self._profile_dir / "daemon_session.json"
        pid: int | None = None
        expected_epoch: str | None = None
        if session_path.is_file():
            try:
                meta = json.loads(session_path.read_text(encoding="utf-8"))
                pid = int(meta.get("pid", 0)) or None
                expected_epoch = str(meta["runtime_epoch"]) if meta.get("runtime_epoch") else None
            except Exception:
                pid = None
        stopped = False
        skipped_untrusted_pid = False
        if pid is not None and _pid_alive(int(pid)):
            if not self._verify_trusted_daemon_pid(int(pid), expected_epoch):
                skipped_untrusted_pid = True
            else:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if not _pid_alive(int(pid)):
                        break
                    time.sleep(0.02)
                if _pid_alive(int(pid)):
                    if sys.platform != "win32":
                        hard_sig: int = signal.SIGKILL
                    else:
                        hard_sig = signal.SIGTERM
                    try:
                        os.kill(int(pid), hard_sig)
                    except ProcessLookupError:
                        pass
                stopped = True
        if self._active_proc is not None:
            try:
                self._active_proc.wait(timeout=2)
            except Exception:
                pass
            self._active_proc = None
        if session_path.is_file():
            session_path.unlink()
            if not skipped_untrusted_pid:
                stopped = True
        return {
            "stopped": stopped,
            "pid": pid,
            "skipped_untrusted_pid": skipped_untrusted_pid,
            "workspace_preserved": self._workspace_dir.is_dir(),
        }

    def restart_daemon(
        self,
        *,
        profile_id: str = "pro_test1",
        workspace_id: str = "wsp_test1",
        new_epoch: str | None = None,
    ) -> dict[str, Any]:
        self.stop_daemon()
        return self.start_daemon(
            profile_id=profile_id, workspace_id=workspace_id, runtime_epoch=new_epoch
        )

    def preview_uninstall(
        self,
        *,
        secret_refs: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        manifest_path = self._service_dir / "openbot-user-daemon.json"
        plists = sorted(str(p) for p in self._service_dir.glob("*.plist"))
        return {
            "service_files_to_remove": [str(manifest_path), *plists],
            "optional_profile_data_dir": str(self._profile_dir),
            "optional_keychain_secret_refs": list(secret_refs),
            "protected_workspace_dir": str(self._workspace_dir),
            "default_preserve_profile_data": True,
            "default_preserve_keychain": True,
        }

    def _validate_safe_profile_removal_path(self, target_dir: Path) -> Path:
        resolved = target_dir.resolve()
        ws_resolved = self._workspace_dir.resolve()
        home_resolved = Path.home().resolve()
        if (
            resolved in {Path("/"), home_resolved, ws_resolved}
            or ws_resolved.is_relative_to(resolved)
            or resolved.is_relative_to(ws_resolved)
        ):
            raise PermissionError(
                f"UNINSTALL_FORBIDDEN_PROTECTED_PATH: refusing to delete {resolved}"
            )
        return resolved

    def uninstall(
        self,
        *,
        remove_profile_data: bool = False,
        remove_keychain_secrets: bool = False,
        secret_broker: Any | None = None,
        secret_refs: tuple[str, ...] = (),
        target_profile_dir: Path | None = None,
    ) -> dict[str, Any]:
        eff_profile_dir = (
            target_profile_dir if target_profile_dir is not None else self._profile_dir
        )
        if remove_profile_data:
            self._validate_safe_profile_removal_path(eff_profile_dir)
        self.stop_daemon()
        manifest_path = self._service_dir / "openbot-user-daemon.json"
        removed = False
        if manifest_path.is_file():
            manifest_path.unlink()
            removed = True
        for plist in self._service_dir.glob("*.plist"):
            plist.unlink()
        profile_data_removed = False
        if remove_profile_data:
            safe_dir = self._validate_safe_profile_removal_path(eff_profile_dir)
            if safe_dir.is_dir():
                shutil.rmtree(safe_dir)
                profile_data_removed = True
        revoked_secrets: list[str] = []
        if remove_keychain_secrets and secret_broker is not None:
            for ref in secret_refs:
                secret_broker.revoke(ref)
                revoked_secrets.append(ref)
        return {
            "manifest_removed": removed,
            "profile_data_removed": profile_data_removed,
            "profile_data_preserved": not profile_data_removed,
            "keychain_secrets_removed": tuple(revoked_secrets),
            "keychain_preserved": not remove_keychain_secrets,
            "workspace_preserved": self._workspace_dir.is_dir(),
        }
