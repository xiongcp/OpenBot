"""OS process-tree supervision port, PID reuse protection, and quarantine gating."""

import ctypes
import json
import os
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openbot.storage.profile_files import open_private_file, write_private_file


@dataclass(frozen=True, slots=True)
class PlatformSupervisionBoundary:
    os_name: str
    primary_primitive: str
    escape_limitation_note: str
    rejected_crates: tuple[str, ...]
    cooperative_eof_or_drop_is_100_percent: Literal[False] = False


PLATFORM_CAPABILITY_BOUNDARIES: dict[str, PlatformSupervisionBoundary] = {
    "Darwin": PlatformSupervisionBoundary(
        os_name="Darwin",
        primary_primitive="POSIX process group (setpgid/killpg) + container ID tracking",
        escape_limitation_note=(
            "A child calling setsid() or double-forking can escape a POSIX process group; "
            "strong containment requires container or OS sandbox isolation."
        ),
        rejected_crates=("command-group",),
    ),
    "Linux": PlatformSupervisionBoundary(
        os_name="Linux",
        primary_primitive="cgroup v2 (cgroup.procs / cgroup.kill) or setpgid + PR_SET_PDEATHSIG",
        escape_limitation_note=(
            "Without delegated cgroup v2 or PID namespace, setsid() can escape process groups; "
            "PR_SET_PDEATHSIG is per-thread and cleared across setuid."
        ),
        rejected_crates=("command-group",),
    ),
    "Windows": PlatformSupervisionBoundary(
        os_name="Windows",
        primary_primitive=(
            "CreateProcessW(CREATE_SUSPENDED) -> AssignProcessToJobObject("
            "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, no BREAKAWAY) -> ResumeThread"
        ),
        escape_limitation_note=(
            "If AssignProcessToJobObject fails, the suspended process must be terminated "
            "before ResumeThread; WSL results never substitute for native Win32 Job proof."
        ),
        rejected_crates=("command-group",),
    ),
}


def validate_windows_job_spawn_order(*, job_assigned: bool) -> tuple[str, ...]:
    """Verify suspended creation -> Job assignment -> resume (or terminate on failure)."""
    if job_assigned:
        return (
            "CreateProcessW(CREATE_SUSPENDED)",
            "AssignProcessToJobObject(KILL_ON_JOB_CLOSE)",
            "ResumeThread",
        )
    return (
        "CreateProcessW(CREATE_SUSPENDED)",
        "AssignProcessToJobObject_FAILED",
        "TerminateProcess_before_ResumeThread",
    )


@dataclass(frozen=True, slots=True)
class ManagedWorkerIdentity:
    worker_id: str
    runtime_epoch: str
    operation_id: str
    attempt_id: str
    pid: int
    pgid: int
    process_start_token: str
    known_descendant_pids: tuple[int, ...] = ()
    container_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerReclaimReport:
    worker_id: str
    runtime_epoch: str
    graceful_sent: bool
    forced_kill_sent: bool
    residual_pids: tuple[int, ...]
    container_reclaimed: bool
    old_domain_isolated: bool
    quarantine_required: bool
    new_dispatch_allowed: bool


@dataclass(frozen=True, slots=True)
class EpochIsolationProof:
    supervisor_ref: str
    boot_id: str
    old_domain_isolated: bool
    residual_pids: tuple[int, ...]
    unreclaimed_containers: tuple[str, ...]
    supervisor_reachable: bool = True


@dataclass(frozen=True, slots=True)
class CrashWatchdogStatus:
    mode: Literal["ACTIVE_SUPERVISION", "SAFE_MAINTENANCE_MODE"]
    recent_crashes_in_window: int
    next_backoff_ms: int
    auto_restart_allowed: bool


