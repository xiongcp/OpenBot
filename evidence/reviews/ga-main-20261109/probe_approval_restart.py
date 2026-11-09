import json
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from tests.contracts.local_api.test_local_api_contracts import local_api_env
from tests.integration.test_client_state import service, apply_config
from tests.integration.test_agent_runtime import submit
from tests.integration.storage.test_recovery import MemoryChallenges
from openbot.application.agent_runtime import AgentRuntime, _SuspendForApproval
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.application.client_state import ClientState
from openbot.application.recovery import RecoveryService
from openbot.application.operations import OperationService
from openbot.application.dispatch import DispatchService
from openbot.application.state_machine import TaskStateService
from openbot.artifacts.store import ArtifactStore
from openbot.policy.approvals import ApprovalService
from openbot.storage.writer import Writer
from openbot.storage.inbox import InboundContext
from openbot.contracts import SchemaRegistry
from openbot.observability.redaction import RedactionPipeline
from openbot.domain.providers import ToolCall

if len(sys.argv) > 1:
    base = Path(sys.argv[1]); meta=json.loads((base/'restart-probe.json').read_text())
    ctx=InboundContext(**meta['context']); registry=SchemaRegistry.from_directory(Path.cwd()/'contracts')
    writer=Writer(base/'api.sqlite'); challenges=MemoryChallenges(); challenges.put(meta['approval'], meta['nonce'].encode())
    state=ClientState(writer,ctx,RedactionPipeline())
    rt=AgentRuntime(state=state,tasks=TaskStateService(writer),operations=OperationService(writer,challenges,registry),dispatcher=DispatchService(writer,registry),artifacts=ArtifactStore(writer,base/'api_blobs'),registry=registry,workspace=base/'workspace',runtime_epoch='ep_restart',model_factory=None,tool=None)
    try:
        writer.submit(RecoveryService(writer,registry).recover_epoch(ctx,'ep_restart','boot_restart','sup_restart',old_epoch_isolated=True,request_id='restart-probe-recover',deadline_monotonic_ms=int(time.monotonic()*1000)+5000)).result(5)
        summary=rt.recover_and_resume(); preview=ClientRoutes(state,rt).preview(meta['approval'])
        error=None
        try:
            ApprovalService(writer,challenges,registry).decide(ctx,meta['approval'],json.dumps({'expected_version':preview['version'],'expected_binding_hash':preview['binding_hash'],'decision':'APPROVE','nonce':meta['nonce']}),'restart-probe-decide',int(time.monotonic()*1000)+5000)
        except Exception as exc:
            error=f'{type(exc).__name__}: {exc}'
        print(json.dumps({'summary':summary,'preview_approvable':preview['approvable'],'approve_error':error,'task_state':rt._snapshot(meta['task'])['state'],'approval_state':writer.read(lambda db:db.execute('SELECT status FROM approvals WHERE approval_id=?',(meta['approval'],)).fetchone()[0])}))
    finally:
        rt.close(); writer.close()
else:
    with tempfile.TemporaryDirectory(prefix='approval-restart-review-',dir='/private/tmp') as root:
        base=Path(root); gen=local_api_env.__wrapped__(base); env=next(gen)
        state=service(env); apply_config(state,mode='CONNECTED',workspace_tools='READ_WRITE',mcp_enabled=False)
        ws=base/'workspace'; ws.mkdir(); (ws/'note.txt').write_text('before\n')
        rt=AgentRuntime(state=state,tasks=env[3],operations=env[4],dispatcher=env[5],artifacts=env[0]._artifacts,registry=env[0]._registry,workspace=ws,runtime_epoch='ep_1',model_factory=None,tool=None)
        task=submit(env,'change note'); state.start_run(task,'probe-start'); rt._transition(task,'RUNNING')
        try: rt._tool_call(task,ToolCall('patch_1','workspace.apply_patch',b'{"path":"note.txt","old_snippet":"before","new_snippet":"after"}'))
        except _SuspendForApproval: pass
        pending=state.run(task)['suspended']; apr=pending['pending_approval_id']
        (base/'restart-probe.json').write_text(json.dumps({'context':asdict(env[1]),'task':task,'approval':apr,'nonce':env[0]._challenges.get(apr).decode()}))
        rt.close(); gen.close()
        child=subprocess.run([sys.executable,__file__,str(base)],capture_output=True,text=True,check=True)
        print(child.stdout.strip())
