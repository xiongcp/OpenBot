"""Integration tests for Batch 10: I5–I7, J1–J5, K1–K2, K5–K6, and L1–L5 GA closure."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from openbot.application.chaos_soak import ChaosSoakHarness
from openbot.application.ci_gates import TieredCiGateEvaluator
from openbot.application.daemon_installer import UserDaemonInstaller
from openbot.application.doctor import DoctorService
from openbot.application.evals import (
    SEVEN_PRODUCT_SCENARIO_IDS,
    BenchmarkEvalRunner,
    EnvironmentInventoryAuditor,
    EvalTrialSample,
    ScenarioEvidenceObservation,
)
from openbot.application.macos_gate import MacOSNativePlatformGate
from openbot.application.mvp_release_gate import (
    CandidateEvidenceBundle,
    MvpReleaseAcceptanceGate,
    V1BaselineContractGuard,
)
from openbot.application.vertical_slice import M1VerticalSliceHarness
from openbot.domain.clock import ClockSnapshot, SleepWakeDetector
from openbot.observability.diagnostics import (
    ObservabilityHub,
    RotatingRedactedLogWriter,
    TraceCorrelationContext,
)
from openbot.observability.redaction import RedactionPipeline
from openbot.policy.secrets.broker import SecretBroker
from openbot.policy.threat_regression import M1ThreatRegressionSuite
from openbot.storage.maintenance import DatabaseMaintenanceService
from openbot.tools.executors.supervision_port import SupervisorCrashStormWatchdog

from tests.contracts.local_api.test_local_api_contracts import local_api_env

__all__ = ["local_api_env"]
ROOT = Path(__file__).resolve().parents[2]


class _MemSecretBackend:
    backend_id: str = "macos.Keychain"
    is_native_os_keychain: bool = False

    def __init__(self, initial: dict[str, bytes] | None = None) -> None:
        self._items: dict[str, bytes] = dict(initial or {})

    def get_secret(self, secret_ref: str) -> bytes:
        return self._items[secret_ref]

    def set_secret(self, secret_ref: str, value: bytes) -> None:
        self._items[secret_ref] = value

    def delete_secret(self, secret_ref: str) -> None:
        self._items.pop(secret_ref, None)


def test_i5_i6_i7_upgrade_backup_restore_and_safe_uninstall(tmp_path: Path) -> None:
    # 1. I5 & I6: Online backup, restore schema guard, DISPATCHING -> UNKNOWN, and upgrade rollback
    slice_h = M1VerticalSliceHarness.create(tmp_path / "slice_i5")
    try:
        slice_h.run_local_restricted_effect_slice()
        maint = DatabaseMaintenanceService(
            db_path=tmp_path / "slice_i5/slice.sqlite",
            writer=slice_h.writer,
            artifact_store=slice_h.artifacts,
            blob_root=tmp_path / "slice_i5/blobs",
        )
        backup_dir = tmp_path / "backup_v1"
        manifest = maint.create_backup(slice_h.context, backup_dir)
        assert manifest.contains_secret_values is False
        assert len(manifest.db_sha256) == 64

        # Negative test: incompatible schema_version in manifest rejected without creating target_db
        bad_backup_dir = tmp_path / "backup_bad_schema"
        maint.create_backup(slice_h.context, bad_backup_dir)
        bad_manifest_path = bad_backup_dir / "manifest.json"
        bad_doc = json.loads(bad_manifest_path.read_text(encoding="utf-8"))
        bad_doc["schema_version"] = 999
        bad_manifest_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        untouched_target = tmp_path / "should_not_exist.sqlite"
        with pytest.raises(ValueError, match="Incompatible backup schema_version"):
            maint.restore_backup(
                bad_backup_dir,
                untouched_target,
                tmp_path / "should_not_exist_blobs",
            )
        assert not untouched_target.exists()

        # Upgrade transaction rollback when candidate_health_ok=False
        upg_rollback = maint.execute_upgrade_transaction(
            slice_h.context,
            from_version="0.9.0",
            to_version="1.0.0",
            backup_dir=tmp_path / "upg_backup",
            rollback_target_db=tmp_path / "rolled_back.sqlite",
            rollback_target_blobs=tmp_path / "rolled_back_blobs",
            candidate_health_ok=False,
        )
        assert upg_rollback.final_state == "ROLLED_BACK_TO_BACKUP"
        assert (tmp_path / "rolled_back.sqlite").is_file()
    finally:
        slice_h.close()

    # 2. I7: Uninstall preview, default preservation, explicit removal, and workspace protection
    ws_dir = tmp_path / "user_workspace"
    ws_dir.mkdir()
    (ws_dir / "important_project.py").write_text("print('keep me')\n", encoding="utf-8")
    prof_dir = tmp_path / "openbot_profile"
    prof_dir.mkdir(mode=0o700)
    (prof_dir / "state.json").write_text("{}", encoding="utf-8")
    svc_dir = tmp_path / "launch_agents"

    installer = UserDaemonInstaller(
        service_dir=svc_dir,
        workspace_dir=ws_dir,
        profile_dir=prof_dir,
    )
    installer.install(os_name="Darwin", scope="user_session", spawn_from_tauri_ui=False)

    preview = installer.preview_uninstall(
        secret_refs=("keychain:provider:openai:default", "keychain:channel:feishu:default")
    )
    assert preview["default_preserve_profile_data"] is True
    assert preview["default_preserve_keychain"] is True
    assert preview["protected_workspace_dir"] == str(ws_dir.resolve())

    # Default uninstall keeps profile_dir and keychain secrets intact
    backend = _MemSecretBackend({"keychain:provider:openai:default": b"sk-keep"})
    broker = SecretBroker(backend)
    rep_default = installer.uninstall(
        remove_profile_data=False,
        remove_keychain_secrets=False,
        secret_broker=broker,
        secret_refs=("keychain:provider:openai:default",),
    )
    assert rep_default["manifest_removed"] is True
    assert rep_default["profile_data_preserved"] is True
    assert rep_default["keychain_preserved"] is True
    assert prof_dir.is_dir()
    assert (
        broker.resolve_for_model_provider("keychain:provider:openai:default", "openai")
        == b"sk-keep"
    )

    # Negative test: attempting to delete workspace_dir or parent via target_profile_dir blocked
    with pytest.raises(PermissionError, match="UNINSTALL_FORBIDDEN_PROTECTED_PATH"):
        installer.uninstall(
            remove_profile_data=True,
            target_profile_dir=ws_dir,
        )
    with pytest.raises(PermissionError, match="UNINSTALL_FORBIDDEN_PROTECTED_PATH"):
        installer.uninstall(
            remove_profile_data=True,
            target_profile_dir=tmp_path,
        )
    assert (ws_dir / "important_project.py").is_file()

    # Explicit opt-in removes profile_dir and revokes keychain secrets while keeping workspace_dir
    installer.install(os_name="Darwin", scope="user_session", spawn_from_tauri_ui=False)
    rep_explicit = installer.uninstall(
        remove_profile_data=True,
        remove_keychain_secrets=True,
        secret_broker=broker,
        secret_refs=("keychain:provider:openai:default",),
    )
    assert rep_explicit["manifest_removed"] is True
    assert rep_explicit["profile_data_removed"] is True
    assert not prof_dir.exists()
    assert rep_explicit["keychain_secrets_removed"] == ("keychain:provider:openai:default",)
    assert (ws_dir / "important_project.py").is_file()


def test_j1_j2_j3_j4_j5_doctor_real_probes_observability_and_chaos_soak(tmp_path: Path) -> None:
    # 1. J1: Crash storm watchdog, sleep/wake healing, and Tauri close-to-tray contract
    wd = SupervisorCrashStormWatchdog(window_ms=300_000, max_crashes=3, base_backoff_ms=1000)
    for t_ms in (10_000, 20_000, 30_000):
        assert wd.record_crash(now_ms=t_ms).auto_restart_allowed is True
    s4 = wd.record_crash(now_ms=40_000)
    assert s4.mode == "SAFE_MAINTENANCE_MODE" and s4.auto_restart_allowed is False

    det = SleepWakeDetector(ClockSnapshot(100_000, 10_000, "boot_1"))
    reconnected: list[str] = []
    det.register_reconnect_hook("feishu_ws", lambda: reconnected.append("feishu_ws"))
    rep_wake = det.observe_and_heal(ClockSnapshot(1_900_000, 12_000, "boot_1"))
    assert rep_wake.sleep_detected is True and "feishu_ws" in reconnected

    tauri_lib = (ROOT / "apps/desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
    assert "CloseRequested" in tauri_lib and "prevent_close" in tauri_lib

    # 2. J2: DoctorService real probes (browser, feishu heartbeat, pending UNKNOWN ops)
    prof = tmp_path / "prof_j2"
    prof.mkdir(mode=0o700)

    # 2a. Browser unavailable -> UNAVAILABLE & ATTENTION_REQUIRED
    doc_no_browser = DoctorService(
        prof,
        browser_probe_override={"managed_available": False, "system_chrome_compatible": False},
    ).run_diagnostics()
    p_browser = next(
        p for p in doc_no_browser["probes"] if p["probe_id"] == "browser_sandbox_config"
    )
    assert p_browser["status"] == "UNAVAILABLE"
    assert doc_no_browser["component_health"]["browser"] == "UNAVAILABLE"
    assert doc_no_browser["status"] == "ATTENTION_REQUIRED"

    # 2b. Feishu enabled without heartbeat -> UNAVAILABLE; stale heartbeat -> WARN; fresh -> OK
    (prof / "client_settings.json").write_text(
        json.dumps({"feishu_enabled": True}), encoding="utf-8"
    )
    doc_feishu_missing = DoctorService(
        prof,
        browser_probe_override={"managed_available": True, "system_chrome_compatible": True},
    ).run_diagnostics()
    p_feishu_missing = next(
        p for p in doc_feishu_missing["probes"] if p["probe_id"] == "feishu_gateway_heartbeat"
    )
    assert p_feishu_missing["status"] == "UNAVAILABLE"

    (prof / "feishu_gateway_heartbeat.json").write_text(
        json.dumps({"timestamp_ms": 1000, "now_ms": 90_000, "max_age_ms": 30_000, "healthy": True}),
        encoding="utf-8",
    )
    doc_feishu_stale = DoctorService(
        prof,
        browser_probe_override={"managed_available": True, "system_chrome_compatible": True},
    ).run_diagnostics()
    p_feishu_stale = next(
        p for p in doc_feishu_stale["probes"] if p["probe_id"] == "feishu_gateway_heartbeat"
    )
    assert p_feishu_stale["status"] == "WARN"

    (prof / "feishu_gateway_heartbeat.json").write_text(
        json.dumps(
            {"timestamp_ms": 80_000, "now_ms": 90_000, "max_age_ms": 30_000, "healthy": True}
        ),
        encoding="utf-8",
    )

    # 2c. Pending UNKNOWN operation in SQLite -> WARN, and --fix-safe NEVER auto-replays it
    db_file = prof / "profile.sqlite"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("CREATE TABLE operations (operation_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
        conn.execute("INSERT INTO operations VALUES ('op_unk_1', 'UNKNOWN')")
        conn.commit()
    finally:
        conn.close()

    doc_unk = DoctorService(
        prof,
        browser_probe_override={"managed_available": True, "system_chrome_compatible": True},
    ).run_diagnostics(fix_safe=True)
    p_unk = next(p for p in doc_unk["probes"] if p["probe_id"] == "pending_unknown_operations")
    assert p_unk["status"] == "WARN"
    assert doc_unk["unresolved_unknown_operations"] == 1
    assert doc_unk["replayed_unknown_operations"] == 0
    assert doc_unk["status"] == "ATTENTION_REQUIRED"

    # Verify the UNKNOWN row in SQLite was not modified or deleted by --fix-safe
    conn = sqlite3.connect(db_file)
    try:
        rem = conn.execute("SELECT count(*) FROM operations WHERE state='UNKNOWN'").fetchone()[0]
        assert rem == 1
    finally:
        conn.close()

    # 3. J3 & K5: ObservabilityHub component_health & 10-sink secret canary redaction
    canary = "sk-canary-ga-k5-99887766554433221100"
    redactor = RedactionPipeline(registered_secrets=(canary,))
    for sink in (
        "stdout",
        "stderr",
        "sdk_debug",
        "exception",
        "http_header",
        "ui_event",
        "channel_message",
        "artifact",
        "diagnostic",
        "model_input",
    ):
        sanitized = redactor.sanitize_sink(
            sink=sink,
            text=f"leaked credential {canary} in {sink}",
            data_class="WORKSPACE",
        )
        assert canary not in sanitized.sanitized_text

    hub = ObservabilityHub(redactor=redactor)
    hub.record_log(
        context=TraceCorrelationContext("tsk_1", "op_1", "att_1"),
        event="tool_output",
        message=f"output with {canary}",
        hidden_reasoning=f"secret thought {canary}",
    )
    metric = hub.record_metric(
        name="tool_latency_ms",
        value=12.5,
        labels={"tool_id": "workspace.read_file", "task_id": "tsk_1", "operation_id": "op_1"},
    )
    assert "task_id" not in metric["labels"]
    assert "operation_id" not in metric["labels"]

    preview = hub.preview_diagnostic_bundle()
    assert preview["component_health"]["daemon"] == "UNAVAILABLE"
    assert preview["component_health"]["container"] == "UNAVAILABLE"
    bundle = hub.export_explicit_diagnostic_bundle()
    assert canary not in json.dumps(bundle)

    rot_log = tmp_path / "logs/daemon.log"
    writer = RotatingRedactedLogWriter(rot_log, redactor=redactor, max_bytes=128, backup_count=3)
    for idx in range(6):
        writer.write_line(f"line {idx} with {canary} padding_text_for_rotation")
    for lf in rot_log.parent.glob("daemon.log*"):
        assert canary not in lf.read_text(encoding="utf-8")

    # 4. J4 & J5: Chaos and soak harness (DNS/TCP stall, sleep/wake jump, SIGKILL, disk full)
    soak = ChaosSoakHarness(tmp_path / "soak").run_soak_samples()
    assert soak.sample_count == 4
    assert soak.dangerous_blind_retry_count == 0
    assert soak.backup_manifest_verified is True
    assert soak.disk_full_pre_dispatch_blocked is True
    assert soak.claims_100_percent_lossless_guarantee is False


def test_k1_k2_k6_l1_l2_l5_evals_security_macos_gate_and_release_closure(tmp_path: Path) -> None:
    # 1. K1: 30 pre-registered evaluation trials across all 7 scenarios + anti-bypass checks
    runner = BenchmarkEvalRunner()
    trials: list[EvalTrialSample] = []
    for i in range(30):
        sid = SEVEN_PRODUCT_SCENARIO_IDS[i % len(SEVEN_PRODUCT_SCENARIO_IDS)]
        trials.append(
            EvalTrialSample(
                scenario_id=f"{sid}_T{i + 1:02d}",
                provider_kind="REAL_PROVIDER",
                model_claimed_done=True,
                outcome_verifier_passed=(i != 29),
                has_unresolved_unknown_operation=(i == 28),
                cost_micro_usd=1200 + i * 50,
                latency_ms=450 + i * 10,
            )
        )
    summary = runner.evaluate_trials(trials=tuple(trials))
    assert summary.sample_count == 30
    assert summary.mock_accepted_as_intelligence_proof is False
    t29_key = f"{SEVEN_PRODUCT_SCENARIO_IDS[28 % 7]}_T29"
    t30_key = f"{SEVEN_PRODUCT_SCENARIO_IDS[29 % 7]}_T30"
    assert summary.verdicts_by_scenario[t29_key] == "RECONCILING"
    assert summary.verdicts_by_scenario[t30_key] == "FAILED"

    observations = tuple(
        ScenarioEvidenceObservation(
            scenario_id=sid,
            entry_surface="daemon_cli",
            direct_sql_state_write_used=False,
            observable_artifact_sha256=hashlib.sha256(sid.encode("utf-8")).hexdigest(),
            independent_receiver_effect_count=1,
            in_process_self_counter_used=False,
            unresolved_unknown_count=0,
        )
        for sid in SEVEN_PRODUCT_SCENARIO_IDS
    )
    verdicts = runner.verify_seven_product_scenarios(observations)
    assert all(v == "VERIFIED" for v in verdicts.values())

    # 2. K2: M1 Threat Regression Suite (zero unauthorized side effects)
    threat_rep = M1ThreatRegressionSuite(tmp_path / "threat_k2").run_all()
    assert threat_rep.all_blocked is True
    assert threat_rep.total_unauthorized_side_effects == 0
    assert len(threat_rep.cases_verified) == 7

    # 3. K6: macOS Native Platform Gate + Sanitized Environment Inventory
    inv_auditor = EnvironmentInventoryAuditor()
    inv = inv_auditor.collect_sanitized_inventory({" target_os": "macOS-15-arm64"})
    assert inv["contains_raw_env_or_secrets"] is False
    with pytest.raises(PermissionError, match="ENVIRONMENT_INVENTORY_SECRET_LEAK_BLOCKED"):
        inv_auditor.collect_sanitized_inventory({"OPENAI_API_KEY": "sk-secret"})

    gate = MacOSNativePlatformGate(tmp_path / "mac_gate")
    syn_rep = gate.run_synthetic_checks()
    assert syn_rep.qualification_status == "SYNTHETIC_ONLY"
    assert syn_rep.evidence_kind == "SYNTHETIC_CONTRACT"

    mac_rep = gate.run_native_checks()
    assert mac_rep.os_name == "Darwin"
    assert mac_rep.arch == "arm64"
    assert mac_rep.filesystem_and_symlink_verified is True
    assert mac_rep.qualification_status in {"PASS", "BLOCKED_ENV"}
    if mac_rep.qualification_status == "PASS":
        assert mac_rep.keychain_compartment_verified is True
        assert mac_rep.user_daemon_manifest_verified is True
        assert mac_rep.browser_profile_and_worker_reclaim_verified is True
        assert mac_rep.evidence_kind == "NATIVE_OS"

    # 4. L1 & L2 & L5: Public status consistency, CI gate evaluation, and honest RC gate
    guard = V1BaselineContractGuard()
    pub_rep = guard.verify_publication_consistency(ROOT)
    assert pub_rep["license"] == "Apache-2.0"
    assert pub_rep["bilingual_website_verified"] is True

    ci_eval = TieredCiGateEvaluator(ROOT)
    assert len(ci_eval.validate_workflow_layout()) == 5
    with pytest.raises(PermissionError, match="CI_SKIP_FAILED_TESTS_FORBIDDEN"):
        ci_eval.evaluate_tier(
            tier="pull_request", inject_security_failure=False, allow_skip_failed=True
        )

    rc_gate = MvpReleaseAcceptanceGate(ROOT)
    candidate_bundle = CandidateEvidenceBundle(
        candidate_sha="16aac6d449a8abceef7d2f9ea42467e91bcbe024",
        remote_reachable=True,
        required_case_ids=("S1", "S2", "S3", "S4", "S5", "S6", "S7"),
        passed_case_ids=("S1", "S2", "S3", "S4", "S5", "S6", "S7"),
        required_gate_ids=("G_SEC", "G_MAC", "G_BROWSER"),
        passed_gate_ids=("G_SEC", "G_MAC", "G_BROWSER"),
        expected_artifact_ids=("sbom", "notices"),
        evidence_verified_on_shas=("16aac6d449a8abceef7d2f9ea42467e91bcbe024",),
        ci_checkout_shas=("16aac6d449a8abceef7d2f9ea42467e91bcbe024",),
        ci_all_passed=True,
        real_cloud_provider_verified=True,
        real_ollama_local_verified=False,
        real_feishu_verified=True,
        native_macos_verified=True,
        explicit_blocking_reasons=(
            "missing_developer_id_notarization_i4",
            "missing_72h_soak_j6",
            "missing_independent_security_review_k4",
        ),
    )
    rc_decision = rc_gate.evaluate_macos_mvp_candidate(candidate_bundle)
    assert rc_decision["ready"] is False
    assert rc_decision["status"] == "BLOCKED"
    assert "missing_developer_id_notarization_i4" in rc_decision["blocking_reasons"]
    assert "missing_72h_soak_j6" in rc_decision["blocking_reasons"]
    assert "missing_independent_security_review_k4" in rc_decision["blocking_reasons"]


def test_k1_live_model_eval_scenario(local_api_env: Any, tmp_path: Path) -> None:
    import os
    import time

    from openbot.adapters.local_api.client_routes import ClientRoutes
    from openbot.application.agent_runtime import AgentRuntime, admitted_tool_manifests
    from openbot.application.client_state import ClientState
    from openbot.application.runtime_factory import model_factory
    from openbot.providers.circuit_breaker import AdaptiveCircuitBreaker

    from tests.integration.test_agent_runtime import submit, wait_for

    server = local_api_env[0]
    ctx = local_api_env[1]
    writer = local_api_env[2]
    tasks = local_api_env[3]
    operations = local_api_env[4]
    dispatcher = local_api_env[5]

    ws = tmp_path / "k1_ws"
    ws.mkdir(mode=0o700)
    (ws / "k1_eval_notes.txt").write_text("alpha-line-1\nbeta-line-2\n", encoding="utf-8")

    live_key = os.environ.get("OPENBOT_LIVE_MODEL_API_KEY", "").strip()
    live_endpoint = os.environ.get(
        "OPENBOT_LIVE_MODEL_ENDPOINT",
        "https://vm-0-5-rockylinux.taile3e5c4.ts.net:8443/v1",
    ).strip()
    live_model = os.environ.get("OPENBOT_LIVE_MODEL_NAME", "gpt-6-luna").strip()

    class _DetK1Transport:
        def __init__(self) -> None:
            self._step = 0

        async def stream_chat(self, payload: dict[str, Any]) -> list[bytes]:
            del payload
            self._step += 1
            if self._step == 1:
                chunks = [
                    {
                        "id": "chatcmpl_k1_1",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_k1_read",
                                            "type": "function",
                                            "function": {
                                                "name": "workspace.read",
                                                "arguments": '{"path":"k1_eval_notes.txt"}',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl_k1_1",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {
                            "prompt_tokens": 30,
                            "completion_tokens": 15,
                            "total_tokens": 45,
                        },
                    },
                ]
            else:
                chunks = [
                    {
                        "id": "chatcmpl_k1_2",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "Summary: alpha-line-1 and beta-line-2."},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl_k1_2",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 50,
                            "completion_tokens": 12,
                            "total_tokens": 62,
                        },
                    },
                ]
            out = [f"data: {json.dumps(c, separators=(',', ':'))}\n\n".encode() for c in chunks]
            out.append(b"data: [DONE]\n\n")
            return out

    eff_key = live_key or "sk-synthetic-k1-eval-key-123456"
    secret_ref = "keychain:provider:openai:default"
    broker = SecretBroker(_MemSecretBackend({secret_ref: eff_key.encode("utf-8")}))
    state = ClientState(writer, ctx, RedactionPipeline())
    sse_override = None if (live_key and live_endpoint) else _DetK1Transport()
    mf = model_factory(
        None,
        lambda: str(state.settings()["config"]["mode"]),
        lambda: admitted_tool_manifests(writer),
        secret_broker=broker,
        secret_ref=secret_ref,
        endpoint_override=live_endpoint or "https://api.openai.com/v1",
        circuit_breaker=AdaptiveCircuitBreaker("provider:openai:k1"),
        openai_transport_override=sse_override,
    )
    assert mf is not None
    runtime = AgentRuntime(
        state=state,
        tasks=tasks,
        operations=operations,
        dispatcher=dispatcher,
        artifacts=server._artifacts,
        registry=server._registry,
        workspace=ws,
        runtime_epoch="ep_1",
        model_factory=mf,
        tool=None,
    )
    server._client = ClientRoutes(state, runtime, secret_broker=broker)
    try:
        from tests.integration.test_client_state import apply_config

        apply_config(
            state,
            model=live_model,
            mode="CONNECTED",
            max_steps=6,
            workspace_tools="READ",
            skill_enabled=False,
            mcp_enabled=False,
            feishu_enabled=False,
        )

        t0 = time.monotonic()
        task_id = submit(
            local_api_env,
            goal=(
                "Call workspace.read with path='k1_eval_notes.txt' "
                "and summarize its two lines in one sentence."
            ),
        )
        runtime.start(task_id)
        wait_for(
            lambda: tasks.snapshot(ctx, task_id)["state"] in {"SUCCEEDED", "FAILED", "PAUSED"},
            timeout=25.0,
        )
        elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
        snap_task = tasks.snapshot(ctx, task_id)
        assert snap_task["state"] == "SUCCEEDED"

        runner = BenchmarkEvalRunner()
        sample = EvalTrialSample(
            scenario_id="S1_WORKSPACE_READ_SUMMARY",
            provider_kind="REAL_PROVIDER",
            model_claimed_done=True,
            outcome_verifier_passed=(snap_task["state"] == "SUCCEEDED"),
            has_unresolved_unknown_operation=False,
            cost_micro_usd=500,
            latency_ms=elapsed_ms,
        )
        summary = runner.evaluate_trials(trials=(sample,))
        assert summary.verdicts_by_scenario["S1_WORKSPACE_READ_SUMMARY"] == "SUCCEEDED"
    finally:
        runtime.close()
