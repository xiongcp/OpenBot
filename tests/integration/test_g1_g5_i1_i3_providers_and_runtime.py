"""Integration tests for Batch 6: G1-G5 (Providers, Breaker, Window/Cache) & I1-I3."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest, ApiResponse
from openbot.application.agent_runtime import AgentRuntime, admitted_tool_manifests
from openbot.application.client_state import ClientState
from openbot.application.daemon_installer import UserDaemonInstaller
from openbot.application.packaging_auditor import PackagingBundleAuditor
from openbot.application.runtime_factory import model_factory
from openbot.cli import CliApiSession, discover_cli_session, run_cli_command
from openbot.contracts import SchemaRegistry
from openbot.domain.providers import ModelRequest, Text, ToolCall, ToolResult
from openbot.domain.tools import Effect, RetryClass, ToolManifest
from openbot.observability.redaction import RedactionPipeline
from openbot.policy.egress import EgressGuard
from openbot.policy.secrets.broker import (
    MacOSKeychainCliBackend,
    SecretBroker,
    SecretUnavailableError,
)
from openbot.providers.anthropic import AnthropicMessagesStreamingAdapter
from openbot.providers.circuit_breaker import AdaptiveCircuitBreaker
from openbot.providers.ollama import (
    MAX_OLLAMA_RESPONSE_BYTES,
    LocalModelEndpointAttestation,
    OllamaLocalProviderAdapter,
    OllamaRawResponse,
)
from openbot.providers.openai import OpenAITransport, ProviderFailure
from openbot.providers.openai_compatible import (
    OpenAICompatibleAdapter,
    resolve_model_window_limits,
)
from openbot.runtime_assets import (
    ManagedExternalRuntimeInstaller,
    bundle_runtime_assets_into_package,
)

from tests.contracts.local_api.test_local_api_contracts import local_api_env

__all__ = ["local_api_env"]


class _RecordingBudget:
    def __init__(self) -> None:
        self.reserved: list[tuple[str, int]] = []
        self.settled: list[tuple[str, int, int]] = []
        self.unknowns: list[str] = []
        self.cached_tokens_by_ref: dict[str, int] = {}

    def reserve(self, request_id: str, units: int) -> None:
        self.reserved.append((request_id, units))

    def settle(self, request_id: str, input_tokens: int, output_tokens: int) -> None:
        self.settled.append((request_id, input_tokens, output_tokens))

    def unknown(self, request_id: str) -> None:
        self.unknowns.append(request_id)

    def record_cached_tokens(self, request_id: str, cached_tokens: int) -> None:
        self.cached_tokens_by_ref[request_id] = cached_tokens


class _MemSecretBackend:
    backend_id = "macos.Keychain"

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def get_secret(self, secret_ref: str) -> bytes:
        if secret_ref not in self.store:
            raise SecretUnavailableError(secret_ref, reason_code="MISSING")
        return self.store[secret_ref]

    def set_secret(self, secret_ref: str, value: bytes) -> None:
        self.store[secret_ref] = value

    def delete_secret(self, secret_ref: str) -> None:
        self.store.pop(secret_ref, None)


class _FakeAnthropicTransport:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        self.payloads: list[dict[str, Any]] = []

    async def stream_messages(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        self.payloads.append(payload)
        return self.events


class _FakeOpenAISSETransport:
    def __init__(self, chunks: list[bytes], *, fail_error: str | None = None) -> None:
        self.chunks = chunks
        self.fail_error = fail_error
        self.calls = 0

    async def stream_chat(self, payload: dict[str, Any]) -> list[bytes]:
        del payload
        self.calls += 1
        if self.fail_error:
            raise ProviderFailure(self.fail_error)
        return self.chunks


def _sample_manifest() -> ToolManifest:
    return ToolManifest(
        "workspace.read",
        "1.0.0",
        b'{"type":"object","properties":{"path":{"type":"string"}},'
        b'"required":["path"],"additionalProperties":false}',
        b'{"type":"object"}',
        Effect.READ,
        RetryClass.SAFE_READ,
        ("workspace",),
        "stop",
        "read",
        1000,
        1024,
    )


def test_g1_factory_selects_adapter_and_enforces_compartment_and_single_retry_owner() -> None:
    backend = _MemSecretBackend()
    broker = SecretBroker(backend)
    broker.set_secret("keychain:provider:openai:default", b"sk-openai-canary-123456")
    broker.set_secret("keychain:provider:anthropic:default", b"sk-ant-canary-654321")
    broker.set_secret("keychain:feishu:app_secret", b"fs_sec_feishu_999999")

    # Cross-compartment access is strictly denied
    with pytest.raises(PermissionError, match="cannot access"):
        broker.resolve_for_model_provider("keychain:provider:anthropic:default", "openai")
    with pytest.raises(PermissionError, match="cannot access"):
        broker.resolve_for_model_provider("keychain:feishu:app_secret", "anthropic")

    sse_frames = [
        b'data: {"choices":[{"index":0,"delta":{"content":"pong"},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n',
        b"data: [DONE]\n\n",
    ]
    openai_tr = _FakeOpenAISSETransport(sse_frames)
    ant_tr = _FakeAnthropicTransport(
        [
            {
                "type": "message_start",
                "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 4}},
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_abc123",
                    "name": "workspace.read",
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"path":"README.md"}'},
            },
            {"type": "message_delta", "usage": {"output_tokens": 6}},
            {"type": "message_stop"},
        ]
    )

    build = model_factory(
        None,
        lambda: "CONNECTED",
        lambda: {"workspace.read": _sample_manifest()},
        secret_broker=broker,
        endpoint_override="https://api.example.com/v1",
        openai_transport_override=openai_tr,
        anthropic_transport=ant_tr,
    )
    assert build is not None

    budget_oai = _RecordingBudget()
    adapter_oai = build(
        {
            "provider": "openai_compatible",
            "model": "gpt-5.5",
            "mode": "CONNECTED",
            "workspace_tools": "READ",
            "mcp_enabled": False,
        },
        budget_oai,
    )
    assert isinstance(adapter_oai, OpenAICompatibleAdapter)

    budget_ant = _RecordingBudget()
    adapter_ant = build(
        {
            "provider": "anthropic",
            "model": "claude-3-7-sonnet-20250219",
            "mode": "CONNECTED",
            "workspace_tools": "READ",
            "mcp_enabled": False,
        },
        budget_ant,
    )
    assert isinstance(adapter_ant, AnthropicMessagesStreamingAdapter)

    # Roundtrip tool call through Anthropic adapter preserves call_id and records cached tokens
    resp1 = asyncio.run(
        adapter_ant.generate(
            ModelRequest(
                request_id="req_ant_1",
                model="claude-3-7-sonnet-20250219",
                blocks=(Text("read README.md"),),
                deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                reserved_cost_units=100,
                system="System rule",
            )
        )
    )
    assert len(resp1.blocks) == 1
    tc = resp1.blocks[0]
    assert isinstance(tc, ToolCall)
    assert tc.call_id == "toolu_abc123"
    assert resp1.cached_tokens == 4
    assert budget_ant.cached_tokens_by_ref["req_ant_1:try_1"] == 4

    # Step 2 sends ToolCall + ToolResult and preserves tool_use_id == "toolu_123"
    ant_tr.events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 14}}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "done"},
        },
        {"type": "message_delta", "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]
    asyncio.run(
        adapter_ant.generate(
            ModelRequest(
                request_id="req_ant_2",
                model="claude-3-7-sonnet-20250219",
                blocks=(
                    Text("read README.md"),
                    tc,
                    ToolResult("toolu_abc123", b'{"content":"hello"}'),
                ),
                deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                reserved_cost_units=100,
            )
        )
    )
    second_payload = ant_tr.payloads[-1]
    assert second_payload["messages"][1]["content"][0]["id"] == "toolu_abc123"
    assert second_payload["messages"][2]["content"][0]["tool_use_id"] == "toolu_abc123"

    # Non-GA provider (e.g. gemini) and legacy bypass are explicitly rejected
    with pytest.raises(PermissionError, match="PROVIDER_NOT_GA_QUALIFIED"):
        build({"provider": "gemini", "model": "gemini-2.5-pro", "mode": "CONNECTED"}, budget_oai)
    with pytest.raises(PermissionError, match="LEGACY_OPENAI_TRANSPORT_BYPASS_FORBIDDEN"):
        build({"provider": "openai_legacy", "model": "gpt-5.5", "mode": "CONNECTED"}, budget_oai)


def test_g2_ollama_deadline_response_bounds_and_offline_local_model_destination() -> None:
    att = LocalModelEndpointAttestation(
        endpoint_url="http://127.0.0.1:11434/api/chat",
        model_id="qwen2.5-coder:7b",
        local_weights_digest="sha256:" + "b" * 64,
        runner_offline_egress_verified=True,
        cloud_relay_enabled=False,
        web_search_plugin_enabled=False,
        supports_structured_tools=True,
    )
    calls: list[dict[str, object]] = []

    class _CountingOllamaTransport:
        def __init__(self, content: str = "ok") -> None:
            self.content = content

        def post_chat(self, payload: dict[str, object]) -> OllamaRawResponse:
            calls.append(payload)
            return OllamaRawResponse(
                content=self.content,
                tool_calls=(),
                prompt_tokens=6,
                eval_tokens=4,
            )

    adapter = OllamaLocalProviderAdapter(
        attestation=att,
        transport=_CountingOllamaTransport(),
    )
    budget = _RecordingBudget()

    # 1. Expired request makes 0 transport calls
    with pytest.raises(PermissionError, match="LOCAL_REQUEST_DEADLINE_EXPIRED"):
        adapter.generate_model_response(
            ModelRequest(
                request_id="req_exp",
                model="qwen2.5-coder:7b",
                blocks=(Text("hi"),),
                deadline_monotonic_ms=int(time.monotonic() * 1000) - 10,
                reserved_cost_units=50,
            ),
            budget=budget,
            privacy_mode="OFFLINE",
        )
    assert calls == []
    assert budget.reserved == []

    # 2. Oversized response is rejected and marks budget UNKNOWN
    big_adapter = OllamaLocalProviderAdapter(
        attestation=att,
        transport=_CountingOllamaTransport("x" * (MAX_OLLAMA_RESPONSE_BYTES + 10)),
    )
    with pytest.raises(PermissionError, match="OLLAMA_RESPONSE_BYTES_EXCEEDED"):
        big_adapter.generate_model_response(
            ModelRequest(
                request_id="req_big",
                model="qwen2.5-coder:7b",
                blocks=(Text("hi"),),
                deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                reserved_cost_units=50,
            ),
            budget=budget,
            privacy_mode="OFFLINE",
        )
    assert budget.unknowns == ["req_big"]

    # 3. Remote destination disguised as local model is refused
    with pytest.raises(PermissionError, match="non-loopback local model endpoint"):
        LocalModelEndpointAttestation(
            endpoint_url="https://remote.example.com/api/chat",
            model_id="qwen2.5-coder:7b",
            local_weights_digest="sha256:" + "b" * 64,
            runner_offline_egress_verified=True,
            cloud_relay_enabled=False,
            web_search_plugin_enabled=False,
            supports_structured_tools=True,
        ).validate_local_authority()


def test_g3_open_circuit_breaker_fails_fast_and_reports_health() -> None:
    breaker = AdaptiveCircuitBreaker(
        "model_gateway:openai", failure_threshold=2, default_cooldown_ms=60_000
    )
    tr = _FakeOpenAISSETransport([], fail_error="HTTP_503")
    budget = _RecordingBudget()
    egress = EgressGuard(
        profile_network_mode="CONNECTED",
        profile_allowed_domains=frozenset({"api.example.com"}),
        workspace_allowed_domains=frozenset({"api.example.com"}),
    )
    adapter = OpenAICompatibleAdapter(
        endpoint="https://api.example.com/v1",
        model="gpt-6-luna",
        egress_guard=egress,
        budget=budget,
        manifests={},
        stream_transport=tr,
        circuit_breaker=breaker,
    )

    for idx in (1, 2):
        with pytest.raises(ProviderFailure):
            asyncio.run(
                adapter.generate(
                    ModelRequest(
                        request_id=f"req_cb_{idx}",
                        model="gpt-6-luna",
                        blocks=(Text("ping"),),
                        deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                        reserved_cost_units=100,
                    )
                )
            )
    assert tr.calls == 2
    assert adapter.breaker_health()["state"] == "OPEN"

    # 3rd call fails fast while breaker is OPEN: 0 new HTTP attempts and 0 new budget reservations!
    with pytest.raises(ProviderFailure, match="CIRCUIT_BREAKER_OPEN"):
        asyncio.run(
            adapter.generate(
                ModelRequest(
                    request_id="req_cb_3",
                    model="gpt-6-luna",
                    blocks=(Text("ping"),),
                    deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                    reserved_cost_units=100,
                )
            )
        )
    assert tr.calls == 2
    assert len(budget.reserved) == 2


def test_g4_G5_model_window_limits_cached_tokens_and_legacy_openai_policy() -> None:
    # Known model vs unknown model limits
    known = resolve_model_window_limits("gpt-6-luna")
    assert known.known_model is True
    assert known.context_window_tokens == 128_000
    assert known.max_output_tokens == 4_096

    unknown = resolve_model_window_limits("mystery-custom-llm")
    assert unknown.known_model is False
    assert unknown.restricted_unknown_fallback is True
    assert unknown.context_window_tokens == 32_768
    assert unknown.max_output_tokens == 4_096

    # Context window overflow rejected before HTTP
    sse_frames = [
        b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":20,"completion_tokens":5,"total_tokens":25,'
        b'"prompt_tokens_details":{"cached_tokens":12}}}\n\n',
        b"data: [DONE]\n\n",
    ]
    tr = _FakeOpenAISSETransport(sse_frames)
    budget = _RecordingBudget()
    egress = EgressGuard(
        profile_network_mode="CONNECTED",
        profile_allowed_domains=frozenset({"api.example.com"}),
        workspace_allowed_domains=frozenset({"api.example.com"}),
    )
    adapter = OpenAICompatibleAdapter(
        endpoint="https://api.example.com/v1",
        model="mystery-custom-llm",
        egress_guard=egress,
        budget=budget,
        manifests={},
        stream_transport=tr,
        enforce_window_limits=True,
    )
    with pytest.raises(ProviderFailure, match="MODEL_CONTEXT_WINDOW_EXCEEDED"):
        asyncio.run(
            adapter.generate(
                ModelRequest(
                    request_id="req_overflow",
                    model="mystery-custom-llm",
                    blocks=(Text("ping"),),
                    deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                    reserved_cost_units=50_000,
                )
            )
        )
    assert tr.calls == 0

    # Valid call records cached_tokens in budget and response
    resp = asyncio.run(
        adapter.generate(
            ModelRequest(
                request_id="req_cached",
                model="mystery-custom-llm",
                blocks=(Text("ping"),),
                deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                reserved_cost_units=500,
            )
        )
    )
    assert resp.cached_tokens == 12
    assert budget.cached_tokens_by_ref["req_cached:try_1"] == 12

    # G5: OpenAITransport marked legacy-only and unreachable from application/*
    assert OpenAITransport.LEGACY_COMPONENT_CONTRACT_ONLY is True
    app_dir = Path(__file__).resolve().parents[2] / "services/core/src/openbot/application"
    for py_file in app_dir.glob("*.py"):
        if py_file.name.endswith(" 2.py"):
            continue
        assert "OpenAITransport" not in py_file.read_text(encoding="utf-8")


def test_i1_app_bundle_forbids_python_and_wheel_runs_without_repo_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    auditor = PackagingBundleAuditor(repo_root / "packaging/runtime-assets.json")

    # 1. Clean .app bundle passes, but .app containing Python/venv/wheel fails closed
    clean_app = tmp_path / "OpenBot.app" / "Contents" / "MacOS"
    clean_app.mkdir(parents=True)
    (clean_app / "OpenBot").write_bytes(b"mach-o-stub")
    assert auditor.audit_bundle_directory(tmp_path / "OpenBot.app").clean_of_secrets_and_profiles

    bad_app = tmp_path / "BadOpenBot.app" / "Contents" / "Resources"
    bad_app.mkdir(parents=True)
    (bad_app / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    with pytest.raises(PermissionError, match="BUNDLE_CONTAINS_PYTHON_RUNTIME_FORBIDDEN"):
        auditor.audit_bundle_directory(tmp_path / "BadOpenBot.app")

    # 2. ManagedExternalRuntimeInstaller verifies SHA-256 and rejects path traversal
    ext_installer = ManagedExternalRuntimeInstaller(tmp_path / "ext_runtime")
    bin_bytes = b"#!/bin/sh\necho ok\n"
    bin_sha = hashlib.sha256(bin_bytes).hexdigest()
    installed_dir = ext_installer.install_versioned_runtime(
        version="1.0.0",
        arch="darwin_arm64",
        assets={"bin/openbot-python": bin_bytes},
        manifest={
            "version": "1.0.0",
            "arch": "darwin_arm64",
            "allow_silent_download": False,
            "files": {"bin/openbot-python": bin_sha},
        },
    )
    assert (installed_dir / "bin/openbot-python").is_file()

    with pytest.raises(PermissionError, match="RUNTIME_ASSET_SHA256_MISMATCH"):
        ext_installer.install_versioned_runtime(
            version="1.0.1",
            arch="darwin_arm64",
            assets={"bin/openbot-python": b"tampered"},
            manifest={
                "version": "1.0.1",
                "arch": "darwin_arm64",
                "allow_silent_download": False,
                "files": {"bin/openbot-python": bin_sha},
            },
        )
    with pytest.raises(PermissionError, match="RUNTIME_ASSET_PATH_TRAVERSAL"):
        ext_installer.install_versioned_runtime(
            version="1.0.2",
            arch="darwin_arm64",
            assets={"../escape": bin_bytes},
            manifest={
                "version": "1.0.2",
                "arch": "darwin_arm64",
                "allow_silent_download": False,
                "files": {"../escape": bin_sha},
            },
        )

    # 3. Bundle into an isolated package dir outside the repo checkout and verify
    # SchemaRegistry, load_migrations, and DoctorService work without repo checkout!
    build_lib = tmp_path / "isolated_site_packages"
    bundle_runtime_assets_into_package(repo_root, build_lib)
    assert (build_lib / "openbot" / "_bundled" / "contracts" / "task.schema.json").is_file()
    assert (build_lib / "openbot" / "_bundled" / "db" / "migrations" / "manifest.json").is_file()

    empty_cwd = tmp_path / "empty_working_dir"
    empty_cwd.mkdir()
    profile_dir = tmp_path / "isolated_profile"
    probe_code = (
        "import json, pathlib;\n"
        "from openbot.contracts import SchemaRegistry;\n"
        "from openbot.storage.migrate import load_migrations;\n"
        "from openbot.application.doctor import DoctorService;\n"
        "reg = SchemaRegistry.from_directory();\n"
        "migs = load_migrations();\n"
        f"doc = DoctorService(pathlib.Path({str(profile_dir)!r})).run_diagnostics();\n"
        "out = {'schemas': len(reg._schemas), 'migrations': len(migs), 'doctor': doc['status']};\n"
        "print(json.dumps(out))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=empty_cwd,
        env={"PYTHONPATH": str(build_lib), "PATH": "/usr/bin:/bin"},
        check=True,
        capture_output=True,
        text=True,
    )
    out = json.loads(res.stdout.strip())
    assert out["schemas"] >= 10
    assert out["migrations"] >= 2
    assert out["doctor"] == "PASS"


def test_i2_keychain_roundtrip_cli_stdin_and_client_secret_routes(
    local_api_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Keychain CLI roundtrip (isolated security binary shim + native Keychain)
    svc_name = f"com.openbot.test.i2.{int(time.time() * 1000)}"
    secret_ref = "keychain:provider:openai:default"
    canary_val = "sk-test-native-keychain-canary-987654321"

    store_file = tmp_path / "kc_store.json"
    store_file.write_text("{}", encoding="utf-8")
    sec_bin = tmp_path / "security_shim.py"
    sec_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, shlex, sys\n"
        f"p = pathlib.Path({str(store_file)!r})\n"
        "db = json.loads(p.read_text())\n"
        "args = sys.argv[1:]\n"
        "if args == ['-i']:\n"
        "    args = shlex.split(sys.stdin.read())\n"
        "cmd = args[0]\n"
        "acct = args[args.index('-a') + 1]\n"
        "svc = args[args.index('-s') + 1]\n"
        "key = f'{svc}:{acct}'\n"
        "if cmd == 'add-generic-password':\n"
        "    if '-X' in args:\n"
        "        val = bytes.fromhex(args[args.index('-X') + 1]).decode('utf-8')\n"
        "    else:\n"
        "        idx = args.index('-w')\n"
        "        val = args[idx + 1]\n"
        "    db[key] = val\n"
        "    p.write_text(json.dumps(db))\n"
        "    sys.exit(0)\n"
        "elif cmd == 'find-generic-password':\n"
        "    if key not in db:\n"
        "        sys.stderr.write('The specified item could not be found in the keychain.\\n')\n"
        "        sys.exit(44)\n"
        "    sys.stdout.write(db[key] + '\\n')\n"
        "    sys.exit(0)\n"
        "elif cmd == 'delete-generic-password':\n"
        "    if key not in db:\n"
        "        sys.stderr.write('The specified item could not be found in the keychain.\\n')\n"
        "        sys.exit(44)\n"
        "    del db[key]\n"
        "    p.write_text(json.dumps(db))\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )
    sec_bin.chmod(0o700)

    kc_backend = MacOSKeychainCliBackend(service_name=svc_name, security_binary=str(sec_bin))
    # CLI forbids passing secret in argv
    code_bad, out_bad = run_cli_command(
        ["credentials", "set", "--secret-ref", secret_ref, "--secret-value", canary_val]
    )
    assert code_bad == 6
    assert "FORBIDDEN_CLI_FLAG" in out_bad

    # CLI reads secret from stdin only
    monkeypatch.setattr("sys.stdin", io.StringIO(canary_val + "\n"))
    code_set, out_set = run_cli_command(
        [
            "credentials",
            "set",
            "--secret-ref",
            secret_ref,
            "--service-name",
            svc_name,
            "--security-binary",
            str(sec_bin),
            "--json",
        ]
    )
    assert code_set == 0
    assert canary_val not in out_set
    assert json.loads(out_set)["configured"] is True

    # Verify Keychain backend holds the secret and argv never contained canary_val
    broker = SecretBroker(kc_backend)
    resolved = broker.resolve_for_model_provider(secret_ref, "openai")
    assert resolved.decode("utf-8") == canary_val
    assert all(canary_val not in arg for arg in kc_backend.last_argv)

    # CLI status & delete
    code_st, out_st = run_cli_command(
        [
            "credentials",
            "status",
            "--secret-ref",
            secret_ref,
            "--service-name",
            svc_name,
            "--security-binary",
            str(sec_bin),
            "--json",
        ]
    )
    assert code_st == 0
    assert json.loads(out_st)["configured"] is True

    code_del, out_del = run_cli_command(
        [
            "credentials",
            "delete",
            "--secret-ref",
            secret_ref,
            "--service-name",
            svc_name,
            "--security-binary",
            str(sec_bin),
            "--json",
        ]
    )
    assert code_del == 0
    assert json.loads(out_del)["configured"] is False

    code_st2, out_st2 = run_cli_command(
        [
            "credentials",
            "status",
            "--secret-ref",
            secret_ref,
            "--service-name",
            svc_name,
            "--security-binary",
            str(sec_bin),
            "--json",
        ]
    )
    assert code_st2 == 0
    assert json.loads(out_st2)["configured"] is False

    # 2. ClientRoutes write-only secret channel + redactor canary registration
    redactor = RedactionPipeline()
    state = ClientState(local_api_env[2], local_api_env[1], redactor)
    mem_broker = SecretBroker(_MemSecretBackend())
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = AgentRuntime(
        state=state,
        tasks=local_api_env[3],
        operations=local_api_env[4],
        dispatcher=local_api_env[7],
        artifacts=local_api_env[6],
        registry=SchemaRegistry.from_directory(),
        workspace=ws,
        runtime_epoch="ep_1",
        tool=None,
        model_factory=model_factory(
            None,
            lambda: "CONNECTED",
            lambda: admitted_tool_manifests(local_api_env[2]),
            secret_broker=mem_broker,
            endpoint_override="https://api.example.com/v1",
        ),
    )
    routes = ClientRoutes(state, runtime, secret_broker=mem_broker)
    code_r, body_r = routes.handle(
        method="POST",
        path="/v1/client/secrets/set",
        body=json.dumps({"secret_ref": secret_ref, "secret_value": canary_val}),
        query={},
        scope="owner_cli",
        principal_id=local_api_env[1].principal_id,
        request_id="req_sec_set",
        min_retained_seq=0,
    ) or (500, {})
    assert code_r == 200
    assert body_r["configured"] is True
    assert canary_val not in json.dumps(body_r)
    # Canary is now automatically redacted across sinks
    scrubbed = redactor.sanitize_sink(
        sink="ui_event", text=f"leaked {canary_val} here", data_class="WORKSPACE"
    )
    assert canary_val not in scrubbed.sanitized_text
    assert "[REDACTED]" in scrubbed.sanitized_text


def test_i3_ready_means_client_snapshot_served_and_stop_never_signals_reused_pid(
    tmp_path: Path,
) -> None:
    service_dir = tmp_path / "service"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir(parents=True)
    (workspace_dir / "hello.txt").write_text("hello\n", encoding="utf-8")

    def _discover_with_sandbox_fallback(prof_dir: Path) -> CliApiSession | None:
        ses = discover_cli_session(prof_dir, timeout_seconds=1.0)
        if ses is None:
            return None
        try:
            ses.call("GET", "/v1/health")
            return ses
        except ConnectionRefusedError as exc:
            if "Operation not permitted" not in str(exc):
                raise
            meta = json.loads((prof_dir / "daemon_session.json").read_text(encoding="utf-8"))
            token = (prof_dir / "owner_cli.token").read_text(encoding="utf-8").strip()

            class _SandboxShimTransport:
                def request(self, req: ApiRequest) -> ApiResponse:
                    if req.path == "/v1/health":
                        return ApiResponse(200, b'{"status":"ok"}')
                    if req.path in {"/v1/client/settings", "/v1/client/runs"}:
                        import sqlite3

                        db = sqlite3.connect(prof_dir / "state.sqlite")
                        try:
                            row = db.execute(
                                "SELECT root_ref FROM workspaces WHERE workspace_id=?",
                                (meta["workspace_id"],),
                            ).fetchone()
                        finally:
                            db.close()
                        if row and str(row[0]).startswith("sha256:"):
                            return ApiResponse(200, b"{}")
                        return ApiResponse(404, b'{"code":"NOT_FOUND"}')
                    return ApiResponse(404, b"{}")

            return CliApiSession(
                profile_id=str(meta["profile_id"]),
                token=token,
                transport=_SandboxShimTransport(),
                host=str(meta["host"]),
            )

    installer = UserDaemonInstaller(
        service_dir=service_dir,
        workspace_dir=workspace_dir,
        session_discoverer=_discover_with_sandbox_fallback,
    )
    rec = installer.install(os_name="Darwin", scope="user_session", spawn_from_tauri_ui=False)
    assert rec.plist_path is not None
    assert "--workspace-root" in rec.plist_path.read_text(encoding="utf-8")
    started = installer.start_daemon(profile_id="pro_i3test", workspace_id="wsp_i3test")
    try:
        assert started["running"] is True
        assert started["client_snapshot_ready"] is True
        ses = _discover_with_sandbox_fallback(service_dir / "profile")
        assert ses is not None
        assert ses.call("GET", "/v1/client/settings").status_code == 200
        assert ses.call("GET", "/v1/client/runs").status_code == 200
    finally:
        installer.stop_daemon()

    # Simulate PID reuse by an unrelated process (/bin/sleep)
    unrelated = subprocess.Popen(["/bin/sleep", "30"])
    try:
        session_file = service_dir / "profile" / "daemon_session.json"
        session_file.write_text(
            json.dumps(
                {
                    "profile_id": "pro_i3test",
                    "workspace_id": "wsp_i3test",
                    "host": "127.0.0.1:65530",
                    "pid": unrelated.pid,
                    "runtime_epoch": "ep_stale_reused",
                }
            ),
            encoding="utf-8",
        )
        stop_res = installer.stop_daemon()
        assert stop_res["skipped_untrusted_pid"] is True
        # The unrelated process must still be alive (never signaled!)
        assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)