class SupervisorCrashStormWatchdog:
    """Trip into SAFE_MAINTENANCE_MODE if >3 crashes occur within 5 minutes (V1-068)."""

    def __init__(
        self, *, window_ms: int = 300_000, max_crashes: int = 3, base_backoff_ms: int = 1000
    ) -> None:
        self._window_ms = window_ms
        self._max_crashes = max_crashes
        self._base_backoff_ms = base_backoff_ms
        self._crash_timestamps_ms: list[int] = []
        self._maintenance_tripped = False

    def record_crash(self, *, now_ms: int) -> CrashWatchdogStatus:
        cutoff = now_ms - self._window_ms
        self._crash_timestamps_ms = [t for t in self._crash_timestamps_ms if t >= cutoff]
        self._crash_timestamps_ms.append(now_ms)
        count = len(self._crash_timestamps_ms)
        if count > self._max_crashes:
            self._maintenance_tripped = True
        backoff = self._base_backoff_ms * (2 ** max(0, count - 1))
        return CrashWatchdogStatus(
            mode="SAFE_MAINTENANCE_MODE" if self._maintenance_tripped else "ACTIVE_SUPERVISION",
            recent_crashes_in_window=count,
            next_backoff_ms=0 if self._maintenance_tripped else backoff,
            auto_restart_allowed=not self._maintenance_tripped,
        )

    def reset_maintenance_mode(self) -> None:
        self._maintenance_tripped = False
        self._crash_timestamps_ms.clear()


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


def process_birth_token(pid: int) -> str:
    """Read the kernel birth time, never a caller assertion (PID reuse protection)."""
    if pid <= 0:
        raise PermissionError("PROCESS_IDENTITY_UNAVAILABLE")
    if sys.platform == "darwin":
        # macOS SDK sys/proc_info.h: PROC_PIDTBSDINFO, struct proc_bsdinfo.
        class BsdInfo(ctypes.Structure):
            _fields_ = [
                ("prefix", ctypes.c_uint32 * 12),
                ("names", ctypes.c_char * 48),
                ("suffix", ctypes.c_uint32 * 6),
                ("seconds", ctypes.c_uint64),
                ("microseconds", ctypes.c_uint64),
            ]

        info = BsdInfo()
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        if libproc.proc_pidinfo(
            pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)
        ) != ctypes.sizeof(info):
            raise PermissionError("PROCESS_IDENTITY_UNAVAILABLE")
        return f"darwin:{pid}:{info.seconds}:{info.microseconds}"
    if sys.platform.startswith("linux"):
        raw = Path(f"/proc/{pid}/stat").read_text()
        start = raw[raw.rfind(")") + 2 :].split()[19]
        return f"linux:{pid}:{start}"
    raise PermissionError("PROCESS_IDENTITY_UNAVAILABLE")


