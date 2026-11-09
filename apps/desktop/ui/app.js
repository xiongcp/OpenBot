import { emptyTrace, mergeTrace, effectStage, totals } from './projection.js';
import { translate } from './i18n.js';
import { buildMultiFileDiffModel, computeApprovalCountdown } from './diff_viewer.js';
import { createReconciliationWizardState, validateReconciliationSubmission } from './reconcile_wizard.js';
import { computeHierarchicalDagLayout } from './dag_layout.js';
import { evaluateOnboardingState, evaluateGaOnboardingReadiness, validateKeychainSecretInput } from './onboarding.js';

const $ = id => document.getElementById(id);
let locale = 'zh-CN', theme = 'light', snapshot = null, selectedTask = null, selectedEvent = null;
let trace = emptyTrace(), view = 'runs', connected = false, polling = false, busy = false;
let preview = null, settingsDirty = false, renderedSettingsRevision = null, renderKey = '';
let activeReconcileState = null;
const t = key => translate(locale, key);
const text = (id, value) => { $(id).textContent = value ?? '—'; };
const el = (tag, value, cls) => { const node = document.createElement(tag); if (value != null) node.textContent = value; if (cls) node.className = cls; return node; };
const invoke = (command, args = {}) => {
  if (!globalThis.__TAURI__?.core?.invoke) return Promise.reject(Error('NATIVE_CLIENT_REQUIRED'));
  return globalThis.__TAURI__.core.invoke(command, args);
};
function banner(message) { text('banner', message); $('banner').hidden = !message; }
function localize() {
  document.documentElement.lang = locale;
  document.querySelectorAll('[data-i18n]').forEach(node => { node.textContent = t(node.dataset.i18n); });
}
function mutationState() {
  document.querySelectorAll('[data-mutation]').forEach(node => { node.disabled = !connected || busy; });
}
async function action(fn) {
  if (busy || !connected) return;
  busy = true; mutationState();
  try { banner(''); await fn(); await refresh(true); }
  catch (error) {
    const isConflict = String(error).includes('CONFLICT');
    banner(`${t(isConflict ? 'stale' : 'failed')} · ${String(error).slice(0, 100)}`);
    if (isConflict) {
      preview = null; settingsDirty = false; renderedSettingsRevision = null; $('settings-preview').hidden = true;
      try { await refresh(true); } catch {}
    }
  }
  finally { busy = false; mutationState(); }
}
function selectTask(id) { if (selectedTask === id) return; selectedTask = id; selectedEvent = null; trace = emptyTrace(); renderKey = ''; render(true); refresh(); }
function switchView(next) {
  view = next;
  document.querySelectorAll('.view').forEach(node => { node.hidden = node.id !== `view-${view}`; });
  document.querySelectorAll('.nav').forEach(node => node.classList.toggle('active', node.dataset.view === view));
  render(true);
}
function renderGraph() {
  const graph = $('graph'); graph.replaceChildren();
  $('timeline-list').replaceChildren();
  if (!trace.events.length) { graph.append(el('p', t(selectedTask && !trace.runId ? 'legacy' : 'noTrace'), 'graph-empty')); graph.style.height = '300px'; return; }
  const width = Math.max(570, $('graph-scroll').clientWidth), card = 164;
  const dag = computeHierarchicalDagLayout(trace.events);
  const points = new Map(dag.nodes.map(n => [n.id, { x: n.x, y: n.y }]));
  const totalHeight = Math.max(300, (dag.maxDepth + 1) * 100 + 20);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const defs = document.createElementNS(svg.namespaceURI, 'defs'), marker = document.createElementNS(svg.namespaceURI, 'marker'), arrow = document.createElementNS(svg.namespaceURI, 'path');
  marker.setAttribute('id', 'causal-arrow'); marker.setAttribute('viewBox', '0 0 8 8'); marker.setAttribute('refX', '8'); marker.setAttribute('refY', '4'); marker.setAttribute('markerWidth', '5'); marker.setAttribute('markerHeight', '5'); marker.setAttribute('orient', 'auto'); arrow.setAttribute('d', 'M0 0 L8 4 L0 8'); arrow.setAttribute('fill', '#9bb58e'); marker.append(arrow); defs.append(marker); svg.append(defs);
  svg.setAttribute('width', width); svg.setAttribute('height', totalHeight); graph.append(svg);
  for (const edge of dag.edges) {
    const p = points.get(edge.from), q = points.get(edge.to);
    if (!p || !q) continue;
    const line = document.createElementNS(svg.namespaceURI, 'path');
    let path;
    if (p.y === q.y) { const forward = p.x < q.x; path = `M ${p.x + (forward ? card : 0)} ${p.y + 33} L ${q.x + (forward ? 0 : card)} ${q.y + 33}`; }
    else path = `M ${p.x + card / 2} ${p.y + 66} L ${q.x + card / 2} ${q.y}`;
    line.setAttribute('marker-end', 'url(#causal-arrow)'); line.setAttribute('d', path); line.setAttribute('fill', 'none'); line.setAttribute('stroke', '#b2c8a6'); line.setAttribute('stroke-width', '1.3'); svg.append(line);
  }
  trace.events.forEach((event, i) => {
    const p = points.get(event.event_id) || { x: 24, y: 22 + i * 100 }, node = el('button', null, `graph-node ${effectStage(event)}`);
    node.style.left = `${p.x}px`; node.style.top = `${p.y}px`;
    node.classList.toggle('active', event.event_id === selectedEvent);
    node.append(el('span', `STEP ${String(i + 1).padStart(2, '0')}`, 'ordinal'), el('strong', t(event.kind)), el('small', event.kind === 'WAITING_APPROVAL' ? '◇' : '•'));
    node.addEventListener('click', () => { selectedEvent = event.event_id; renderGraph(); renderDetails(); }); graph.append(node);
    const item = el('li'), button = el('button', `${new Date(event.occurred_at_ms).toLocaleTimeString()} · ${t(event.kind)}`);
    button.addEventListener('click', () => { selectedEvent = event.event_id; renderGraph(); renderDetails(); }); item.append(button); $('timeline-list').append(item);
  });
  graph.style.height = `${totalHeight}px`;
}
function renderDetails() {
  const target = $('details'); target.replaceChildren();
  const event = trace.events.find(e => e.event_id === selectedEvent);
  if (!event) { target.append(el('p', t('detailsHint'))); return; }
  target.append(el('div', t(effectStage(event)), 'detail-tag'), el('h3', t(event.kind)));
  const list = el('dl');
  for (const [key, value] of Object.entries({ event_id: event.event_id, run_id: event.run_id, config_revision: event.config_revision, parent_event_id: event.parent_event_id, ...event.data })) {
    if (value == null || key === 'text') continue;
    list.append(el('dt', t(key)), el('dd', String(value)));
  }
  target.append(list);
  if (event.data.text) target.append(el('pre', event.data.text));
}
function renderPairing() {
  const info = snapshot?.feishu, target = $('feishu-candidates'); target.replaceChildren();
  text('feishu-stage', `${info?.app_id || '—'} · ${t(info?.stage || 'NOT_CONNECTED')}`);
  if (!info?.candidates?.length) target.append(el('p', t('noCandidates'), 'muted'));
  for (const candidate of info?.candidates || []) {
    const card = el('article', null, 'approval-card'), list = el('dl');
    for (const key of ['tenant_key','app_id','open_id','chat_id']) list.append(el('dt',t(key)),el('dd',candidate[key]));
    const confirm = el('button',t('confirmPair'),'primary'); confirm.dataset.mutation = '';
    confirm.addEventListener('click', () => action(() => invoke('client_confirm_pair', { candidateId: candidate.candidate_id })));
    card.append(list,confirm); target.append(card);
  }
}
function renderApprovals() {
  const list = $('approvals-list'); list.replaceChildren();
  const approvals = snapshot?.approvals?.approvals || [];
  if (!approvals.length) list.append(el('p', t('noApprovals'), 'muted'));
  approvals.forEach(approval => {
    const card = el('article', null, 'panel approval-card');
    const countdown = computeApprovalCountdown(approval.expires_at_ms, Date.now(), {
      preconditionDrift: approval.precondition_drift,
      truncated: approval.truncated,
      approvable: approval.approvable,
      dataClass: approval.data_class,
      unapprovableReason: approval.unapprovable_reason,
    });
    const multiDiff = buildMultiFileDiffModel(approval, 'split');
    card.append(
      el('h2', approval.tool_name),
      el('p', `${t('effect')}: ${approval.effect} · ${approval.data_class} · TTL: ${countdown.remainingSeconds}s`),
      el('p', approval.destination_summary),
      el('pre', approval.args_preview),
      el('p', approval.binding_hash),
    );
    for (const fileItem of multiDiff.files) {
      if (!fileItem.model.rows.length) continue;
      const fileBox = el('div', null, 'diff-file');
      const hdr = el('div', null, 'diff-file-header');
      hdr.append(el('span', fileItem.path), el('span', `${fileItem.model.oldBadge} → ${fileItem.model.newBadge}`));
      fileBox.append(hdr);
      for (const row of fileItem.model.rows) {
        fileBox.append(el('div', row.text, `diff-row ${row.kind}`));
      }
      card.append(fileBox);
    }
    if (countdown.approveDisabled && !countdown.expired) {
      card.append(el('div', `${t('unapprovable_banner')} (${countdown.reason || 'UNAPPROVABLE'})`, 'notice'));
    }
    const controls = el('div', null, 'approval-actions');
    for (const decision of ['APPROVE','DENY']) {
      const isApprove = decision === 'APPROVE';
      const button = el('button', t(countdown.expired ? 'expired' : isApprove ? 'approve' : 'deny'), isApprove ? 'primary' : 'secondary');
      button.disabled = (isApprove ? countdown.approveDisabled : countdown.expired) || busy || !connected;
      button.addEventListener('click', () => action(async () => { await invoke('client_decide', { approvalId: approval.approval_id, decision, expectedVersion: approval.version, bindingHash: approval.binding_hash }); }));
      controls.append(button);
    }
    card.append(controls); list.append(card);
  });
}
function renderReconcile(run) {
  const panel = $('reconcile-panel');
  if (!panel) return;
  const unkOp = run?.unknown_operations?.[0];
  if (!unkOp) {
    panel.hidden = true;
    activeReconcileState = null;
    return;
  }
  activeReconcileState = createReconciliationWizardState(unkOp);
  panel.hidden = false;
  text('reconcile-meta', `${activeReconcileState.operationId} · ${activeReconcileState.toolName} · v${activeReconcileState.expectedVersion} · ${unkOp.args_summary || ''}`);
}
function renderOnboarding() {
  const box = $('onboarding-banner');
  if (!box) return;
  const health = snapshot?.health || {};
  const basic = evaluateOnboardingState({
    daemonAlive: connected,
    workspaceBound: Boolean(snapshot?.settings),
    credentialsConfigured: Boolean(health.credentials_configured),
    doctorPassed: Boolean(connected && health.credentials_configured),
  });
  const ga = evaluateGaOnboardingReadiness({
    os: 'Darwin',
    arch: 'arm64',
    macosMajor: 15,
    externalRuntimeReady: connected,
    browserMode: snapshot?.settings?.config?.browser_mode || 'managed_chromium',
    managedChromiumReady: connected,
    systemChromeCompatible: connected,
    daemonAlive: connected,
    workspaceBound: Boolean(snapshot?.settings),
    credentialsConfigured: Boolean(health.credentials_configured),
    safetyDrillCompleted: (snapshot?.runs?.runs?.length || 0) > 0,
  });
  if (basic.ready && ga.ready) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  box.textContent = `${t('onboarding_title')} · ${ga.currentStep}${ga.blockerCode ? ` (${ga.blockerCode})` : ''}`;
}
function renderSettings() {
  if (!snapshot) return;
  const settings = snapshot.settings, form = $('settings-form');
  text('settings-revision', `${t('revision')} ${settings.revision}`);
  if (settingsDirty || renderedSettingsRevision === settings.revision) return;
  for (const [key, value] of Object.entries(settings.config)) {
    const input = form.elements.namedItem(key);
    if (!input) continue;
    if (typeof value === 'boolean') input.checked = value;
    else if (Array.isArray(value)) input.value = value.join(', ');
    else input.value = value;
  }
  renderedSettingsRevision = settings.revision;
}
function renderInventory() {
  const list = $('inventory-list'); list.replaceChildren();
  for (const [name, enabled, used, description] of [
    ['demo-summary · 1.0.0', snapshot?.settings.config.skill_enabled, trace.events.some(e => e.kind === 'SKILL_LOADED'), 'PROJECT_SOURCE · read-only instruction'],
    ['openbot-demo-read · 1.0.0', snapshot?.settings.config.mcp_enabled, trace.events.some(e => e.kind === 'TOOL_DISPATCHED'), 'JSON-RPC · pinned image · network=none · demo.txt'],
  ]) {
    const card = el('article', null, 'panel inventory-card'), tags = el('div', null, 'tags');
    tags.append(el('span', t('admitted')), el('span', t(enabled ? 'enabled' : 'disabled')), el('span', t(used ? 'used' : 'notUsed')));
    card.append(el('h2', name), el('p', description), tags); list.append(card);
  }
}
function render(force = false) {
  const key = JSON.stringify([locale, theme, selectedTask, selectedEvent, trace.lastSeq, snapshot, connected]);
  if (!force && key === renderKey) return; renderKey = key;
  document.documentElement.dataset.theme = theme;
  localize(); mutationState();
  const runs = snapshot?.runs?.runs || [], run = runs.find(r => r.task_id === selectedTask);
  const taskList = $('task-list'); taskList.replaceChildren();
  for (const item of runs) {
    const button = el('button', null, `task-item${item.task_id === selectedTask ? ' selected' : ''}`);
    button.append(el('strong', item.goal), el('small', t(item.state))); button.addEventListener('click', () => selectTask(item.task_id)); taskList.append(button);
  }
  text('run-title', run?.goal || t('empty'));
  text('run-subtitle', run ? `${t('revision')} ${run.config_revision ?? '—'} · ${trace.events.find(e => e.kind === 'MODEL_REQUESTED')?.data.model || '—'}` : t('emptyHelp'));
  text('run-state', run ? t(run.state) : '—'); text('run-id', run?.run_id || '—');
  $('start-task').hidden = !run || run.state !== 'QUEUED' || !!run.run_id;
  renderPairing();
  renderOnboarding();
  renderReconcile(run);
  $('cancel-task').hidden = !run || ['SUCCEEDED','FAILED','CANCELLED','PARTIAL'].includes(run.state);
  text('run-notice', run?.state === 'RECONCILING' ? t('unknown') : trace.missingParents.length ? t('missing') : t('reconcile'));
  $('run-notice').hidden = !run?.requires_reconciliation && !trace.missingParents.length && run?.state !== 'RECONCILING';
  const n = totals(trace.events); text('token-total', trace.events.length ? (n.input + n.output).toLocaleString() : '—');
  text('token-split', n.estimated ? t('estimate') : `${t('input')} ${n.input} / ${t('output')} ${n.output}`); text('tool-total', n.calls); text('event-count', trace.events.length);
  const health = snapshot?.health || {}, healthList = $('health-list'); healthList.replaceChildren();
  for (const [name, ready] of [['daemon',connected],['model',health.credentials_configured],['isolation',health.executor_available],['feishu',health.gateway === 'CONNECTED']]) {
    const row = el('div', null, 'health-row'); row.append(el('span', t(name)), el('span', t(ready ? 'ready' : 'unavailable'), ready ? 'ready' : 'unavailable')); healthList.append(row);
  }
  text('approval-count', snapshot?.approvals.approvals.length || 0);
  const result = trace.events.findLast(e => e.kind === 'OUTCOME_VERIFIED'); $('result-section').hidden = !result; text('result-text', result?.data.text);
  renderGraph(); renderDetails(); renderApprovals(); renderSettings(); renderInventory();
}
async function refresh(force = false) {
  if (polling) return; polling = true;
  try {
    snapshot = await invoke('client_snapshot'); connected = true;
    locale = snapshot.settings.config.locale;
    const runs = snapshot.runs.runs;
    if (!selectedTask && runs.length) selectedTask = runs[0].task_id;
    const task = selectedTask;
    if (task) {
      let batch;
      try { batch = await invoke('client_trace', { taskId: task, afterSeq: trace.lastSeq }); }
      catch (error) {
        if (!String(error).includes('EVENT_CURSOR_EXPIRED')) throw error;
        trace = emptyTrace(); batch = await invoke('client_trace', { taskId: task, afterSeq: 0 });
      }
      if (task === selectedTask) {
        trace = mergeTrace(trace, batch);
        if (!selectedEvent) selectedEvent = trace.events.findLast(e => e.kind === 'OUTCOME_VERIFIED')?.event_id || trace.events.at(-1)?.event_id;
      }
    }
    if (force) banner(''); render(force);
  } catch (error) { connected = false; banner(`${t('disconnected')} · ${t('connectHelp')} (${String(error).slice(0,90)})`); render(true); }
  finally { polling = false; }
}

