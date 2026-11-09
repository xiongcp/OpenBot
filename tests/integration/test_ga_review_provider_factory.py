"""Regression tests for GA review R08, R11, and R12 (provider factory, credentials, and windows)."""

import asyncio
import time
from typing import Any

import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.runtime_factory import model_factory
from openbot.contracts import canonicalize
from openbot.domain.providers import ModelRequest, Text, ToolCall, ToolResult
from openbot.policy.egress import EgressGuard
from openbot.policy.secrets.broker import SecretBroker, SecretUnavailableError
from openbot.providers.anthropic import (
    AnthropicHttpsSSETransport,
    AnthropicMessagesStreamingAdapter,
)
from openbot.providers.ollama import OllamaLocalProviderAdapter
from openbot.providers.openai import ProviderFailure
from openbot.providers.openai_compatible import OpenAICompatibleAdapter, resolve_model_window_limits

from tests.contracts.local_api.test_local_api_contracts import _headers, local_api_env
from tests.integration.test_agent_runtime import make_runtime, submit, wait_for
from tests.integration.test_client_state import apply_config

__all__ = ["local_api_env"]


class _MemKeychainBackend:
    backend_id = "macos.Keychain"

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    def get_secret(self, ref: str) -> bytes:
        if ref not in self.store:
            raise SecretUnavailableError(ref, reason_code="MISSING")
        return self.store[ref]

    def set_secret(self, ref: str, value: bytes) -> None:
        self.store[ref] = value

    def delete_secret(self, ref: str) -> None:
        self.store.pop(ref, None)


class _NoopBudget:
    def reserve(self, *args: Any) -> None:
        pass

    def settle(self, *args: Any) -> None:
        pass

    def unknown(self, *args: Any) -> None:
        pass


class _RecordingSSETransport:
    def __init__(self) -> None:
        self.calls = 0
        self.payloads: list[dict[str, Any]] = []

    async def stream_chat(self, payload: dict[str, Any]) -> list[bytes]:
        self.calls += 1
        self.payloads.append(payload)
        return [
            (
                b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}\n\n'
            ),
            b"data: [DONE]\n\n",
        ]


def test_r08_saved_keychain_secret_activates_runtime_and_stdin_does_not_require_keychain(
    local_api_env: Any, tmp_path: Any
) -> None:
    env = local_api_env
    runtime, state, _ = make_runtime(env, tmp_path, model_tool=False)
    broker = SecretBroker(_MemKeychainBackend())
    tr = _RecordingSSETransport()
    runtime.model_factory = model_factory(
        None,
        lambda: state.settings()["config"]["mode"],
        runtime.load_admitted_tool_manifests,
        secret_broker=broker,
        openai_transport_override=tr,
    )
    env[0]._client = ClientRoutes(state, runtime, secret_broker=broker)
    try:
        # 1. Before saving credentials, health is unconfigured and start fails 403
        health_before = (
            env[0].handle(ApiRequest("GET", "/v1/client/health", headers=_headers(env[7]))).json()
        )
        assert health_before["credentials_configured"] is False

        t_blocked = submit(env, "Blocked before saving credentials")
        blocked_res = env[0].handle(
            ApiRequest(
                "POST", f"/v1/client/tasks/{t_blocked}/start", headers=_headers(env[7]), body=b"{}"
            )
        )
        assert blocked_res.status_code == 403
        assert blocked_res.json()["message"] == "MODEL_CREDENTIALS_REQUIRED"

        # 2. Saving Keychain secret immediately activates runtime without restart
        saved = env[0].handle(
            ApiRequest(
                "POST",
                "/v1/client/secrets/set",
                headers=_headers(env[7]),
                body=canonicalize(
                    {
                        "secret_ref": "keychain:provider:openai:default",
                        "secret_value": "synthetic-review-credential",
                    }
                ),
            )
        )
        assert saved.status_code == 200 and saved.json()["configured"] is True

        health_after = (
            env[0].handle(ApiRequest("GET", "/v1/client/health", headers=_headers(env[7]))).json()
        )
        assert health_after["credentials_configured"] is True

        task = submit(env, "Run after saving Keychain credential")
        started = env[0].handle(
            ApiRequest(
                "POST", f"/v1/client/tasks/{task}/start", headers=_headers(env[7]), body=b"{}"
            )
        )
        assert started.status_code == 202
        wait_for(lambda: env[3].snapshot(env[1], task)["state"] == "SUCCEEDED")
        assert tr.calls >= 1

        # 3. Explicit stdin credentials work even when Keychain backend is empty
        empty_broker = SecretBroker(_MemKeychainBackend())
        stdin_tr = _RecordingSSETransport()
        stdin_factory = model_factory(
            ("https://api.example.com/v1", "synthetic-stdin-key"),
            lambda: "CONNECTED",
            lambda: {},
            secret_broker=empty_broker,
            openai_transport_override=stdin_tr,
        )
        assert stdin_factory is not None
        adapter = stdin_factory(
            {
                "provider": "openai_compatible",
                "model": "gpt-5.5",
                "mode": "CONNECTED",
                "mcp_enabled": False,
                "workspace_tools": "OFF",
            },
            _NoopBudget(),
        )
        resp = asyncio.run(
            adapter.generate(
                ModelRequest(
                    request_id="req_stdin",
                    model="gpt-5.5",
                    blocks=(Text("hello"),),
                    deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                    reserved_cost_units=16,
                )
            )
        )
        assert resp.blocks == (Text("ok"),)
        assert stdin_tr.calls == 1
    finally:
        runtime.close()


