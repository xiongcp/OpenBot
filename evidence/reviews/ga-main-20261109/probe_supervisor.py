import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from openbot.tools.executors.supervision_port import ProcessSupervisorService

with tempfile.TemporaryDirectory(prefix='supervisor-review-', dir='/private/tmp') as root:
    state = Path(root) / 'execution_domain.json'
    # A child launched through the runtime is not registered with ProcessSupervisorService.
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
    try:
        restarted = ProcessSupervisorService(runtime_epoch='ep_restart', state_path=state)
        proof = restarted.verify_and_isolate_epoch(supervisor_ref='sup_restart', boot_id='boot_restart')
        print(json.dumps({'case':'unregistered_live_worker', 'old_domain_isolated': proof.old_domain_isolated, 'child_still_alive': child.poll() is None, 'recorded_workers': json.loads(state.read_text())['workers']}))
        restarted.register_worker(worker_id='synthetic-container', operation_id='op_review', attempt_id='att_review', pid=2147483647, pgid=2147483647, process_start_token='stale-recorded-token', container_id='synthetic-container-still-running')
        proof2 = restarted.verify_and_isolate_epoch()
        print(json.dumps({'case':'registered_container_without_any_inspect_stop_or_remove', 'old_domain_isolated':proof2.old_domain_isolated, 'unreclaimed_containers':proof2.unreclaimed_containers, 'recorded_workers':json.loads(state.read_text())['workers']}))
    finally:
        child.terminate()
        child.wait(timeout=5)