document.querySelectorAll('[data-view]').forEach(button => button.addEventListener('click', () => switchView(button.dataset.view)));
$('reconnect').addEventListener('click', async () => { preview = null; settingsDirty = false; renderedSettingsRevision = null; $('settings-preview').hidden = true; try { await invoke('client_reconnect'); } catch {} await refresh(true); });
$('new-task').addEventListener('click', () => { $('goal').value = t('defaultGoal'); $('task-dialog').showModal(); });
$('close-dialog').addEventListener('click', () => $('task-dialog').close());
$('task-form').addEventListener('submit', event => { event.preventDefault(); action(async () => {
  const created = await invoke('client_create', { goal: $('goal').value });
  $('task-dialog').close(); selectedTask = created.task_id; selectedEvent = null; trace = emptyTrace(); switchView('runs');
  await invoke('client_start', { taskId: created.task_id });
}); });
$('start-task').addEventListener('click', () => action(() => invoke('client_start', { taskId: selectedTask })));
$('cancel-task').addEventListener('click', () => action(async () => {
  const run = snapshot.runs.runs.find(r => r.task_id === selectedTask);
  await invoke('client_cancel', { taskId: selectedTask, expectedVersion: run.version });
}));
$('theme-toggle')?.addEventListener('click', () => {
  theme = theme === 'dark' ? 'light' : 'dark';
  render(true);
});
$('language').addEventListener('click', () => action(async () => {
  const p = await invoke('client_preview_settings', { expectedRevision: snapshot.settings.revision, config: { ...snapshot.settings.config, locale: locale === 'en' ? 'zh-CN' : 'en' } });
  await invoke('client_apply_settings', { preview: { ...p, confirm: true } });
}));
$('reconcile-form')?.addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    if (!activeReconcileState) return;
    const validated = validateReconciliationSubmission({
      operationId: activeReconcileState.operationId,
      expectedVersion: activeReconcileState.expectedVersion,
      outcome: $('reconcile-outcome').value,
      evidenceContent: $('reconcile-evidence').value,
    });
    const artifactIds = [];
    if (validated.outcome !== 'KEEP_UNKNOWN') {
      const ev = await invoke('client_submit_evidence', {
        operationId: validated.operationId,
        content: validated.evidenceContent,
      });
      const artId = ev?.object_id || ev?.artifact_id;
      if (artId) artifactIds.push(artId);
    }
    await invoke('client_reconcile_operation', {
      operationId: validated.operationId,
      expectedVersion: validated.expectedVersion,
      outcome: validated.outcome,
      evidenceArtifactIds: artifactIds,
    });
    $('reconcile-evidence').value = '';
  });
});
$('settings-form').addEventListener('input', () => { settingsDirty = true; preview = null; $('settings-preview').hidden = true; });
$('settings-form').elements.namedItem('provider').addEventListener('change', event => {
  const provider = event.target.value === 'openai_compatible' ? 'openai' : event.target.value;
  $('settings-form').elements.namedItem('secret_ref').value = `keychain:provider:${provider}:default`;
});
$('settings-form').addEventListener('submit', event => { event.preventDefault(); action(async () => {
  const data = new FormData($('settings-form')), config = { ...snapshot.settings.config, ...Object.fromEntries(['locale','model','mode','workspace_tools','browser_mode','provider','endpoint','secret_ref'].map(k => [k,data.get(k)])) };
  config.max_steps = Number(data.get('max_steps'));
  const rawDoms = String(data.get('browser_allowed_domains') || '').trim();
  config.browser_allowed_domains = rawDoms ? rawDoms.split(',').map(s => s.trim()).filter(Boolean) : [];
  for (const key of ['skill_enabled','mcp_enabled','feishu_enabled']) config[key] = data.has(key);
  preview = await invoke('client_preview_settings', { expectedRevision: snapshot.settings.revision, config });
  text('settings-diff', preview.changes.map(k => `${t(k === 'max_steps' ? 'steps' : k)}: ${JSON.stringify(snapshot.settings.config[k])} → ${JSON.stringify(preview.config[k])}`).join('\n') || '—');
  $('settings-preview').hidden = false;
}); });
$('apply-settings').addEventListener('click', () => action(async () => {
  if (!preview) return;
  await invoke('client_apply_settings', { preview: { ...preview, confirm: true } });
  preview = null; settingsDirty = false; renderedSettingsRevision = null; $('settings-preview').hidden = true;
}));
$('secret-form')?.addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const secretRef = $('secret-ref').value;
    const rawValue = $('secret-value').value;
    $('secret-value').value = '';
    const provider = secretRef.startsWith('keychain:feishu:') || secretRef.startsWith('channel:feishu:') ? 'feishu' : (secretRef.split(':')[2] || secretRef.split(':')[1] || 'openai');
    const checked = validateKeychainSecretInput({ provider, secretRef, secretValue: rawValue });
    const res = await invoke('client_set_secret', { secretRef: checked.secretRef, secretValue: rawValue });
    text('secret-status-note', `${checked.secretRef}: ${res.configured ? t('secret_configured') : t('secret_missing')} (${res.backend})`);
  });
});
$('delete-secret')?.addEventListener('click', () => action(async () => {
  const secretRef = $('secret-ref').value;
  $('secret-value').value = '';
  const res = await invoke('client_delete_secret', { secretRef });
  text('secret-status-note', `${secretRef}: ${res.configured ? t('secret_configured') : t('secret_missing')}`);
}));
window.addEventListener('keydown', event => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    $('goal').value = t('defaultGoal');
    $('task-dialog').showModal();
  }
});
window.addEventListener('resize', () => renderGraph());
localize(); render(true); refresh(); setInterval(refresh, 1800);
