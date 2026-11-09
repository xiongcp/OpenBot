"""Local Ollama provider adapter verifying runner egress and zero cloud fallback (OB-026)."""

import http.client
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from openbot.boundaries import accept_model_call
from openbot.contracts import canonicalize
from openbot.domain.providers import Block, ModelRequest, ModelResponse, RequestBudget, Text
from openbot.domain.tools import ToolManifest
from openbot.policy.egress import (
    EgressGuard,
    EgressRequest,
    LocalModelRunnerAttestation,
)

MAX_OLLAMA_RESPONSE_BYTES = 1_048_576


@dataclass(frozen=True, slots=True)
class LocalModelEndpointAttestation:
    endpoint_url: str
    model_id: str
    local_weights_digest: str
    runner_offline_egress_verified: bool
    cloud_relay_enabled: bool
    web_search_plugin_enabled: bool
    supports_structured_tools: bool
    allow_runtime_model_pull: bool = False

    def validate_local_authority(self) -> None:
        parsed = urlparse(self.endpoint_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}:
            raise PermissionError("CAPABILITY_UNAVAILABLE: non-loopback local model endpoint")
        # Localhost alone NEVER proves local inference: verify weights digest, offline egress,
        # and absence of cloud relay / web search / runtime model pulling!
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.local_weights_digest):
            raise PermissionError("CAPABILITY_UNAVAILABLE: missing pinned local_weights_digest")
        if not self.runner_offline_egress_verified:
            raise PermissionError("CAPABILITY_UNAVAILABLE: runner offline egress not verified")
        if self.cloud_relay_enabled or "cloud" in self.model_id.lower():
            raise PermissionError("CAPABILITY_UNAVAILABLE: localhost cloud relay is forbidden")
        if self.web_search_plugin_enabled:
            raise PermissionError("CAPABILITY_UNAVAILABLE: runner web search plugin is forbidden")
        if self.allow_runtime_model_pull:
            raise PermissionError("CAPABILITY_UNAVAILABLE: runtime model pulling is forbidden")


@dataclass(frozen=True, slots=True)
class OllamaRawResponse:
    content: str
    tool_calls: tuple[dict[str, Any], ...]
    prompt_tokens: int
    eval_tokens: int


class OllamaTransportPort(Protocol):
    def post_chat(self, payload: dict[str, object]) -> OllamaRawResponse: ...