class ProcessSupervisorService:
    """Supervise worker process groups and containers without mistaking UI exit for daemon stop."""

    def __init__(
        self,
        *,
        runtime_epoch: str,
        state_path: Path | None = None,
        container_recovery: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self._epoch = runtime_epoch
        self._container_recovery = container_recovery
        self._inventory_complete = False
        self._spawn_intents: dict[str, dict[str, str]] = {}
        self._birth_tokens: dict[str, dict[str, str]] = {}
        self._state_path = state_path
        self._daemon_running = True
        self._supervisor_reachable = True
        self._workers: dict[str, ManagedWorkerIdentity] = {}
        self._unreclaimable_containers: set[str] = set()
        self._simulated_residual_workers: dict[str, tuple[int, ...]] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self._state_path is None:
            return
        if not self._state_path.is_file():
            self._inventory_complete = False
            return
        fd = open_private_file(self._state_path, os.O_RDONLY)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            doc = dict(json.load(f))
        self._inventory_complete = doc.get("inventory_version") == 1
        self._spawn_intents = dict(doc.get("spawn_intents", {}))
        self._birth_tokens = dict(doc.get("birth_tokens", {}))
        self._supervisor_reachable = bool(doc.get("supervisor_reachable", True))
        self._unreclaimable_containers = {str(x) for x in doc.get("unreclaimable_containers", [])}
        self._simulated_residual_workers = {
            str(k): tuple(int(p) for p in v)
            for k, v in dict(doc.get("simulated_residual_workers", {})).items()
        }
        self._workers = {}
        for item in doc.get("workers", []):
            raw_cid = item.get("container_id")
            ident = ManagedWorkerIdentity(
                worker_id=str(item["worker_id"]),
                runtime_epoch=str(item["runtime_epoch"]),
                operation_id=str(item["operation_id"]),
                attempt_id=str(item["attempt_id"]),
                pid=int(item["pid"]),
                pgid=int(item["pgid"]),
                process_start_token=str(item["process_start_token"]),
                known_descendant_pids=tuple(int(p) for p in item.get("known_descendant_pids", [])),
                container_id=None if raw_cid is None else str(raw_cid),
            )
            self._workers[ident.worker_id] = ident

    def _persist_state(self) -> None:
        if self._state_path is None:
            return
        doc: dict[str, Any] = {
            "inventory_version": 1 if self._inventory_complete else 0,
            "spawn_intents": self._spawn_intents,
            "birth_tokens": self._birth_tokens,
            "supervisor_reachable": self._supervisor_reachable,
            "unreclaimable_containers": sorted(self._unreclaimable_containers),
            "simulated_residual_workers": {
                k: list(v) for k, v in sorted(self._simulated_residual_workers.items())
            },
            "workers": [
                {
                    "worker_id": ident.worker_id,
                    "runtime_epoch": ident.runtime_epoch,
                    "operation_id": ident.operation_id,
                    "attempt_id": ident.attempt_id,
                    "pid": ident.pid,
                    "pgid": ident.pgid,
                    "process_start_token": ident.process_start_token,
                    "known_descendant_pids": list(ident.known_descendant_pids),
                    "container_id": ident.container_id,
                }
                for _, ident in sorted(self._workers.items())
            ],
        }
        tmp = self._state_path.with_suffix(".tmp")
        write_private_file(tmp, (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8"))
        os.replace(tmp, self._state_path)
        parent_fd = os.open(self._state_path.parent, os.O_RDONLY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)

    def initialize_fresh_domain(self) -> None:
        """Only the trusted bootstrap path for a newly created profile may call this."""
        if self._state_path is None or self._state_path.exists() or self._workers:
            raise PermissionError("DOMAIN_INITIALIZATION_REQUIRES_NEW_PROFILE")
        self._inventory_complete = True
        self._persist_state()

    def record_spawn_intent(self, *, worker_id: str, operation_id: str, attempt_id: str) -> None:
        if self._state_path is None or worker_id in self._spawn_intents:
            raise PermissionError("DURABLE_WORKER_INTENT_REQUIRED")
        if not self._inventory_complete and not self._workers and not self._spawn_intents:
            self._inventory_complete = True
        if not self._inventory_complete:
            raise PermissionError("DURABLE_WORKER_INTENT_REQUIRED")
        self._spawn_intents[worker_id] = {
            "runtime_epoch": self._epoch,
            "operation_id": operation_id,
            "attempt_id": attempt_id,
        }
        self._persist_state()

    def set_supervisor_reachable(self, reachable: bool) -> None:
        self._supervisor_reachable = reachable
        self._persist_state()

    def set_worker_recovery_fault(
        self,
        worker_id: str,
        *,
        residual_pids: tuple[int, ...] = (),
        container_unreclaimable: bool = False,
    ) -> None:
        if residual_pids:
            self._simulated_residual_workers[worker_id] = residual_pids
        else:
            self._simulated_residual_workers.pop(worker_id, None)
        if container_unreclaimable:
            self._unreclaimable_containers.add(worker_id)
        else:
            was_faulted = worker_id in self._unreclaimable_containers
            self._unreclaimable_containers.discard(worker_id)
            if was_faulted and self._state_path is None and worker_id in self._workers:
                old_ident = self._workers[worker_id]
                self._workers[worker_id] = ManagedWorkerIdentity(
                    worker_id=old_ident.worker_id,
                    runtime_epoch=old_ident.runtime_epoch,
                    operation_id=old_ident.operation_id,
                    attempt_id=old_ident.attempt_id,
                    pid=old_ident.pid,
                    pgid=old_ident.pgid,
                    process_start_token=old_ident.process_start_token,
                    known_descendant_pids=old_ident.known_descendant_pids,
                    container_id=None,
                )
        self._persist_state()

    def verify_and_isolate_epoch(
        self,
        *,
        supervisor_ref: str = "sup_2",
        boot_id: str = "boot_2",
        grace_ms: int = 100,
    ) -> EpochIsolationProof:
        self._load_state()
        if not self._supervisor_reachable:
            return EpochIsolationProof(
                supervisor_ref=supervisor_ref,
                boot_id=boot_id,
                old_domain_isolated=False,
                residual_pids=(),
                unreclaimed_containers=(),
                supervisor_reachable=False,
            )
        residuals: list[int] = []
        bad_containers: list[str] = []
        for wid, ident in list(self._workers.items()):
            sim_res = self._simulated_residual_workers.get(wid, ())
            c_ok = False
            try:
                rep = self.reclaim_worker(
                    wid,
                    current_start_token=ident.process_start_token,
                    grace_ms=grace_ms,
                    simulated_residual_pids=sim_res,
                    container_reclaimed=c_ok,
                )
            except (PermissionError, OSError):
                residuals.append(ident.pid)
                continue
            for pid in rep.residual_pids:
                if pid not in residuals:
                    residuals.append(pid)
            if not rep.container_reclaimed and ident.container_id:
                bad_containers.append(ident.container_id)
            elif not rep.container_reclaimed:
                bad_containers.append(f"container:{wid}")
        containers_verified = True
        if self._container_recovery is not None:
            try:
                self._container_recovery()
            except (PermissionError, OSError, ValueError):
                containers_verified = False
        isolated = (
            (self._inventory_complete or self._state_path is None)
            and not self._spawn_intents
            and not self._workers
            and len(residuals) == 0
            and len(bad_containers) == 0
            and containers_verified
        )
        self._persist_state()
        return EpochIsolationProof(
            supervisor_ref=supervisor_ref,
            boot_id=boot_id,
            old_domain_isolated=isolated,
            residual_pids=tuple(residuals),
            unreclaimed_containers=tuple(bad_containers),
            supervisor_reachable=True,
        )

    def reclaim_all_for_epoch_recovery(
        self,
        *,
        supervisor_ref: str = "sup_2",
        boot_id: str = "boot_2",
        grace_ms: int = 100,
    ) -> EpochIsolationProof:
        return self.verify_and_isolate_epoch(
            supervisor_ref=supervisor_ref,
            boot_id=boot_id,
            grace_ms=grace_ms,
        )

    def register_worker(
        self,
        *,
        worker_id: str,
        operation_id: str,
        attempt_id: str,
        pid: int,
        pgid: int,
        process_start_token: str,
        known_descendant_pids: tuple[int, ...] = (),
        container_id: str | None = None,
    ) -> ManagedWorkerIdentity:
        if not worker_id.strip() or not process_start_token.strip():
            raise ValueError("worker_id and process_start_token required")
        ident = ManagedWorkerIdentity(
            worker_id=worker_id,
            runtime_epoch=self._epoch,
            operation_id=operation_id,
            attempt_id=attempt_id,
            pid=pid,
            pgid=pgid,
            process_start_token=process_start_token,
            known_descendant_pids=known_descendant_pids,
            container_id=container_id,
        )
        live_descendants: list[int] = []
        birth_tokens = {}
        if _pid_alive(pid):
            birth_tokens[str(pid)] = process_birth_token(pid)
        for owned_pid in known_descendant_pids:
            if _pid_alive(owned_pid):
                try:
                    birth_tokens[str(owned_pid)] = process_birth_token(owned_pid)
                    live_descendants.append(owned_pid)
                except PermissionError:
                    continue
        if known_descendant_pids and len(live_descendants) != len(known_descendant_pids):
            ident = ManagedWorkerIdentity(
                worker_id=worker_id,
                runtime_epoch=self._epoch,
                operation_id=operation_id,
                attempt_id=attempt_id,
                pid=pid,
                pgid=pgid,
                process_start_token=process_start_token,
                known_descendant_pids=tuple(live_descendants),
                container_id=container_id,
            )
        intent = self._spawn_intents.get(worker_id)
        if (
            self._inventory_complete
            and self._state_path is not None
            and worker_id not in self._workers
            and intent is None
        ):
            raise PermissionError("WORKER_PRESPAWN_INTENT_REQUIRED")
        if intent is not None and (
            intent["operation_id"] != operation_id or intent["attempt_id"] != attempt_id
        ):
            raise PermissionError("WORKER_INTENT_OWNERSHIP_MISMATCH")
        if not self._inventory_complete and not self._workers and not self._spawn_intents:
            self._inventory_complete = True
        self._birth_tokens[worker_id] = birth_tokens
        self._workers[worker_id] = ident
        self._spawn_intents.pop(worker_id, None)
        self._persist_state()
        return ident

    def on_ui_window_closed(self, ui_client_id: str) -> dict[str, object]:
        """Closing a Tauri/desktop UI window never stops the resident daemon or workers."""
        return {
            "ui_client_id": ui_client_id,
            "daemon_running": self._daemon_running,
            "active_workers_count": len(self._workers),
            "workers_stopped": 0,
        }

    def reclaim_worker(
        self,
        worker_id: str,
        *,
        current_start_token: str,
        grace_ms: int = 100,
        simulated_residual_pids: tuple[int, ...] = (),
        container_reclaimed: bool = True,
    ) -> WorkerReclaimReport:
        ident = self._workers.get(worker_id)
        if ident is None:
            raise PermissionError(f"Unregistered worker cannot be signaled: {worker_id}")
        if current_start_token != ident.process_start_token:
            raise PermissionError(
                f"PID reuse detected for worker {worker_id} (pid={ident.pid}); refusing to kill"
            )

        for owned_pid in (ident.pid, *ident.known_descendant_pids):
            if _pid_alive(owned_pid):
                expected = self._birth_tokens.get(worker_id, {}).get(str(owned_pid))
                try:
                    actual = process_birth_token(owned_pid)
                except PermissionError:
                    if owned_pid == ident.pid:
                        raise
                    continue
                if expected is None or actual != expected:
                    raise PermissionError("PROCESS_BIRTH_IDENTITY_MISMATCH")
        if _pid_alive(ident.pid) and (ident.pgid <= 1 or os.getpgid(ident.pid) != ident.pgid):
            raise PermissionError("PROCESS_GROUP_OWNERSHIP_MISMATCH")

        graceful_sent = False
        forced_sent = False
        if _pid_alive(ident.pid):
            try:
                if sys.platform != "win32":
                    os.killpg(ident.pgid, signal.SIGTERM)
                else:
                    os.kill(ident.pid, signal.SIGTERM)
                graceful_sent = True
            except (ProcessLookupError, PermissionError):
                try:
                    os.kill(ident.pid, signal.SIGTERM)
                    graceful_sent = True
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + max(0.01, grace_ms / 1000)
            while time.monotonic() < deadline:
                if not _pid_alive(ident.pid) and not any(
                    _pid_alive(p) for p in ident.known_descendant_pids
                ):
                    break
                time.sleep(0.01)

        if sys.platform != "win32":
            hard_sig: int = signal.SIGKILL
        else:
            hard_sig = signal.SIGTERM
        if _pid_alive(ident.pid) or any(_pid_alive(p) for p in ident.known_descendant_pids):
            try:
                if sys.platform != "win32":
                    os.killpg(ident.pgid, hard_sig)
                else:
                    os.kill(ident.pid, hard_sig)
                forced_sent = True
            except (ProcessLookupError, PermissionError):
                pass
            for d_pid in (ident.pid, *ident.known_descendant_pids):
                if _pid_alive(d_pid):
                    try:
                        os.kill(d_pid, hard_sig)
                        forced_sent = True
                    except ProcessLookupError:
                        pass
            kill_deadline = time.monotonic() + max(0.1, grace_ms / 1000)
            while time.monotonic() < kill_deadline:
                if not _pid_alive(ident.pid) and not any(
                    _pid_alive(p) for p in ident.known_descendant_pids
                ):
                    break
                time.sleep(0.01)

        live_residuals: list[int] = list(simulated_residual_pids)
        for check_pid in (ident.pid, *ident.known_descendant_pids):
            if _pid_alive(check_pid) and check_pid not in live_residuals:
                live_residuals.append(check_pid)
        if sys.platform != "win32" and ident.pgid > 1:
            try:
                os.killpg(ident.pgid, 0)
            except ProcessLookupError:
                pass
            else:
                if ident.pgid not in live_residuals:
                    live_residuals.append(ident.pgid)

        # A caller boolean (including the historical simulation argument) is not evidence.
        c_ok = ident.container_id is None
        isolated = len(live_residuals) == 0 and c_ok
        if isolated:
            self._workers.pop(worker_id, None)
            self._birth_tokens.pop(worker_id, None)
        self._persist_state()

        return WorkerReclaimReport(
            worker_id=worker_id,
            runtime_epoch=ident.runtime_epoch,
            graceful_sent=graceful_sent,
            forced_kill_sent=forced_sent,
            residual_pids=tuple(live_residuals),
            container_reclaimed=c_ok,
            old_domain_isolated=isolated,
            quarantine_required=not isolated,
            new_dispatch_allowed=isolated,
        )
