import asyncio
import json
import time

from openbot.application.runtime_factory import model_factory
from openbot.domain.providers import ModelRequest, Text
from openbot.policy.egress import EgressGuard
from openbot.policy.secrets.broker import SecretBroker, SecretUnavailableError
from openbot.providers.openai_compatible import OpenAICompatibleAdapter

class Backend:
    backend_id = 'macos.Keychain'
    def get_secret(self, ref):
        return b'synthetic-test-key'

class Budget:
    def reserve(self, *args): pass
    def settle(self, *args): pass
    def unknown(self, *args): pass

class Transport:
    calls = 0
    async def stream_chat(self, payload):
        self.calls += 1
        return [b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1}}\n\n', b'data: [DONE]\n\n']

def request(model):
    return ModelRequest(request_id='req_probe', model=model, blocks=(Text('hello'),), deadline_monotonic_ms=int(time.monotonic()*1000)+10000, reserved_cost_units=32)

results = {}
broker = SecretBroker(Backend())
results['no_stdin_credentials_factory'] = model_factory(None, lambda:'CONNECTED', lambda:{}, secret_broker=broker) is None
class MissingBackend:
    backend_id = 'macos.Keychain'
    def get_secret(self, ref):
        raise SecretUnavailableError(ref, reason_code='SYNTHETIC_MISSING')
try:
    stdin_build = model_factory(('https://api.example.com/v1','synthetic-test-key'), lambda:'CONNECTED', lambda:{}, secret_broker=SecretBroker(MissingBackend()), openai_transport_override=Transport())
    stdin_build({'provider':'openai_compatible','model':'gpt-5.5','mode':'CONNECTED','mcp_enabled':False,'workspace_tools':'OFF'}, Budget())
except Exception as exc:
    results['stdin_credentials_without_keychain'] = f'{type(exc).__name__}: {exc}'
build = model_factory(('https://api.example.com/v1','synthetic-test-key'), lambda:'CONNECTED', lambda:{}, secret_broker=broker)
try:
    build({'provider':'anthropic','model':'claude-3-7-sonnet-20250219','mode':'CONNECTED','mcp_enabled':False,'workspace_tools':'OFF'}, Budget())
except Exception as exc:
    results['anthropic'] = f'{type(exc).__name__}: {exc}'

tr = Transport()
build_local = model_factory(('http://127.0.0.1:11434/v1','synthetic-test-key'), lambda:'LOCAL_MODEL', lambda:{}, secret_broker=broker, openai_transport_override=tr)
local = build_local({'provider':'ollama','model':'local-pinned-model','mode':'LOCAL_MODEL','context_window_tokens':32768,'max_output_tokens':1024,'mcp_enabled':False,'workspace_tools':'OFF'}, Budget())
results['ollama_adapter'] = type(local).__name__
try:
    asyncio.run(local.generate(request('local-pinned-model')))
except Exception as exc:
    results['ollama_generate'] = f'{type(exc).__name__}: {exc}'
results['ollama_transport_calls'] = tr.calls

tr_unknown = Transport()
unknown = OpenAICompatibleAdapter(endpoint='https://api.example.com/v1', model='custom-compatible-model', budget=Budget(), egress_guard=EgressGuard(profile_network_mode='CONNECTED',profile_allowed_domains=frozenset({'api.example.com'}),workspace_allowed_domains=frozenset({'api.example.com'})), manifests={},stream_transport=tr_unknown)
try:
    asyncio.run(unknown.generate(request('custom-compatible-model')))
except Exception as exc:
    results['unknown_model'] = f'{type(exc).__name__}: {exc}'
results['unknown_model_transport_calls'] = tr_unknown.calls
print(json.dumps(results, indent=2))
