import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { validateKeychainSecretInput } from '../ui/onboarding.js';

const read = file => fs.readFileSync(new URL(file, import.meta.url), 'utf8');
const app = read('../ui/app.js');

test('R05 ordinary form preserves rules and TTL when changing language, model or browser', () => {
  // Execute the actual submit handler's config construction, before invoking IPC.
  const start = app.indexOf("  const data = new FormData($('settings-form'))");
  const end = app.indexOf('  preview = await invoke(', start);
  assert.ok(start >= 0 && end > start);
  const build = new Function('FormData', '$', 'snapshot', app.slice(start, end) + '\nreturn config;');
  const original = { locale: 'zh-CN', model: 'old', mode: 'CONNECTED', max_steps: 10,
    workspace_tools: 'READ', browser_mode: 'managed_chromium', browser_allowed_domains: [],
    skill_enabled: true, mcp_enabled: false, feishu_enabled: false,
    policy_rules: [{ effect: 'DENY', tool: '*', path_glob: 'private/**' }], approval_ttl_minutes: 5 };
  for (const change of [{ locale: 'en' }, { model: 'new' }, { browser_mode: 'system_chrome' }]) {
    const edited = { ...original, ...change };
    class Form { get(k) { return edited[k]; } has(k) { return Boolean(edited[k]); } }
    const result = build(Form, () => ({}), { settings: { config: original } });
    assert.deepEqual(result.policy_rules, original.policy_rules);
    assert.equal(result.approval_ttl_minutes, 5);
    for (const [key, value] of Object.entries(change)) assert.equal(result[key], value);
  }
});

test('R16 every offered secret ref passes the actual provider derivation and validator', () => {
  const select = read('../ui/index.html').match(/<select id="secret-ref"[^>]*>(.*?)<\/select>/s)[1];
  const expression = app.match(/const provider = (secretRef.*);/)[1];
  const providerFor = new Function('secretRef', `return ${expression};`);
  const refs = [...select.matchAll(/<option value="([^"]+)"/g)].map(m => m[1]);
  assert.ok(refs.length >= 3);
  for (const secretRef of refs) {
    const provider = providerFor(secretRef);
    assert.equal(validateKeychainSecretInput({ provider, secretRef, secretValue: 'synthetic-canary' }).secretRef, secretRef);
    if (provider === 'feishu') assert.ok(secretRef.startsWith('keychain:feishu:'));
  }
  assert.throws(() => validateKeychainSecretInput({ provider: 'openai', secretRef: 'keychain:feishu:default', secretValue: 'synthetic-canary' }), /INVALID_KEYCHAIN/);
});

test('R10 secret commands granted only through fixed local main-window capability', () => {
  const permissions = read('../src-tauri/permissions/control.toml');
  const allowed = JSON.parse(permissions.match(/commands.allow = (\[.*\])/)[1]);
  for (const command of ['client_set_secret', 'client_secret_status', 'client_delete_secret']) assert.ok(allowed.includes(command), command);
  assert.ok(!allowed.includes('*'));
  assert.ok(!allowed.includes('shell_execute'));
  const capability = JSON.parse(read('../src-tauri/capabilities/main.json'));
  assert.deepEqual(capability.windows, ['main']);
  assert.equal(capability.local, true);
  assert.equal(capability.remote, undefined);
  assert.deepEqual(capability.permissions, ['allow-client-control']);
});


test('R10 every handler is covered by application ACL manifest', () => {
  const registered = read('../src-tauri/src/lib.rs').match(/generate_handler!\[([\s\S]*?)\]/)[1].split(',').map(s => s.trim()).filter(Boolean);
  const restricted = [...read('../src-tauri/build.rs').matchAll(/"(client_[^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(restricted.sort(), registered.sort());
});

test('provider and endpoint settings are editable while opaque refs never contain secret values', () => {
  const html = read('../ui/index.html');
  for (const name of ['provider', 'endpoint', 'secret_ref']) assert.ok(html.includes(`name="${name}"`), name);
  const start = app.indexOf("  const data = new FormData($('settings-form'))");
  const end = app.indexOf('  preview = await invoke(', start);
  const build = new Function('FormData', '$', 'snapshot', app.slice(start, end) + '\nreturn config;');
  const selected = { provider: 'anthropic', endpoint: 'https://example.test', secret_ref: 'keychain:provider:anthropic:default' };
  class Form { get(k) { return selected[k] ?? ''; } has() { return false; } }
  const result = build(Form, () => ({}), { settings: { config: { provider: 'openai_compatible', endpoint: '', secret_ref: 'keychain:provider:openai:default' } } });
  for (const [key, value] of Object.entries(selected)) assert.equal(result[key], value);
  assert.equal(result.secret_value, undefined);
});