class OllamaHttpTransport:
    """Real loopback HTTP transport to a local Ollama runner on 127.0.0.1."""

    def __init__(self, endpoint_url: str, *, timeout_seconds: float = 10.0) -> None:
        parsed = urlparse(endpoint_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1"}:
            raise PermissionError("OllamaHttpTransport only permits loopback http endpoints")
        port = parsed.port or 11434
        self._host = f"{parsed.hostname}:{port}"
        self._path = parsed.path or "/api/chat"
        self._timeout = timeout_seconds

    def probe_models(self) -> list[dict[str, Any]]:
        conn = http.client.HTTPConnection(self._host, timeout=self._timeout)
        try:
            conn.request("GET", "/api/tags")
            resp = conn.getresponse()
            if resp.status != 200:
                raise ConnectionRefusedError(f"Ollama /api/tags returned {resp.status}")
            doc = json.loads(resp.read().decode("utf-8"))
            return list(doc.get("models", []))
        except OSError as exc:
            raise ConnectionRefusedError(str(exc)) from exc
        finally:
            conn.close()

    def post_chat(self, payload: dict[str, object]) -> OllamaRawResponse:
        conn = http.client.HTTPConnection(self._host, timeout=self._timeout)
        try:
            raw_req = json.dumps(payload).encode("utf-8")
            conn.request(
                "POST",
                self._path,
                body=raw_req,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise PermissionError("LOCAL_MODEL_REDIRECT_FORBIDDEN")
            if resp.status != 200:
                raise RuntimeError(f"Ollama /api/chat returned {resp.status}")
            raw_body = resp.read(MAX_OLLAMA_RESPONSE_BYTES + 1)
            if len(raw_body) > MAX_OLLAMA_RESPONSE_BYTES:
                raise PermissionError("OLLAMA_RESPONSE_BYTES_EXCEEDED")
            doc = json.loads(raw_body.decode("utf-8"))
            msg = dict(doc.get("message", {}))
            return OllamaRawResponse(
                content=str(msg.get("content", "")),
                tool_calls=tuple(msg.get("tool_calls", ())),
                prompt_tokens=int(doc.get("prompt_eval_count", 0)),
                eval_tokens=int(doc.get("eval_count", 0)),
            )
        except PermissionError:
            raise
        except OSError as exc:
            raise ConnectionRefusedError(str(exc)) from exc
        finally:
            conn.close()


@dataclass(frozen=True, slots=True)
class LocalGenerationResult:
    status: Literal["OK", "LOCAL_PROVIDER_FAILED"]
    model_id: str
    content: str
    candidate_tool_calls: tuple[dict[str, Any], ...]
    cloud_fallback_attempted: Literal[False] = False
    authority_granted: Literal[False] = False


class OllamaLocalProviderAdapter:
    """Execute local model requests without runtime pulls, cloud relays, or cloud fallback."""

    def __init__(
        self,
        *,
        attestation: LocalModelEndpointAttestation,
        transport: OllamaTransportPort,
        budget: RequestBudget | None = None,
        privacy_mode: Literal["LOCAL_MODEL", "OFFLINE", "CONNECTED"] = "LOCAL_MODEL",
        manifests: dict[str, ToolManifest] | None = None,
        sse_transport: Any | None = None,
    ) -> None:
        attestation.validate_local_authority()
        self._att = attestation
        self._transport = transport
        self._budget = budget
        self._privacy_mode: Literal["LOCAL_MODEL", "OFFLINE", "CONNECTED"] = privacy_mode
        self._manifests = dict(manifests or {})
        self._sse_transport = sse_transport
        self._cancelled: set[str] = set()

    def capabilities(self) -> frozenset[str]:
        if self._att.supports_structured_tools:
            return frozenset({"text_stream", "function_proposals"})
        return frozenset({"text_stream"})

    def breaker_health(self) -> dict[str, Any]:
        return {"state": "CLOSED", "consecutive_failures": 0}

    async def cancel(self, request_id: str) -> None:
        self._cancelled.add(request_id)

    async def close(self) -> None:
        return None

    async def _generate_request_async(self, request: ModelRequest) -> ModelResponse:
        if request.request_id in self._cancelled:
            raise PermissionError("LOCAL_REQUEST_CANCELLED")
        if self._budget is None:
            raise PermissionError("LOCAL_MODEL_BUDGET_REQUIRED")
        if self._sse_transport is not None:
            if request.model != self._att.model_id:
                raise PermissionError("LOCAL_MODEL_ID_MISMATCH")
            remaining_ms = request.deadline_monotonic_ms - int(time.monotonic() * 1000)
            if remaining_ms <= 0:
                raise PermissionError("LOCAL_REQUEST_DEADLINE_EXPIRED")
            eg = EgressGuard(
                profile_network_mode=self._privacy_mode,
                profile_allowed_domains=frozenset(),
                workspace_allowed_domains=frozenset(),
            ).evaluate(
                EgressRequest(
                    surface="LOCAL_MODEL_RUNNER",
                    task_network_mode="OFFLINE"
                    if self._privacy_mode == "OFFLINE"
                    else "LOCAL_MODEL",
                    data_class="WORKSPACE",
                    destination_url=self._att.endpoint_url,
                    runner_attestation=LocalModelRunnerAttestation(
                        model_id=self._att.model_id,
                        model_source_verified=bool(self._att.local_weights_digest),
                        cloud_routing_disabled=not self._att.cloud_relay_enabled,
                        web_search_disabled=not self._att.web_search_plugin_enabled,
                        egress_isolated_verified=self._att.runner_offline_egress_verified,
                    ),
                )
            )
            if eg.decision != "ALLOW":
                raise PermissionError(f"LOCAL_EGRESS_DENIED: {eg.reason_code}")
            self._budget.reserve(request.request_id, request.reserved_cost_units)
            prompt_text = "\n".join(b.text for b in request.blocks if isinstance(b, Text))
            try:
                raw_chunks = await self._sse_transport.stream_chat(
                    {
                        "model": self._att.model_id,
                        "messages": [{"role": "user", "content": prompt_text}],
                        "stream": True,
                    }
                )
            except Exception as exc:
                self._budget.unknown(request.request_id)
                raise PermissionError("LOCAL_RUNNER_FAILED_ZERO_CLOUD_FALLBACK") from exc
            text_parts: list[str] = []
            p_tok = 0
            c_tok = 0
            for chunk in raw_chunks:
                for line in chunk.decode("utf-8", errors="replace").splitlines():
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    doc = dict(json.loads(data_str))
                    for ch in doc.get("choices", []):
                        c_delta = dict(ch.get("delta", {})).get("content")
                        if isinstance(c_delta, str) and c_delta:
                            text_parts.append(c_delta)
                    if isinstance(doc.get("usage"), dict):
                        p_tok = int(doc["usage"].get("prompt_tokens", 0))
                        c_tok = int(doc["usage"].get("completion_tokens", 0))
            self._budget.settle(request.request_id, p_tok, c_tok)
            blocks: list[Block] = [Text("".join(text_parts))] if text_parts else []
            return ModelResponse(tuple(blocks), p_tok, c_tok, False)
        return self.generate_model_response(
            request,
            budget=self._budget,
            privacy_mode=self._privacy_mode,
            manifests=self._manifests,
        )

    def generate(
        self,
        request: ModelRequest | None = None,
        *,
        prompt: str = "",
        require_tools: bool = False,
        privacy_mode: Literal["LOCAL_MODEL", "OFFLINE", "CONNECTED"] = "LOCAL_MODEL",
    ) -> Any:
        if request is not None:
            return self._generate_request_async(request)
        del privacy_mode
        if require_tools and not self._att.supports_structured_tools:
            raise PermissionError("CAPABILITY_UNAVAILABLE_NO_TOOL_SUPPORT")
        try:
            resp = self._transport.post_chat(
                {
                    "model": self._att.model_id,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                }
            )
        except Exception as exc:
            return LocalGenerationResult(
                status="LOCAL_PROVIDER_FAILED",
                model_id=self._att.model_id,
                content=str(exc),
                candidate_tool_calls=(),
                cloud_fallback_attempted=False,
                authority_granted=False,
            )
        return LocalGenerationResult(
            status="OK",
            model_id=self._att.model_id,
            content=resp.content,
            candidate_tool_calls=resp.tool_calls,
            cloud_fallback_attempted=False,
            authority_granted=False,
        )

    def generate_model_response(
        self,
        request: ModelRequest,
        *,
        budget: RequestBudget,
        privacy_mode: Literal["LOCAL_MODEL", "OFFLINE", "CONNECTED"],
        manifests: dict[str, ToolManifest] | None = None,
    ) -> ModelResponse:
        if request.model != self._att.model_id:
            raise PermissionError("LOCAL_MODEL_ID_MISMATCH")
        remaining_ms = request.deadline_monotonic_ms - int(time.monotonic() * 1000)
        if remaining_ms <= 0:
            raise PermissionError("LOCAL_REQUEST_DEADLINE_EXPIRED")
        eg = EgressGuard(
            profile_network_mode=privacy_mode,
            profile_allowed_domains=frozenset(),
            workspace_allowed_domains=frozenset(),
        ).evaluate(
            EgressRequest(
                surface="LOCAL_MODEL_RUNNER",
                task_network_mode="OFFLINE" if privacy_mode == "OFFLINE" else "LOCAL_MODEL",
                data_class="WORKSPACE",
                destination_url=self._att.endpoint_url,
                runner_attestation=LocalModelRunnerAttestation(
                    model_id=self._att.model_id,
                    model_source_verified=bool(self._att.local_weights_digest),
                    cloud_routing_disabled=not self._att.cloud_relay_enabled,
                    web_search_disabled=not self._att.web_search_plugin_enabled,
                    egress_isolated_verified=self._att.runner_offline_egress_verified,
                ),
            )
        )
        if eg.decision != "ALLOW":
            raise PermissionError(f"LOCAL_EGRESS_DENIED: {eg.reason_code}")
        budget.reserve(request.request_id, request.reserved_cost_units)
        prompt = "\n".join(b.text for b in request.blocks if isinstance(b, Text))
        chat_payload: dict[str, object] = {
            "model": self._att.model_id,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
        }
        if manifests and self._att.supports_structured_tools:
            chat_payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "parameters": json.loads(m.input_schema.decode("utf-8")),
                    },
                }
                for name, m in sorted(manifests.items())
            ]
        try:
            resp = self._transport.post_chat(chat_payload)
        except Exception as exc:
            budget.unknown(request.request_id)
            raise PermissionError("LOCAL_RUNNER_FAILED_ZERO_CLOUD_FALLBACK") from exc
        if len(resp.content.encode("utf-8")) > MAX_OLLAMA_RESPONSE_BYTES:
            budget.unknown(request.request_id)
            raise PermissionError("OLLAMA_RESPONSE_BYTES_EXCEEDED")
        blocks: list[Block] = []
        if resp.content:
            blocks.append(Text(resp.content))
        if resp.tool_calls:
            if not self._att.supports_structured_tools or not manifests:
                budget.unknown(request.request_id)
                raise PermissionError("CAPABILITY_UNAVAILABLE_NO_TOOL_SUPPORT")
            for idx, tc in enumerate(resp.tool_calls):
                fn = dict(tc.get("function", {}))
                t_name = str(fn.get("name", ""))
                t_args = dict(fn.get("arguments", {}))
                if t_name not in manifests:
                    budget.unknown(request.request_id)
                    raise PermissionError(f"UNREGISTERED_LOCAL_TOOL: {t_name}")
                call_id = str(tc.get("id", f"local_call_{idx}"))
                env = canonicalize({"tool_name": t_name, "args": t_args})
                blocks.append(accept_model_call(env, manifests[t_name], call_id))
        budget.settle(request.request_id, resp.prompt_tokens, resp.eval_tokens)
        return ModelResponse(tuple(blocks), resp.prompt_tokens, resp.eval_tokens, False)
