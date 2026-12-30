/**
 * AI Console (`AgentConsolePage.vue` + `agentLogic.ts` + `AgentProposalCard.vue`) contract tests.
 *
 * Run: `node --test tests/agentConsole.test.mjs`
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const ROOT = path.resolve(import.meta.dirname, '..');
const SRC = path.join(ROOT, 'src');

const logic = await import(
  pathToFileURL(path.join(SRC, 'views', 'admin', 'agent', 'agentLogic.ts')).href
);
const md = await import(
  pathToFileURL(path.join(SRC, 'utils', 'markdown.ts')).href
);

test('parseSseBuffer parses complete multi-line SSE frames and keeps trailing partial buffer', () => {
  const chunk1 = 'data: {"type":"text_delta","text":"Hel"}\r\n\r\ndata: {"type":"tool_start","id":"t1"';
  const r1 = logic.parseSseBuffer(chunk1);
  assert.equal(r1.events.length, 1);
  assert.deepEqual(r1.events[0], { type: 'text_delta', text: 'Hel' });
  assert.equal(r1.rest, 'data: {"type":"tool_start","id":"t1"');

  const r2 = logic.parseSseBuffer(r1.rest + ',"name":"get_risk_config"}\n\ndata: {"type":"done"}\n\n');
  assert.equal(r2.events.length, 2);
  assert.equal(r2.events[0].name, 'get_risk_config');
  assert.equal(r2.events[1].type, 'done');
  assert.equal(r2.rest, '');
});

test('collectRequiredPhrases & missingConfirmations enforce high-risk phrase gating per selection', () => {
  const items = [
    { id: 'i1', domain: 'risk', title: 'Update lev', required_phrase: 'CONFIRM HIGH RISK' },
    { id: 'i2', domain: 'prompt', title: 'Update prompt', required_phrase: '' },
    { id: 'i3', domain: 'risk', title: 'Reset', required_phrase: 'RESET RISK' },
  ];

  assert.deepEqual(logic.collectRequiredPhrases(items, ['i2']), []);
  assert.deepEqual(logic.collectRequiredPhrases(items, ['i1', 'i3']), ['CONFIRM HIGH RISK', 'RESET RISK']);

  assert.deepEqual(
    logic.missingConfirmations(items, ['i1', 'i2'], { 'CONFIRM HIGH RISK': 'confirm high risk' }),
    [],
  );
  assert.deepEqual(
    logic.missingConfirmations(items, ['i1', 'i3'], { 'CONFIRM HIGH RISK': 'CONFIRM HIGH RISK' }),
    ['RESET RISK'],
  );
});

test('AgentProposalCard enforces confirmation gating, superadmin guard, and CopyButton snapshot hash', () => {
  const vue = readFileSync(path.join(SRC, 'views', 'admin', 'agent', 'AgentProposalCard.vue'), 'utf8');
  assert.match(vue, /canApply/, 'Missing canApply computed guard');
  assert.match(vue, /missingConfirmations/, 'Missing phrase check integration');
  assert.match(vue, /auth\.isSuperadmin/, 'Missing superadmin UI gate');
  assert.match(vue, /<CopyButton/, 'Snapshot hash should provide CopyButton');
  assert.doesNotMatch(vue, /[\u4e00-\u9fff]+/, 'Keep zero hardcoded CJK in AgentProposalCard');
});

test('AgentConsolePage binds SSE stream, model selector, session controls, and zero hardcoded CJK', () => {
  const vue = readFileSync(path.join(SRC, 'views', 'admin', 'AgentConsolePage.vue'), 'utf8');
  assert.match(vue, /streamPost\(/, 'AgentConsolePage must use http.ts streamPost');
  assert.match(vue, /\/api\/v1\/admin\/agent\/config/, 'Missing agent config endpoint');
  assert.match(vue, /\/api\/v1\/admin\/agent\/state-summary/, 'Missing state summary endpoint');
  assert.match(vue, /\/api\/v1\/admin\/agent\/sessions/, 'Missing agent sessions endpoint');
  assert.match(vue, /stopGeneration/, 'Missing SSE abort handler');
  assert.doesNotMatch(
    vue.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '').replace(/(?<!:)\/\/[^\n]*/g, ''),
    /[\u4e00-\u9fff]+/,
    'No hardcoded CJK allowed outside comments',
  );
});

