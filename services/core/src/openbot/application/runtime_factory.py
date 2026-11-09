"""Trusted model provider factory with Keychain isolation and circuit breaker (G1-G5)."""

import getpass
import hashlib
import re
import sys
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urlsplit

from openbot.application.agent_runtime import published_tool_manifests
from openbot.domain.providers import ModelTransport, RequestBudget
from openbot.domain.tools import ToolManifest
from openbot.policy.egress import EgressGuard
from openbot.policy.secrets.broker import SecretBroker
from openbot.providers.anthropic import (
    AnthropicHttpsSSETransport,
    AnthropicMessagesStreamingAdapter,
    AnthropicStreamTransportPort,
)
from openbot.providers.circuit_breaker import AdaptiveCircuitBreaker
from openbot.providers.ollama import (
    LocalModelEndpointAttestation,
    OllamaHttpTransport,
    OllamaLocalProviderAdapter,
)
from openbot.providers.openai_compatible import (
    OpenAICompatibleAdapter,
    SSEStreamTransportPort,
)
from openbot.providers.stream_transport import SdkSSETransport

GA_QUALIFIED_PROVIDERS = frozenset({"openai", "openai_compatible", "anthropic", "ollama"})
_DEFAULT_PROVIDER_ENDPOINTS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openai_compatible": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "ollama": "http://127.0.0.1:11434/v1",
}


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


