import json
import tempfile
from pathlib import Path
from tests.contracts.local_api.test_local_api_contracts import local_api_env
from tests.integration.test_client_state import service, apply_config
from tests.integration.test_agent_runtime import submit
from openbot.application.agent_runtime import AgentRuntime
from openbot.domain.providers import ToolCall, ToolResult, Text

with tempfile.TemporaryDirectory(prefix='core-review-', dir='/private/tmp') as root:
    base = Path(root)
    gen = local_api_env.__wrapped__(base)
    env = next(gen)
    runtime = None
    try:
        state = service(env)
        apply_config(state, mode='CONNECTED', workspace_tools='READ_WRITE', mcp_enabled=False)
        ws = base / 'workspace'
        ws.mkdir()
        (ws / 'first.txt').write_text('FIRST_RESULT_ONLY\n')
        (ws / 'second.txt').write_text('SECOND_RESULT_REQUIRED\n')
        runtime = AgentRuntime(state=state, tasks=env[3], operations=env[4], dispatcher=env[5], artifacts=env[0]._artifacts, registry=env[0]._registry, workspace=ws, runtime_epoch='ep_1', model_factory=None, tool=None)
        task = submit(env, 'read two files in order')
        state.start_run(task, 'probe-start')
        runtime._transition(task, 'RUNNING')
        c1 = ToolCall('call_first', 'workspace.read', b'{"path":"first.txt"}')
        result1 = runtime._tool_call(task, c1)
        history = [Text('read both'), c1, ToolResult(c1.call_id, result1.encode())]
        c2 = ToolCall('call_second', 'workspace.read', b'{"path":"second.txt"}')
        # This is the durable checkpoint committed by _process_tool_batch before _tool_call(c2).
        runtime._save_step_checkpoint(task, 1, history, pending_call=c2)
        before = state.run(task)['step_checkpoint']
        ops_before = state.writer.read(lambda db: db.execute('SELECT tool_id,state,canonical_args_json FROM operations WHERE task_id=? ORDER BY ordinal', (task,)).fetchall())
        summary = runtime.recover_and_resume()
        after = state.run(task)['step_checkpoint']
        item = next(x for x in after['history'] if x.get('kind') == 'tool_result' and x.get('call_id') == c2.call_id)
        print(json.dumps({'before_pending_call': before['pending_call'], 'operations': ops_before, 'after_pending_call': after['pending_call'], 'fabricated_second_output': item['output'], 'second_output_is_first_file': 'FIRST_RESULT_ONLY' in item['output'], 'second_output_missing_second_file': 'SECOND_RESULT_REQUIRED' not in item['output'], 'summary': summary}, ensure_ascii=False))
    finally:
        if runtime is not None:
            runtime.close()
        gen.close()