test('renderSafeMarkdown sanitizes XSS and renders GFM tables, lists and code blocks', () => {
  const malicious = '<script>alert(1)</script> [bad](javascript:alert(2)) [good](https://astraquant.top)';
  const safeHtml = md.renderSafeMarkdown(malicious);
  assert.doesNotMatch(safeHtml, /<script/i);
  assert.doesNotMatch(safeHtml, /javascript:/i);
  assert.match(safeHtml, /&lt;script&gt;/);
  assert.match(safeHtml, /href="https:\/\/astraquant\.top"/);

  const tableMd = [
    '## Funnel Summary',
    '| Metric | Value |',
    '| --- | --- |',
    '| Order Mode | **smart** |',
    '',
    '```json',
    '{"ok": true}',
    '```',
  ].join('\n');
  const rendered = md.renderSafeMarkdown(tableMd);
  assert.match(rendered, /<h3>Funnel Summary<\/h3>/);
  assert.match(rendered, /<table><thead><tr><th>Metric<\/th>/);
  assert.match(rendered, /<td><strong>smart<\/strong><\/td>/);
  assert.match(rendered, /<pre><code class="language-json">/);
});

test('parseUnifiedDiff classifies hunk, add, del and context lines', () => {
  const diff = [
    '--- a/prompt.txt',
    '+++ b/prompt.txt',
    '@@ -1,3 +1,3 @@',
    ' context',
    '-old rule',
    '+new rule',
  ].join('\n');
  const parsed = logic.parseUnifiedDiff(diff);
  assert.deepEqual(parsed.map((l) => l.kind), ['hunk', 'hunk', 'hunk', 'ctx', 'del', 'add']);
  assert.equal(parsed[4].text, '-old rule');
  assert.equal(parsed[5].text, '+new rule');
});

test('composeStagedMessage composes standalone, default-staged, and staged-plus-user-note prompts', () => {
  const labels = { refPrefix: 'Ref', notePrefix: 'Note' };
  assert.equal(logic.composeStagedMessage(null, '  check btc  ', labels), 'check btc');
  assert.equal(
    logic.composeStagedMessage({ label: 'Tune risk', prompt: 'Inspect risk limits.' }, '', labels),
    'Inspect risk limits.',
  );
  assert.equal(
    logic.composeStagedMessage(
      { label: 'Tune risk', prompt: 'Inspect risk limits.' },
      'cap leverage at 3x',
      labels,
    ),
    '[Ref: Tune risk]\nInspect risk limits.\n\nNote:\ncap leverage at 3x',
  );
});

