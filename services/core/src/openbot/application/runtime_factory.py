"""Trusted model provider factory with Keychain isolation and circuit breaker (G1-G5)."""

import getpass
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from openbot.application.agent_runtime import published_tool_manifests
from openbot.domain.providers import ModelTransport, RequestBudget
from openbot.domain.tools import ToolManifest
from openbot.policy.egress import EgressGuard
from openbot.policy.secrets.broker import SecretBroker
from openbot.providers.anthropic import (
    AnthropicMessagesStreamingAdapter,
    AnthropicStreamTransportPort,
)
from openbot.providers.circuit_breaker import AdaptiveCircuitBreaker
from openbot.providers.openai_compatible import (
    OpenAICompatibleAdapter,
    SSEStreamTransportPort,
)
from openbot.providers.stream_transport import SdkSSETransport

GA_QUALIFIED_PROVIDERS = frozenset({"openai", "openai_compatible", "anthropic", "ollama"})


def validate_model_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"})
        )
    ):
        raise PermissionError("MODEL_ENDPOINT_INVALID")
    return parsed.hostname


def read_model_credentials() -> tuple[str, str]:
    values = []
    for prompt in ("Model endpoint / 模型地址: ", "API key (memory only) / 密钥（仅内存）: "):
        if sys.stdin.isatty():
            value = getpass.getpass(prompt)
        else:
            value = sys.stdin.readline(8193).rstrip("\r\n")
        if not value or len(value) > 8192 or any(ord(c) < 32 for c in value):
            raise PermissionError("CREDENTIAL_INPUT_INVALID")
        values.append(value)
    endpoint, key = values
    validate_model_endpoint(endpoint)
    return endpoint, key


def model_factory(
    credentials: tuple[str, str] | None,
    active_mode: Callable[[], str],
    admitted_tools: Callable[[], dict[str, ToolManifest]],
    *,
    secret_broker: SecretBroker | None = None,
    secret_ref: str | None = None,
    endpoint_override: str | None = None,
    circuit_breaker: AdaptiveCircuitBreaker | None = None,
    openai_transport_override: SSEStreamTransportPort | None = None,
    anthropic_transport: AnthropicStreamTransportPort | None = None,
) -> Callable[[dict[str, Any], RequestBudget], ModelTransport] | None:
    if credentials is None and (secret_broker is None or endpoint_override is None):
        return None
    eff_endpoint = credentials[0] if credentials is not None else str(endpoint_override)
    host = validate_model_endpoint(eff_endpoint)

    def build(config: dict[str, Any], budget: RequestBudget) -> ModelTransport:
        provider = str(config.get("provider", "openai_compatible")).lower()
        if provider == "openai_legacy":
            raise PermissionError("LEGACY_OPENAI_TRANSPORT_BYPASS_FORBIDDEN")
        if provider not in GA_QUALIFIED_PROVIDERS:
            raise PermissionError(f"PROVIDER_NOT_GA_QUALIFIED: {provider}")

        egress = EgressGuard(
            profile_network_mode=active_mode(),
            profile_allowed_domains=frozenset({host}),
            workspace_allowed_domains=frozenset({host}),
        )
        manifests = published_tool_manifests(admitted_tools(), config)

        if provider == "anthropic":
            if secret_broker is None:
                raise PermissionError("ANTHROPIC_REQUIRES_SECRET_BROKER")
            if anthropic_transport is None:
                raise PermissionError("ANTHROPIC_TRANSPORT_UNCONFIGURED")
            eff_ref = secret_ref or "keychain:provider:anthropic:default"
            return AnthropicMessagesStreamingAdapter(
                endpoint=eff_endpoint,
                model=config["model"],
                secret_ref=eff_ref,
                secret_broker=secret_broker,
                egress_guard=egress,
                budget=budget,
                manifests=manifests,
                transport=anthropic_transport,
                task_network_mode=config["mode"],
                data_class="WORKSPACE",
                circuit_breaker=circuit_breaker,
            )

        eff_ref = secret_ref or "keychain:provider:openai:default"
        if credentials is not None:
            api_key = credentials[1]
        else:
            assert secret_broker is not None
            api_key = secret_broker.resolve_for_model_provider(eff_ref, "openai").decode("utf-8")

        stream_tr = (
            openai_transport_override
            if openai_transport_override is not None
            else SdkSSETransport(endpoint=eff_endpoint, api_key=api_key)
        )
        return OpenAICompatibleAdapter(
            endpoint=eff_endpoint,
            model=config["model"],
            budget=budget,
            egress_guard=egress,
            manifests=manifests,
            stream_transport=stream_tr,
            capability_profile=str(config.get("capability_profile", "openai_official")),
            task_network_mode=config["mode"],
            data_class="WORKSPACE",
            max_gateway_retries=0,
            secret_ref=eff_ref if secret_broker is not None else None,
            secret_broker=secret_broker,
            circuit_breaker=circuit_breaker,
            context_window_tokens=config.get("context_window_tokens"),
            max_output_tokens=config.get("max_output_tokens"),
        )

    return build