def test_r11_anthropic_default_transport_and_ollama_verified_local_runner() -> None:
    backend = _MemKeychainBackend()
    backend.set_secret("keychain:provider:anthropic:default", b"sk-ant-synthetic")
    broker = SecretBroker(backend)

    # 1. Anthropic builds with default AnthropicHttpsSSETransport without error
    build_anth = model_factory(
        None,
        lambda: "CONNECTED",
        lambda: {},
        secret_broker=broker,
    )
    assert build_anth is not None
    anth_adapter = build_anth(
        {
            "provider": "anthropic",
            "model": "claude-3-7-sonnet-20250219",
            "mode": "CONNECTED",
            "mcp_enabled": False,
            "workspace_tools": "OFF",
        },
        _NoopBudget(),
    )
    assert isinstance(anth_adapter, AnthropicMessagesStreamingAdapter)
    assert isinstance(anth_adapter._transport, AnthropicHttpsSSETransport)
    assert anth_adapter._transport.sdk_max_retries == 0
    assert anth_adapter._transport.trust_env is False
    assert anth_adapter._transport.follow_redirects is False

    # 2. Ollama builds OllamaLocalProviderAdapter, verifies local authority, and executes
    tr_local = _RecordingSSETransport()
    build_local = model_factory(
        ("http://127.0.0.1:11434/v1", "synthetic-local"),
        lambda: "LOCAL_MODEL",
        lambda: {},
        secret_broker=broker,
        openai_transport_override=tr_local,
    )
    assert build_local is not None
    ollama_adapter = build_local(
        {
            "provider": "ollama",
            "model": "local-pinned-model",
            "mode": "LOCAL_MODEL",
            "mcp_enabled": False,
            "workspace_tools": "OFF",
        },
        _NoopBudget(),
    )
    assert isinstance(ollama_adapter, OllamaLocalProviderAdapter)
    resp = asyncio.run(
        ollama_adapter.generate(
            ModelRequest(
                request_id="req_ollama",
                model="local-pinned-model",
                blocks=(Text("hello local"),),
                deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                reserved_cost_units=16,
            )
        )
    )
    assert resp.blocks == (Text("ok"),)
    assert tr_local.calls == 1

    # 3. Cloud relay or unverified Ollama model is rejected with 0 transport calls
    tr_cloud = _RecordingSSETransport()
    build_cloud_relay = model_factory(
        ("http://127.0.0.1:11434/v1", "synthetic-local"),
        lambda: "LOCAL_MODEL",
        lambda: {},
        secret_broker=broker,
        openai_transport_override=tr_cloud,
    )
    assert build_cloud_relay is not None
    with pytest.raises(PermissionError, match="CAPABILITY_UNAVAILABLE"):
        build_cloud_relay(
            {
                "provider": "ollama",
                "model": "llama3-cloud-relay",
                "mode": "LOCAL_MODEL",
                "mcp_enabled": False,
                "workspace_tools": "OFF",
            },
            _NoopBudget(),
        )
    assert tr_cloud.calls == 0


def test_r12_unknown_model_and_small_window_compaction_consistency(
    local_api_env: Any, tmp_path: Any
) -> None:
    # 1. Unknown model uses restricted 32,768 window and 4,096 max_completion_tokens consistently
    tr = _RecordingSSETransport()
    adapter = OpenAICompatibleAdapter(
        endpoint="https://api.example.com/v1",
        model="custom-compatible-model",
        budget=_NoopBudget(),
        egress_guard=EgressGuard(
            profile_network_mode="CONNECTED",
            profile_allowed_domains=frozenset({"api.example.com"}),
            workspace_allowed_domains=frozenset({"api.example.com"}),
        ),
        manifests={},
        stream_transport=tr,
    )
    assert adapter.window_limits == resolve_model_window_limits("custom-compatible-model")
    assert adapter.window_limits.context_window_tokens == 32_768
    assert adapter.window_limits.max_output_tokens == 4_096

    resp = asyncio.run(
        adapter.generate(
            ModelRequest(
                request_id="req_unknown_ok",
                model="custom-compatible-model",
                blocks=(Text("hello"),),
                deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                reserved_cost_units=32,
            )
        )
    )
    assert resp.blocks == (Text("ok"),)
    assert tr.calls == 1
    assert tr.payloads[0]["max_completion_tokens"] == 4_096

    # 2. Overflowing a restricted window still fails closed before HTTP
    with pytest.raises(ProviderFailure, match="MODEL_CONTEXT_WINDOW_EXCEEDED"):
        asyncio.run(
            adapter.generate(
                ModelRequest(
                    request_id="req_unknown_overflow",
                    model="custom-compatible-model",
                    blocks=(Text("x" * 130_000),),
                    deadline_monotonic_ms=int(time.monotonic() * 1000) + 5000,
                    reserved_cost_units=32,
                )
            )
        )
    assert tr.calls == 1

    # 3. Runtime _compact_for_config adapts compaction to smaller model windows
    runtime, state, _ = make_runtime(local_api_env, tmp_path, model_tool=False)
    try:
        apply_config(
            state,
            model="custom-small-model",
            context_window_tokens=16_384,
            max_output_tokens=2_048,
        )
        history = [
            Text("goal"),
            ToolCall("c1", "workspace.read", b'{"path":"a.txt"}'),
            ToolResult("c1", b"A" * 30_000),
            ToolCall("c2", "workspace.read", b'{"path":"b.txt"}'),
            ToolResult("c2", b"B" * 30_000),
        ]
        compacted = runtime._compact_for_config(history, state.settings()["config"])
        assert isinstance(compacted[2], ToolResult)
        assert compacted[2].result.startswith(b"ELIDED_TOOL_RESULT ")
        assert isinstance(compacted[4], ToolResult)
        assert not compacted[4].result.startswith(b"ELIDED_TOOL_RESULT ")
    finally:
        runtime.close()