test('AgentStrategySidebar stages into composer instead of auto-sending and has zero hardcoded CJK', () => {
  const sidebar = readFileSync(path.join(SRC, 'views', 'admin', 'agent', 'AgentStrategySidebar.vue'), 'utf8');
  assert.match(sidebar, /\(e:\s*'stage'/, 'Sidebar should emit stage rather than ask');
  assert.match(sidebar, /stageQuick\(/, 'Sidebar buttons should stage prompts via stageQuick');
  assert.doesNotMatch(sidebar, /emit\('ask'/, 'Sidebar must not auto-send via ask emit');
  assert.doesNotMatch(
    sidebar.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '').replace(/(?<!:)\/\/[^\n]*/g, ''),
    /[\u4e00-\u9fff]+/,
    'No hardcoded CJK allowed outside comments in AgentStrategySidebar.vue',
  );

  const page = readFileSync(path.join(SRC, 'views', 'admin', 'AgentConsolePage.vue'), 'utf8');
  assert.match(page, /@stage="stagePrompt"/, 'AgentConsolePage must wire @stage to stagePrompt');
  assert.match(page, /ag-staged-bar/, 'AgentConsolePage must render staged composer bar');
});

test('v1.0.6 Agent logic helpers: slash commands, editable proposals, and usage formatting', () => {
  const hits = logic.matchSlashCommands('/sig');
  assert.equal(hits.length, 1);
  assert.equal(hits[0].command, '/signals');
  assert.equal(logic.matchSlashCommands('hello /sig').length, 0);

  assert.equal(logic.isProposalItemEditable({ id: '1', domain: 'risk', action: 'update', title: 'R' }), true);
  assert.equal(logic.isProposalItemEditable({ id: '2', domain: 'risk', action: 'reset', title: 'R' }), false);
  assert.equal(logic.isProposalItemEditable({ id: '3', domain: 'prompt', action: 'edit_module', title: 'P' }), false);

  const fields = logic.extractEditableFields({
    id: '1',
    domain: 'risk',
    action: 'update',
    title: 'Cap',
    payload: { values: { ASTRA_MAX_LEVERAGE: 4 } },
    diff: [{ field: 'ASTRA_MAX_LEVERAGE', label: 'Max Leverage', before: '5x', after: '4x' }],
  });
  assert.equal(fields.length, 1);
  assert.equal(fields[0].kind, 'number');
  assert.equal(fields[0].value, 4);

  assert.equal(logic.formatUsageSummary({ prompt_tokens: 120, completion_tokens: 80 }), '200 tok');
  assert.equal(logic.formatUsageSummary({}), '');
});

test('v1.0.6 Agent workbench components exist with zero hardcoded CJK', () => {
  for (const rel of [
    'views/admin/agent/AgentRichCard.vue',
    'views/admin/agent/AgentPreferencesModal.vue',
    'views/admin/agent/AgentSlashMenu.vue',
    'views/admin/agent/AgentSessionDrawer.vue',
  ]) {
    const src = readFileSync(path.join(SRC, rel), 'utf8');
    assert.doesNotMatch(
      src.replace(/<!--[\s\S]*?-->/g, '').replace(/\/\*[\s\S]*?\*\//g, '').replace(/(?<!:)\/\/[^\n]*/g, ''),
      /[\u4e00-\u9fff]+/,
      `No hardcoded CJK allowed in ${rel}`,
    );
  }
  const page = readFileSync(path.join(SRC, 'views', 'admin', 'AgentConsolePage.vue'), 'utf8');
  assert.match(page, /streamGet\(/, 'AgentConsolePage must reconnect via streamGet');
  assert.match(page, /AgentRichCard/, 'AgentConsolePage must render AgentRichCard');
  assert.match(page, /AgentSlashMenu/, 'AgentConsolePage must render AgentSlashMenu');
  assert.match(page, /AgentPreferencesModal/, 'AgentConsolePage must render AgentPreferencesModal');
});

test('Agent toolbar waits for its layout target when opening the route directly', () => {
  const source = readFileSync(new URL('../src/views/admin/AgentConsolePage.vue', import.meta.url), 'utf8');
  const layout = readFileSync(new URL('../src/layouts/AdminLayout.vue', import.meta.url), 'utf8');
  assert.match(source, /<Teleport\b[^>]*\bdefer\b[^>]*to="#agent-toolbar"/);
  assert.match(layout, /<div\b[^>]*id="agent-toolbar"/);
});

test('Agent title has no quick actions and session creation stays in the drawer', () => {
  const page = readFileSync(path.join(SRC, 'views/admin/AgentConsolePage.vue'), 'utf8');
  const toolbar = page.match(/<Teleport[^>]*to="#agent-toolbar"[^>]*>([\s\S]*?)<\/Teleport>/);
  assert.ok(toolbar);
  assert.doesNotMatch(toolbar[1], /<button|@click/);
  assert.match(page, /<AgentSessionDrawer[^>]*@create="createSession"/);
});

test('execution cards distinguish receipts, observed values and unselected items', () => {
  const proposal = {
    execution: { steps: [{ item_id: 'a' }, { item_id: 'b' }, { item_id: 'c' }] },
    applied_result: {
      needs_reconciliation: true,
      results: [{ item_id: 'a', ok: true, verification: 'verified' }],
    },
  };
  assert.equal(logic.proposalStepLabel(proposal, 'a'), 'stepVerified');
  assert.equal(logic.proposalStepLabel(proposal, 'b'), 'reviewPending');
  assert.equal(logic.proposalStepLabel(proposal, 'd'), 'stepNotSelected');
  proposal.applied_result.needs_reconciliation = false;
  proposal.applied_result.results.push({ item_id: 'b', ok: false, verification: 'matched' });
  assert.equal(logic.proposalStepLabel(proposal, 'b'), 'stepMatched');
  assert.equal(logic.proposalStepLabel(proposal, 'c'), 'stepNotStarted');
  assert.equal(logic.proposalStepLabel({ applied_result: {} }, 'a'), null);
});

test('exit evidence stages only a valid position reference for an explicit follow-up', () => {
  assert.equal(logic.replayableUid('pos_937c9f0b'), true);
  for (const uid of [null, '', 'a'.repeat(129), 'pos_1\nrun', '../config', 123]) {
    assert.equal(logic.replayableUid(uid), false);
  }
  const card = readFileSync(path.join(SRC, 'views/admin/agent/AgentRichCard.vue'), 'utf8');
  assert.match(card, /emit\('stage'/);
  assert.doesNotMatch(card, /fetch\(|\/api\//);
});

test('source receipt binds executor, task, exact patch and all check outcomes', async () => {
  const { verifySourceReceipt } = await import('../src/views/admin/agent/sourceReceipt.ts');
  const { createHash, generateKeyPairSync, sign } = await import('node:crypto');
  const pair = generateKeyPairSync('ed25519');
  const key = Buffer.from(pair.publicKey.export({ format: 'jwk' }).x, 'base64url').toString('hex');
  const digest = text => createHash('sha256').update(text).digest('hex');
  const card = { kind: 'source_patch', revision: 'a'.repeat(40), files: { 'frontend/src/demo.ts': 'abc' }, patch: '+demo', status: 'draft' };
  const report = {
    format: 'astra-checks-v1', deployed: false, files: Object.keys(card.files), revision: card.revision,
    task_sha256: digest(JSON.stringify(card, null, 2)), patch_sha256: digest(card.patch),
    checks: [{ command: ['node', '--test'], folder: 'frontend', elapsed_ms: 23, exit_code: 0 }],
    status: 'checks_passed',
  };
  function signed(data) {
    const payload = JSON.stringify(data);
    return JSON.stringify({ payload, signature: sign(null, Buffer.from(payload), pair.privateKey).toString('hex') });
  }
  const receipt = signed(report);
  assert.equal((await verifySourceReceipt(card, key, receipt)).status, 'checks_passed');
  await assert.rejects(verifySourceReceipt(card, '', receipt));
  await assert.rejects(verifySourceReceipt(card, '00'.repeat(32), receipt));
  await assert.rejects(verifySourceReceipt({ ...card, patch: '+changed' }, key, receipt));
  await assert.rejects(verifySourceReceipt({ ...card, summary: 'different task' }, key, receipt));
  await assert.rejects(verifySourceReceipt(card, key, receipt.replace('node', 'other')));
  for (const changed of [{ checks: [] }, { deployed: true }, { patch_sha256: digest('other') }, { revision: 'other' }]) {
    await assert.rejects(verifySourceReceipt(card, key, signed({ ...report, ...changed })));
  }
  report.checks[0].exit_code = 124;
  await assert.rejects(verifySourceReceipt(card, key, signed(report)));
  report.status = 'checks_failed';
  assert.equal((await verifySourceReceipt(card, key, signed(report))).status, 'checks_failed');
});

test('patrol action links sanitize external paths and sidebar stages findings with recurrence tags', () => {
  assert.equal(logic.safeAdminPath('/admin/system/incidents'), '/admin/system/incidents');
  assert.equal(logic.safeAdminPath('/admin/logs/trades'), '/admin/logs/trades');
  for (const bad of [undefined, '', 'https://evil.example', '//evil.example/admin', 'javascript:alert(1)', '/admin/../secret']) {
    assert.equal(logic.safeAdminPath(bad), '/admin/system/health');
  }
  const sidebar = readFileSync(path.join(SRC, 'views/admin/agent/AgentStrategySidebar.vue'), 'utf8');
  assert.match(sidebar, /topPatrolFindings/);
  assert.match(sidebar, /stagePatrolFinding/);
  assert.match(sidebar, /safeAdminPath\(item\.action_path\)/);
  assert.match(sidebar, /patrolRecurringTag/);
});
