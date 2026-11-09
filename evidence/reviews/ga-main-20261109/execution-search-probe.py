"""Previously executed review probe; saved after execution, not rerun from this file."""
import json
import tempfile
from pathlib import Path

from tests.contracts.local_api.test_local_api_contracts import local_api_env
from tests.integration.test_client_state import service, apply_config
from tests.integration.test_agent_runtime import submit, wait_for
from openbot.application.agent_runtime import AgentRuntime
from openbot.domain.providers import ToolCall, ToolResult, Text, ModelResponse

results = []


class Model:
    def __init__(self, budget):
        self.budget = budget

    async def generate(self, request):
        self.budget.reserve(request.request_id, request.reserved_cost_units)
        self.budget.settle(request.request_id, 10, 10)
        seen = [x for x in request.blocks if isinstance(x, ToolResult)]
        if seen:
            results.extend(str(x) for x in seen)
            return ModelResponse((Text('检查完毕。 Done.'),), 10, 10, False)
        return ModelResponse((ToolCall('probe_search', 'workspace.search', b'{"pattern":"REVIEW_SCOPE_CANARY","subpath":"."}'),), 10, 10, False)

    async def cancel(self, *args):
        pass

    async def close(self):
        pass


with tempfile.TemporaryDirectory(prefix='openbot-review-scope-', dir='/private/tmp') as td:
    p = Path(td)
    generator = local_api_env.__wrapped__(p)
    env = next(generator)
    try:
        ws = p / 'workspace'
        ws.mkdir()
        (ws / 'private').mkdir()
        (ws / 'private' / 'report.txt').write_text('REVIEW_SCOPE_CANARY blocked content\n')
        state = service(env)
        apply_config(state, mode='CONNECTED', mcp_enabled=False, workspace_tools='READ', policy_rules=[{'effect': 'DENY', 'tool': '*', 'path_glob': 'private/**'}])
        try:
            apply_config(state, exec_enabled=True)
        except Exception as exc:
            print('enable exec setting:', type(exc).__name__, str(exc))
        runtime = AgentRuntime(state=state, tasks=env[3], operations=env[4], dispatcher=env[5], artifacts=env[0]._artifacts, registry=env[0]._registry, workspace=ws, runtime_epoch='ep_1', model_factory=lambda cfg, budget: Model(budget), tool=None)
        task = submit(env, 'Search in workspace root')
        try:
            runtime.start(task)
            wait_for(lambda: env[3].snapshot(env[1], task)['state'] == 'SUCCEEDED')
            print('search task state:', env[3].snapshot(env[1], task)['state'])
            print('search tool result:', results)
            print('direct file policy:', runtime._evaluate_workspace_policy(task, 'workspace.read', 'READ', 'SAFE_READ', 'private/report.txt'))
            print('search operation:', env[2].read(lambda db: db.execute('SELECT tool_id,state,authorization_kind FROM operations WHERE task_id=?', (task,)).fetchall()))
        finally:
            runtime.close()
    finally:
        try:
            next(generator)
        except StopIteration:
            pass