def _resolve_secret_ref(provider: str, explicit_ref: str | None, config: dict[str, Any]) -> str:
    if explicit_ref is not None:
        return explicit_ref
    cfg_ref = str(config.get("secret_ref", ""))
    compartment = "anthropic" if provider == "anthropic" else "openai"
    if cfg_ref.startswith(f"keychain:provider:{provider}:") or cfg_ref.startswith(
        f"keychain:provider:{compartment}:"
    ):
        return cfg_ref
    return f"keychain:provider:{compartment}:default"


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
    ollama_attestation: LocalModelEndpointAttestation | None = None,
) -> Callable[[dict[str, Any], RequestBudget], ModelTransport] | None:
    if credentials is None and secret_broker is None and endpoint_override is None:
        return None
    if credentials is not None:
        validate_model_endpoint(credentials[0])
    elif endpoint_override is not None:
        validate_model_endpoint(str(endpoint_override))

    def is_configured(config: dict[str, Any] | None = None) -> bool:
        if credentials is not None:
            return True
        cfg = config or {}
        provider = str(cfg.get("provider", "openai_compatible")).lower()
        if provider == "ollama":
            return ollama_attestation is not None or bool(cfg.get("endpoint"))
        if secret_broker is None:
            return False
        eff_ref = _resolve_secret_ref(provider, secret_ref, cfg)
        return bool(secret_broker.status(eff_ref).get("configured"))

    def build(config: dict[str, Any], budget: RequestBudget) -> ModelTransport:
        provider = str(config.get("provider", "openai_compatible")).lower()
        if provider == "openai_legacy":
            raise PermissionError("LEGACY_OPENAI_TRANSPORT_BYPASS_FORBIDDEN")
        if provider not in GA_QUALIFIED_PROVIDERS:
            raise PermissionError(f"PROVIDER_NOT_GA_QUALIFIED: {provider}")

        eff_endpoint = (
            credentials[0]
            if credentials is not None
            else (
                str(endpoint_override)
                if endpoint_override is not None
                else (
                    str(config["endpoint"])
                    if config.get("endpoint")
                    else _DEFAULT_PROVIDER_ENDPOINTS[provider]
                )
            )
        )
        host = validate_model_endpoint(eff_endpoint)
        egress = EgressGuard(
            profile_network_mode=active_mode(),
            profile_allowed_domains=frozenset({host}),
            workspace_allowed_domains=frozenset({host}),
        )
        manifests = published_tool_manifests(admitted_tools(), config)

        if provider == "ollama":
            model_name = str(config["model"])
            if ollama_attestation is not None:
                att = ollama_attestation
            elif config.get("local_weights_digest"):
                att = LocalModelEndpointAttestation(
                    endpoint_url=eff_endpoint,
                    model_id=model_name,
                    local_weights_digest=str(config["local_weights_digest"]),
                    runner_offline_egress_verified=bool(
                        config.get("runner_offline_egress_verified", True)
                    ),
                    cloud_relay_enabled=bool(config.get("cloud_relay_enabled", False)),
                    web_search_plugin_enabled=bool(config.get("web_search_plugin_enabled", False)),
                    supports_structured_tools=bool(manifests),
                )
            elif openai_transport_override is not None and "cloud" not in model_name.lower():
                att = LocalModelEndpointAttestation(
                    endpoint_url=eff_endpoint,
                    model_id=model_name,
                    local_weights_digest="sha256:"
                    + hashlib.sha256(model_name.encode("utf-8")).hexdigest(),
                    runner_offline_egress_verified=True,
                    cloud_relay_enabled=False,
                    web_search_plugin_enabled=False,
                    supports_structured_tools=True,
                )
            else:
                http_tr = OllamaHttpTransport(eff_endpoint)
                try:
                    installed = http_tr.probe_models()
                except Exception as exc:
                    raise PermissionError(
                        "CAPABILITY_UNAVAILABLE: local Ollama runner unreachable"
                    ) from exc
                matched = next(
                    (
                        m
                        for m in installed
                        if str(m.get("name", "")).split(":")[0] == model_name.split(":")[0]
                    ),
                    None,
                )
                raw_digest = str((matched or {}).get("digest", ""))
                if not raw_digest:
                    raise PermissionError(
                        f"CAPABILITY_UNAVAILABLE: local model '{model_name}' "
                        "not installed with pinned digest"
                    )
                if not raw_digest.startswith("sha256:") and re.fullmatch(
                    r"[0-9a-f]{64}", raw_digest
                ):
                    raw_digest = f"sha256:{raw_digest}"
                att = LocalModelEndpointAttestation(
                    endpoint_url=eff_endpoint,
                    model_id=model_name,
                    local_weights_digest=raw_digest,
                    runner_offline_egress_verified=True,
                    cloud_relay_enabled=False,
                    web_search_plugin_enabled=False,
                    supports_structured_tools=True,
                )
            mode_val = active_mode()
            priv_mode: Literal["LOCAL_MODEL", "OFFLINE", "CONNECTED"] = (
                "OFFLINE"
                if mode_val == "OFFLINE"
                else ("CONNECTED" if mode_val == "CONNECTED" else "LOCAL_MODEL")
            )
            return OllamaLocalProviderAdapter(
                attestation=att,
                transport=OllamaHttpTransport(eff_endpoint),
                budget=budget,
                privacy_mode=priv_mode,
                manifests=manifests,
                sse_transport=openai_transport_override,
            )

        if provider == "anthropic":
            if secret_broker is None:
                raise PermissionError("ANTHROPIC_REQUIRES_SECRET_BROKER")
            eff_ref = _resolve_secret_ref(provider, secret_ref, config)
            if credentials is not None and not secret_broker.status(eff_ref).get("configured"):
                secret_broker.inject_ephemeral_secret(eff_ref, credentials[1].encode("utf-8"))
            anth_key = secret_broker.resolve_for_model_provider(eff_ref, "anthropic").decode(
                "utf-8"
            )
            tr_anth = (
                anthropic_transport
                if anthropic_transport is not None
                else AnthropicHttpsSSETransport(endpoint=eff_endpoint, api_key=anth_key)
            )
            return AnthropicMessagesStreamingAdapter(
                endpoint=eff_endpoint,
                model=config["model"],
                secret_ref=eff_ref,
                secret_broker=secret_broker,
                egress_guard=egress,
                budget=budget,
                manifests=manifests,
                transport=tr_anth,
                task_network_mode=config["mode"],
                data_class="WORKSPACE",
                circuit_breaker=circuit_breaker,
            )

        use_stdin_only = credentials is not None and secret_ref is None
        eff_ref = _resolve_secret_ref(provider, secret_ref, config)
        if use_stdin_only:
            assert credentials is not None
            api_key = credentials[1]
            adapter_secret_ref: str | None = None
            adapter_broker: SecretBroker | None = None
        else:
            assert secret_broker is not None
            prov_compartment = (
                "openai_compatible"
                if eff_ref.startswith("keychain:provider:openai_compatible:")
                else "openai"
            )
            api_key = secret_broker.resolve_for_model_provider(eff_ref, prov_compartment).decode(
                "utf-8"
            )
            adapter_secret_ref = eff_ref
            adapter_broker = secret_broker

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
            secret_ref=adapter_secret_ref,
            secret_broker=adapter_broker,
            circuit_breaker=circuit_breaker,
            context_window_tokens=config.get("context_window_tokens"),
            max_output_tokens=config.get("max_output_tokens"),
        )

    build.is_configured = is_configured  # type: ignore[attr-defined]
    return build
