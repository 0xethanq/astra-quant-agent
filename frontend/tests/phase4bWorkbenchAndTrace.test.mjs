/**
 * Phase 4B frontend contracts: Strategy Workbench drawers, deep-links, Trace panels & attribution.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const ROOT = path.resolve(import.meta.dirname, '..');
const SRC = path.join(ROOT, 'src');

const wbLogic = await import(
  pathToFileURL(path.join(SRC, 'views', 'admin', 'strategy', 'workbenchLogic.ts')).href
);
const agentLogic = await import(
  pathToFileURL(path.join(SRC, 'views', 'admin', 'agent', 'agentLogic.ts')).href
);

test('parseAgentDeepLinkQuery prioritizes prompt, cycle_id, position_uid, and version_id', () => {
  const labels = {
    defaultLabel: 'Default Inquiry',
    cycleLabel: (id) => `Cycle ${id}`,
    cyclePrompt: (id) => `Inspect cycle ${id}`,
    positionLabel: (uid) => `Position ${uid}`,
    positionPrompt: (uid) => `Inspect position ${uid}`,
    versionLabel: (id) => `Version ${id}`,
    versionPrompt: (id) => `Inspect version ${id}`,
  };

  assert.equal(agentLogic.parseAgentDeepLinkQuery({}, labels), null);
  assert.deepEqual(
    agentLogic.parseAgentDeepLinkQuery({ prompt: 'Why did BTC skip?', label: 'BTC Question', cycle_id: 'c1' }, labels),
    { label: 'BTC Question', prompt: 'Why did BTC skip?' },
  );
  assert.deepEqual(
    agentLogic.parseAgentDeepLinkQuery({ prompt: 'Plain question' }, labels),
    { label: 'Default Inquiry', prompt: 'Plain question' },
  );
  assert.deepEqual(
    agentLogic.parseAgentDeepLinkQuery({ cycle_id: 'cyc_123' }, labels),
    { label: 'Cycle cyc_123', prompt: 'Inspect cycle cyc_123' },
  );
  assert.deepEqual(
    agentLogic.parseAgentDeepLinkQuery({ position_uid: 'pos_456' }, labels),
    { label: 'Position pos_456', prompt: 'Inspect position pos_456' },
  );
  assert.deepEqual(
    agentLogic.parseAgentDeepLinkQuery({ version_id: 'ver_789' }, labels),
    { label: 'Version ver_789', prompt: 'Inspect version ver_789' },
  );
});

test('workbenchLogic extracts equity series, parses risk overrides, and formats deltas', () => {
  assert.deepEqual(
    wbLogic.extractEquitySeries([{ equity: 10000 }, { equity: 10250.5 }]),
    [10000, 10250.5],
  );
  assert.deepEqual(
    wbLogic.extractEquitySeries([[1700000000, 10000], [1700000900, 9950]]),
    [10000, 9950],
  );
  assert.deepEqual(
    wbLogic.extractEquitySeries([null, { equity: null }, [1, false], [2, ''], { equity: 0 }]),
    [0],
  );
  assert.equal(wbLogic.parseRiskOverridesInput('   '), null);
  assert.deepEqual(
    wbLogic.parseRiskOverridesInput('{"ASTRA_MIN_RISK_REWARD": 2.5, "ASTRA_MAX_LEVERAGE": null}', { allowNull: true }),
    { ASTRA_MIN_RISK_REWARD: 2.5, ASTRA_MAX_LEVERAGE: null },
  );
  assert.throws(() => wbLogic.parseRiskOverridesInput('[1, 2]'));
  assert.throws(() => wbLogic.parseRiskOverridesInput('{"ASTRA_MAX_LEVERAGE": "bad"}'));
  for (const value of ['false', '""', 'null', '1e999']) {
    assert.throws(() => wbLogic.parseRiskOverridesInput(`{"ASTRA_MAX_LEVERAGE": ${value}}`));
  }
  assert.equal(wbLogic.formatSignedPct(3.25), '+3.25%');
  assert.equal(wbLogic.formatSignedPct(-1.5), '-1.50%');
  assert.equal(wbLogic.formatSignedNumber(4.5, 1), '+4.5');
  assert.equal(wbLogic.formatSignedR(1.25), '+1.25R');
  assert.equal(wbLogic.formatSignedR(-0.5), '-0.50R');
  assert.equal(wbLogic.formatSignedR(null), '--');
  assert.equal(wbLogic.shadowArmStatusClass('active'), 'badge-up');
  assert.equal(wbLogic.shadowArmStatusClass('stopped'), 'badge-warn');
  assert.deepEqual(wbLogic.buildAskAgentVersionQuery({ id: 'abc123' }), { version_id: 'abc123' });
});

test('Phase 4B frontend views wire all Workbench, Trace, Attribution, and Deep-Link contracts', () => {
  const center = readFileSync(path.join(SRC, 'views/admin/StrategyCenterPage.vue'), 'utf8');
  assert.match(center, /ref<PrimaryView>\('overview'\)/);
  assert.doesNotMatch(center, /st-kpi-strip/);
  assert.match(center, /@click="refreshPage"/);
  assert.match(center, /runPanel\.value\?\.reload\(\)/);
  assert.match(center, /plazaPanel\.value\?\.loadInventory\(\)/);

  const wbTab = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  assert.doesNotMatch(wbTab, /v-model="counter4hPolicy"/);
  const draft = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyDraftForm.vue'), 'utf8');
  assert.match(wbTab, /<StrategyDraftForm/);
  assert.doesNotMatch(draft, /v-model="counter4hPolicy"/);
  assert.match(draft, /mode: 'llm_portfolio_v2',\s*schema_version: 'llm_portfolio_v2'/);
  assert.doesNotMatch(wbTab, /\/playbooks/);
  assert.doesNotMatch(wbTab, /\/opportunity-funnel/);
  assert.doesNotMatch(wbTab, /\/golden-scenarios\//);
  assert.doesNotMatch(wbTab, /\/parity-audit/);
  assert.match(wbTab, /\/rollback/);
  assert.match(wbTab, /\/risk-overrides/);
  assert.match(wbTab, /\/attribution/);
  assert.doesNotMatch(wbTab, /\/shadow\/(start|arms)/);
  const run = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyRunTab.vue'), 'utf8');
  assert.match(run, /<StrategyDraftForm/);
  assert.match(run, /:open="createOpen"/);
  assert.match(run, /<details class="sr-runtime">/);
  assert.match(run, /\/shadow\/portfolio/);
  assert.match(run, /\/shadow\/arms/);
  assert.match(run, /account_scope=\$\{encodeURIComponent/);
  assert.match(wbTab, /\/what-if-exits/);
  assert.match(wbTab, /WorkbenchDiffDrawer/);
  assert.match(wbTab, /WorkbenchReplayDrawer/);
  const evoTab = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyEvolutionTab.vue'), 'utf8');
  assert.match(evoTab, /\/api\/v1\/admin\/strategy-workbench\/causal-lessons/);

  const riskTab = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyRiskTab.vue'), 'utf8');
  assert.match(riskTab, /showAdvancedGroups/);
  assert.match(riskTab, /id="rk-advanced-groups"/);
  assert.match(riskTab, /showAdvisoryParams/);
  assert.match(riskTab, /id="rk-advisory-params"/);
  assert.match(riskTab, /isAiOnlyMode/);

  const cloneModal = readFileSync(path.join(SRC, 'views/admin/strategy/WorkbenchCloneModal.vue'), 'utf8');
  assert.doesNotMatch(cloneModal, /candidate_portfolio_v3/);
  assert.match(cloneModal, /cadenceOverride/);
  assert.match(cloneModal, /handoffOverride/);

  const posPanel = readFileSync(path.join(SRC, 'components/dashboard/PositionsOrdersPanel.vue'), 'utf8');
  assert.match(posPanel, /entry_playbook/);

  // 2.0 workbench, attribution, handoff preview, and 8-stage diagnostics contracts
  assert.match(wbTab, /\/versions\/clone/);
  assert.match(wbTab, /\/effective-settings/);
  assert.match(wbTab, /\/runtime-diagnostics/);
  assert.match(wbTab, /WorkbenchAiLabPanel/);
  assert.match(wbTab, /WorkbenchLineageSidebar/);
  assert.match(wbTab, /WorkbenchCloneModal/);
  assert.match(wbTab, /WorkbenchEffectiveSettingsCard/);
  assert.match(wbTab, /WorkbenchRuntimeStrip/);
  assert.match(wbTab, /anonymization_mode/);
  assert.match(wbTab, /idempotency_key/);
  const aiLab = readFileSync(path.join(SRC, 'views/admin/strategy/WorkbenchAiLabPanel.vue'), 'utf8');
  assert.match(aiLab, /\/replay\/preflight/);
  assert.match(aiLab, /\/ai-attribution\/jobs/);
  assert.match(aiLab, /forward_ai_attribution/);
  assert.match(aiLab, /liveForwardAi/);
  assert.match(aiLab, /includeCouncil/);
  assert.match(aiLab, /repeatTrials/);
  assert.doesNotMatch(aiLab, /runPlacebo/);
  const importModal = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyPackageImportModal.vue'), 'utf8');
  assert.match(importModal, /duplicate_match/);
  assert.match(importModal, /reuse_existing/);
  assert.match(importModal, /expected_canonical_sha256/);
  const replayDrawer = readFileSync(path.join(SRC, 'views/admin/strategy/WorkbenchReplayDrawer.vue'), 'utf8');
  assert.match(replayDrawer, /inference_health/);
  assert.match(replayDrawer, /cutoff_exposure/);
  assert.match(replayDrawer, /blind_audit/);
  assert.match(replayDrawer, /repeat_stability/);
  const revPanel = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyReviewPanel.vue'), 'utf8');
  assert.match(revPanel, /reviewVerdictBadgeClass/);
  assert.match(revPanel, /environment_policy/);
  assert.match(revPanel, /forward_ai_attribution/);
  assert.match(revPanel, /handoff_preview/);
  assert.equal(wbLogic.reviewVerdictBadgeClass('ready_for_confirmation'), 'badge-up');
  assert.equal(wbLogic.reviewVerdictBadgeClass('reject'), 'badge-down');
  assert.equal(wbLogic.reviewVerdictBadgeClass('needs_evidence'), 'badge-warn');
  assert.equal(wbLogic.postPublishBadgeClass('healthy'), 'badge-up');
  assert.equal(wbLogic.postPublishBadgeClass('rollback_advised'), 'badge-down');
  assert.equal(wbLogic.postPublishBadgeClass('observing'), 'badge-warn');
  const runtimeStrip = readFileSync(path.join(SRC, 'views/admin/strategy/WorkbenchRuntimeStrip.vue'), 'utf8');
  assert.match(runtimeStrip, /post_publish_observation/);
  assert.match(runtimeStrip, /postPublishBadgeClass/);
  assert.match(runtimeStrip, /rollback_advised/);
  const tree = wbLogic.buildVersionLineageTree([
    { id: 'v1', name: 'Root', mode: 'quant_pure', cadence_minutes: 60, exit_policy: 'chandelier' },
    { id: 'v2', name: 'Child', mode: 'candidate_portfolio_v3', parent_version_id: 'v1', cadence_minutes: 60, exit_policy: 'chandelier' },
  ]);
  assert.deepEqual(tree.map((n) => [n.version.id, n.depth, n.parentName]), [
    ['v1', 0, null],
    ['v2', 1, 'Root'],
  ]);
  assert.match(posPanel, /invalidation_rule/);

  const sidebar = readFileSync(path.join(SRC, 'views/admin/agent/AgentStrategySidebar.vue'), 'utf8');
  assert.match(sidebar, /summaryWorkbench/);
  assert.match(sidebar, /workbenchInfo/);

  const proposal = readFileSync(path.join(SRC, 'views/admin/agent/AgentProposalCard.vue'), 'utf8');
  assert.match(proposal, /item\.evidence/);
  assert.match(proposal, /item\.unified_diff/);

  const agentPage = readFileSync(path.join(SRC, 'views/admin/AgentConsolePage.vue'), 'utf8');
  assert.match(agentPage, /parseAgentDeepLinkQuery/);
  assert.match(agentPage, /consumeDeepLinkFromRoute/);

  const decisions = readFileSync(path.join(SRC, 'views/admin/DecisionsPage.vue'), 'utf8');
  assert.match(decisions, /\/api\/v1\/admin\/strategy-workbench\/trace\/cycles/);
  assert.match(decisions, /trace_cycle_detail|openCycleTrace/);
  assert.match(decisions, /route\.query\.cycle_id/);

  const ledger = readFileSync(path.join(SRC, 'components/dashboard/LedgerDrawer.vue'), 'utf8');
  assert.match(ledger, /\/api\/v1\/admin\/strategy-workbench\/trace\/positions\//);
  assert.match(ledger, /\/admin\/agent/);
  assert.match(ledger, /mfe_r/);
  assert.match(ledger, /name: 'admin-logs-decisions', query: \{ cycle_id:/);
});

test('setting review distinguishes removal, null, empty strings and literal path characters', () => {
  const before = { 'rule.limit': null, rule: { limit: 1 }, list: [] };
  const after = { rule: { limit: '1' }, list: {}, added: '' };
  const rows = wbLogic.changedSettings([{ field: 'policy', before, after }]);
  assert.deepEqual(rows.map(row => [
    row.field, wbLogic.formatSettingValue(row.before), wbLogic.formatSettingValue(row.after),
  ]), [
    ['policy["rule.limit"]', 'null', '—'],
    ['policy.rule.limit', '1', '"1"'],
    ['policy.list', '[]', '{}'],
    ['policy.added', '—', '""'],
  ]);
});

test('strategy review isolates changed rule values and removed conditions', () => {
  const before = { long: [{ op: '>', value: 5 }, { op: '<', value: 8 }], short: [] };
  const after = { short: [], long: [{ op: '>', value: 0 }] };
  assert.deepEqual(wbLogic.changedSettings([{ field: 'rules', before, after }]), [
    { field: 'rules.long[0].value', before: 5, after: 0 },
    { field: 'rules.long[1]', before: before.long[1], after: undefined },
  ]);
});

test('publish review chooses the latest matching account evaluation regardless of return order', () => {
  const older = { candidate_version_id: 'new', account_key: 'demo', cycles_evaluated: 3, last_step_at_ms: 100, virtual_return_pct: 8 };
  const newer = { ...older, last_step_at_ms: 200, virtual_return_pct: -2 };
  const foreign = { ...older, last_step_at_ms: 300, account_key: 'live' };
  const report = { ...older, arms: [foreign, older, newer] };
  assert.equal(wbLogic.shadowEvidence(report, 'new', 'demo'), newer);
  assert.equal(wbLogic.shadowEvidence(report, 'new', 'unknown'), undefined);
  assert.equal(wbLogic.shadowEvidence({ ...older, last_step_at_ms: null }, 'new', 'demo'), undefined);
});

test('publish review never attributes another candidate or empty run to the selected strategy', () => {
  const arm = { account_key: 'demo', last_step_at_ms: 100, candidate_version_id: 'new', cycles_evaluated: 4, virtual_return_pct: 0 };
  const report = { candidate_version_id: 'old', cycles_evaluated: 50, arms: [arm] };
  assert.equal(wbLogic.shadowEvidence(report, 'other', 'demo'), undefined);
  assert.equal(wbLogic.shadowEvidence(report, 'new', 'demo'), arm);
  assert.equal(wbLogic.shadowEvidence({ ...arm, cycles_evaluated: 0 }, 'new', 'demo'), undefined);
});

test('replay defaults use the last closed UTC day across server midnight', () => {
  const now = Date.parse('2026-01-01T00:30:00+08:00');
  assert.deepEqual(wbLogic.utcReplayDay(now - 86_400_000), { start: '2025-12-30', end: '2025-12-31' });
  const source = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  assert.match(source, /utcReplayDay\(Date.now\(\) - 86_400_000\)/);
  assert.doesNotMatch(source, /watch\(serverBusinessTz/);
});

test('cycle replay uses exclusive UTC bounds and rejects missing versions', () => {
  const stamp = String(Date.parse('2024-02-29T23:59:59.999Z'));
  const versions = [{ id: 'saved' }];
  assert.deepEqual(wbLogic.replayWindow('saved', stamp, versions), {
    version: 'saved', start: '2024-02-29', end: '2024-03-01',
  });
  assert.equal(wbLogic.replayWindow('gone', stamp, versions), null);
  assert.equal(wbLogic.replayWindow('saved', 'NaN', versions), null);
});

test('regime comparison aligns disjoint samples without treating missing evidence as zero', () => {
  const flat = { trades: 1, win_rate_pct: 0, net_pnl_usdt: 0 };
  const arms = ['TREND', 'RANGE'].map(key => ({ breakdown: { by_regime: { [key]: flat } } }));
  assert.deepEqual(wbLogic.regimeRows(arms), [
    { regime: 'RANGE', buckets: [undefined, flat] },
    { regime: 'TREND', buckets: [flat, undefined] },
  ]);
});

test('package update notice compares stable versions for the exact package only', () => {
  const match = { source_meta: { package_id: 'lab/one', package_version: '1.0.9' } };
  assert.deepEqual(wbLogic.packageHistory([{}, match], 'lab/one'), [match]);
  assert.deepEqual(wbLogic.packageHistory([{}, match], undefined), []);
  assert.equal(wbLogic.isNewerRelease('1.0.10', ['1.0.9']), true);
  assert.equal(wbLogic.isNewerRelease('1.0.10', ['1.0.9', '1.0.11']), false);
  assert.equal(wbLogic.isNewerRelease('1.1.0-beta', ['1.0.9']), false);
});

test('favorites keep release order within each group without changing the workbench data', () => {
  const versions = ['a', 'b', 'c', 'd'].map(id => ({ id }));
  const options = wbLogic.favoritesFirst(versions, ['d', 'missing', 'b']);
  assert.deepEqual(options.map(v => v.id), ['b', 'd', 'a', 'c']);
  assert.deepEqual(versions.map(v => v.id), ['a', 'b', 'c', 'd']);
});

test('strategy history is cleared when the same ID is inspected as a different package kind', () => {
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyPackageImportModal.vue'), 'utf8');
  assert.match(src, /strategyId = computed\(\(\) => report.value\?\.kind === 'strategy' \? report.value.package_id : undefined\)/);
  assert.match(src, /watch\(strategyId,/);
  assert.match(src, /packageHistory\(localVersions.value, strategyId.value\)/);
});

test('decision markers group nearby fills and retain timeline numbers across chart edges', () => {
  const events = [-1, 0, 10, 60, 479, 480].map(x => ({ ms: x * 90000 }));
  assert.deepEqual(wbLogic.marketMarkerGroups(events, 0), [
    { x: 0, first: 2, last: 3 },
    { x: 60, first: 4, last: 4 },
    { x: 479, first: 5, last: 5 },
  ]);
});

test('replay attribution requires both the current account and requested job', () => {
  const job = { id: 'run-a', account_scope: 'demo' };
  assert.equal(wbLogic.matchesReplay(job, 'run-a', 'demo'), true);
  assert.equal(wbLogic.matchesReplay(job, 'run-b', 'demo'), false);
  assert.equal(wbLogic.matchesReplay(job, 'run-a', 'live'), false);
  assert.equal(wbLogic.matchesReplay({ id: 'run-a' }, 'run-a', undefined), false);
});

test('activation review prefers matched runs without mixing accounts or changing history', () => {
  const job = (id, version_ids) => ({ id, account_scope: 'demo', status: 'completed', request: { version_ids } });
  const jobs = [
    job('single', ['candidate']), job('other', ['active']),
    { ...job('live', ['active', 'candidate']), account_scope: 'live' },
    { ...job('failed', ['active', 'candidate']), status: 'failed' },
    job('pair', ['candidate', 'active']),
  ];
  const ids = base => wbLogic.reviewJobs(jobs, 'demo', 'candidate', base).map(run => run.id);
  assert.deepEqual(ids('active'), ['pair', 'single']);
  assert.deepEqual(ids(null), ['single', 'pair']);
  assert.equal(jobs[0].id, 'single');
});

test('activation review rejects stale account, baseline, candidate or job responses', () => {
  const result = { account_scope: 'demo', baseline: { id: 'base' }, candidate: { id: 'next' }, replay: { job_id: 'run' } };
  const matches = data => wbLogic.reviewMatches(data, 'demo', 'base', 'next', 'run');
  assert.equal(matches(result), true);
  assert.equal(matches({ ...result, baseline: null }), false);
  assert.equal(matches({ ...result, account_scope: 'live' }), false);
  assert.equal(matches({ ...result, candidate: { id: 'other' } }), false);
  assert.equal(matches({ ...result, replay: { job_id: 'old' } }), false);
  assert.equal(wbLogic.reviewMatches({ ...result, baseline: null, replay: null }, 'demo', null, 'next', ''), true);
});

test('every review evidence gap and metric has English and Chinese labels', async () => {
  const { enAdminStrategy } = await import('../src/locales/en/admin/strategy.ts');
  const { zhAdminStrategy } = await import('../src/locales/zh/admin/strategy.ts');
  for (const locale of [enAdminStrategy, zhAdminStrategy]) {
    for (const gap of ['replay', 'shadow', 'incomplete', 'venue', 'candidate', 'baseline', 'news', 'market', 'dates', 'costs', 'windows', 'trades']) {
      assert.ok(locale.reviewGaps[gap]?.trim(), gap);
    }
    for (const metric of ['workbenchNet', 'workbenchDrawdown', 'workbenchTrades', 'workbenchFees', 'workbenchModelCost']) {
      assert.ok(locale[metric]?.trim(), metric);
    }
    assert.ok(locale.hubSignature.verified && locale.hubSignature.unsigned);
  }
});

test('activation sends the reviewed job and revision only after confirmation', async () => {
  const { stripTypeScriptTypes } = await import('node:module');
  const { runInNewContext } = await import('node:vm');
  const src = readFileSync(path.join(SRC, 'views/admin/strategy/StrategyWorkbenchTab.vue'), 'utf8');
  const code = stripTypeScriptTypes(src.slice(src.indexOf('async function activate('), src.indexOf('async function executeRollback')));
  const calls = [];
  let confirmed = false;
  const state = { value: { account_mode: 'demo', active_version: 'a', account_scope: 'test' } };
  const reviewLabId = { value: '' };
  const activate = runInNewContext(code + '\nactivate', {
    reviewLabId, props: { isSuperadmin: true }, state, selected: { value: 'b' }, chosen: { value: { id: 'b' } },
    mounted: true, perform: fn => fn(), t: key => key, ask: async () => confirmed, root: '/workbench',
    api: async (url, opts) => calls.push([url, JSON.parse(opts.body)]), load() {}, emit() {}, toast: { ok() {} },
  });
  const review = { account_scope: 'test', candidate: { id: 'b' }, baseline: { id: 'a' }, review_id: 'review', job_id: 'job', gaps: ['shadow'] };
  await activate(review);
  assert.equal(calls.length, 0);
  confirmed = true;
  await activate({ ...review, verdict: { status: 'reject' } });
  assert.equal(calls.length, 0);
  await activate(review);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/workbench/activation');
  const { idempotency_key: idemKey, ...restPayload } = calls[0][1];
  assert.ok(typeof idemKey === 'string' && idemKey.length >= 4);
  assert.deepEqual(restPayload, {
    account_scope: 'test', version_id: 'b', expected_version: 'a', review_id: 'review', job_id: 'job',
  });
  state.value.account_scope = 'other';
  await assert.rejects(activate(review), /reviewError/);
  assert.equal(calls.length, 1);
  state.value.account_scope = 'test';
  reviewLabId.value = 'lab';
  await activate(review);
  assert.equal(calls.length, 1);
  await activate({ ...review, lab_job_id: 'lab' });
  assert.equal(calls[1][1].lab_job_id, 'lab');
});

test('review drafts stay local to a matching parent and only cite its own evidence', () => {
  const version = { id: 'v', mode: 'quant_pure', name: 'EMA' };
  const state = { versions: [version], account_scope: 'a' };
  const review = { candidate: version, account_scope: 'a', gaps: ['shadow'], review_id: 'f'.repeat(64),
    replay: { arms: [{ version_id: 'base', total_trades: 99 }, { version_id: 'v', total_trades: 0 }] } };
  const draft = wbLogic.improvementDraft(review, state, 'repeat');
  assert.equal(draft.parent, 'v');
  assert.match(draft.hypothesis, /repeat.*DD=— N=0.*shadow/);
  assert.doesNotMatch(draft.hypothesis, /99/);
  assert.equal(wbLogic.improvementDraft(review, { ...state, account_scope: 'b' }, ''), null);
  assert.equal(wbLogic.improvementDraft(review, { ...state, versions: [] }, ''), null);
});

test('suite drafts keep zero weights, omit blank limits and isolate AI instructions', () => {
  const draft = wbLogic.newSuite();
  draft.weights = { S4_DONCHIAN_BREAKOUT: 0, S5_TREND_PULLBACK: '' };
  draft.position_instruction = '  review position  ';
  draft.max_spread_bps = '';
  draft.max_drift_bps = 8;
  const pure = wbLogic.suitePayload(draft, false);
  assert.deepEqual(pure.weights, { S4_DONCHIAN_BREAKOUT: 0 });
  assert.equal(pure.max_spread_bps, null);
  assert.equal(pure.max_drift_bps, 8);
  assert.equal(pure.position_instruction, '');
  assert.equal(wbLogic.suitePayload(draft, true).position_instruction, 'review position');
  assert.deepEqual(wbLogic.newSuite().weights, {});
});
