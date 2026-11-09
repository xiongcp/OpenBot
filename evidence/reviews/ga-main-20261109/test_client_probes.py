import json
import time
from pathlib import Path
import pytest
from openbot.adapters.local_api.client_routes import ClientRoutes
from openbot.adapters.local_api.server import ApiRequest
from openbot.application.feishu_ingress import FeishuIngress
from openbot.application.runtime_factory import model_factory
from openbot.contracts import canonicalize
from openbot.policy.secrets.broker import SecretBroker, SecretUnavailableError
from tests.contracts.local_api.test_local_api_contracts import local_api_env, _headers
from tests.integration.test_agent_runtime import make_runtime, submit, wait_for
from tests.integration.test_client_state import apply_config

class MemBackend:
    backend_id = 'macos.Keychain'
    def __init__(self): self.store = {}
    def get_secret(self, ref):
        if ref not in self.store: raise SecretUnavailableError(ref, reason_code='MISSING')
        return self.store[ref]
    def set_secret(self, ref, value): self.store[ref] = value
    def delete_secret(self, ref): self.store.pop(ref, None)

def deadline(): return int(time.monotonic() * 1000) + 5000

def test_saved_keychain_secret_does_not_activate_default_daemon_factory(local_api_env, tmp_path):
    env = local_api_env
    runtime, state, _ = make_runtime(env, tmp_path, model_tool=False)
    broker = SecretBroker(MemBackend())
    runtime.model_factory = model_factory(None, lambda: state.settings()['config']['mode'], runtime.load_admitted_tool_manifests, secret_broker=broker)
    env[0]._client = ClientRoutes(state, runtime, secret_broker=broker)
    try:
        saved = env[0].handle(ApiRequest('POST', '/v1/client/secrets/set', headers=_headers(env[7]), body=canonicalize({'secret_ref': 'keychain:provider:openai:default', 'secret_value': 'synthetic-review-credential'})))
        assert saved.status_code == 200 and saved.json()['configured'] is True
        health = env[0].handle(ApiRequest('GET', '/v1/client/health', headers=_headers(env[7]))).json()
        assert health['credentials_configured'] is False
        task = submit(env)
        started = env[0].handle(ApiRequest('POST', f'/v1/client/tasks/{task}/start', headers=_headers(env[7]), body=b'{}'))
        assert started.status_code == 403
        assert started.json()['message'] == 'MODEL_CREDENTIALS_REQUIRED'
        print('saved=true; credentials_configured=false; start=403 MODEL_CREDENTIALS_REQUIRED')
    finally: runtime.close()

@pytest.mark.parametrize('tool,args,field', [
    ('exec.run', {'argv':['echo','synthetic-review-sensitive-canary']}, 'exec_preview'),
    ('browser.act', {'page_id':'page_test','frame_id':'main','snapshot_revision':1,'final_origin':'https://example.test','element_index':1,'tag':'input','action_kind':'FILL_INPUT','input_value':'synthetic-review-sensitive-canary','expected_label':'test'}, 'browser_act_preview'),
])
def test_approval_response_returns_registered_secret_in_new_raw_fields(local_api_env, tmp_path, tool, args, field):
    env = local_api_env
    runtime, state, _ = make_runtime(env, tmp_path, model_tool=False)
    state.redactor.register_secret('synthetic-review-sensitive-canary')
    env[0]._client = ClientRoutes(state, runtime)
    try:
        task = submit(env)
        env[2].submit(env[3].command(env[1], task, 0, 'RUNNING', 'review-running', deadline())).result(5)
        proposed = json.loads(env[4].propose(env[1], task, tool, canonicalize(args), {'workspace_generation':1, 'files':[]}, 'WORKSPACE', {'kind':'LOCAL','resource_ref':'wsp_test1'}, 'review-propose', deadline()))
        response = env[0].handle(ApiRequest('GET', '/v1/client/approvals', headers=_headers(env[9])))
        assert response.status_code == 200
        preview = next(x for x in response.json()['approvals'] if x['approval_id'] == proposed['approval_id'])
        assert preview['data_class'] == 'SENSITIVE'
        assert 'synthetic-review-sensitive-canary' not in preview['args_preview']
        assert 'synthetic-review-sensitive-canary' in json.dumps(preview[field])
        print(f'{tool}: readonly GET=200; args_preview redacted; {field} contains canary')
    finally: runtime.close()

def test_desktop_settings_save_resets_hidden_policy_and_ttl(local_api_env, tmp_path):
    env = local_api_env
    runtime, state, _ = make_runtime(env, tmp_path, model_tool=False)
    try:
        apply_config(state, policy_rules=[{'effect':'DENY','tool':'workspace.read','path_glob':'private/**'}], approval_ttl_minutes=5)
        old = state.settings()
        keys = ['locale','model','mode','max_steps','workspace_tools','browser_mode','browser_allowed_domains','skill_enabled','mcp_enabled','feishu_enabled']
        form_config = {key: old['config'][key] for key in keys}
        form_config['model'] = 'synthetic-new-model'
        preview = state.preview(canonicalize({'expected_revision':old['revision'],'config':form_config}))
        state.apply(canonicalize({**preview, 'confirm':True}), 'review-desktop-form')
        new = state.settings()['config']
        assert new['policy_rules'] == []
        assert new['approval_ttl_minutes'] == 1440
        print('ordinary form save: DENY private/** removed; TTL 5 -> 1440')
    finally: runtime.close()

def test_real_ingress_runtime_does_not_create_feishu_result_outbox(local_api_env, tmp_path):
    env = local_api_env
    runtime, state, _ = make_runtime(env, tmp_path, model_tool=False)
    try:
        apply_config(state, feishu_enabled=True)
        ingress = FeishuIngress(state, env[0]._inbox, runtime)
        ingress.configure('cli_review_app', 'review-config')
        event = {'event_id':'review_pair', 'tenant_key':'review_tenant','app_id':'cli_review_app','open_id':'ou_review_owner','chat_id':'oc_review_chat','text':'synthetic greeting'}
        candidate = ingress.receive(canonicalize(event))
        ingress.confirm(candidate['candidate_id'], 'review-confirm')
        receipt = ingress.receive(canonicalize({**event,'event_id':'review_message'}))
        task = receipt['task_id']
        wait_for(lambda: env[3].snapshot(env[1],task)['state'] == 'SUCCEEDED')
        outbox_rows = env[2].read(lambda db: db.execute("SELECT count(*) FROM outbox WHERE target_key LIKE 'feishu:%'").fetchone()[0])
        assert outbox_rows == 0
        print('paired ingress -> runtime SUCCEEDED; Feishu outbox count=0')
    finally: runtime.close()
