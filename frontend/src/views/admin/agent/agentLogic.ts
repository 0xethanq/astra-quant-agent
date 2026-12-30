/**
 * Pure logic helpers for AI Console (`AgentConsolePage.vue` & `AgentProposalCard.vue`).
 * Zero Vue / DOM dependencies so Node tests can import and verify directly.
 */

export interface AgentProposalKvDiff {
  field: string;
  label?: string;
  before: any;
  after: any;
}

export interface AgentProposalPrecheck {
  kind?: 'risk_audit' | 'strategy_activation' | string;
  status?: 'pass' | 'warn' | 'block_advised' | string;
  before_issues?: number;
  after_issues?: number;
  new_issues?: { code?: string; severity?: string; title?: string; detail?: string }[];
  resolved_issues?: string[];
  high_risk_count?: number;
  gate_passed?: boolean;
  summary?: string;
  review_verdict?: string;
  review_gaps?: string[];
  ai_lab?: { job_id: string; net_ai_value_usdt: string; actual_llm_cost_usd: string } | null;
  handoff_preview?: {
    position_handoff: string;
    open_positions_count: number | null;
    unprotected_positions_count: number | null;
    unknown_protection_count?: number | null;
    behavior_summary: string;
    rollback_target: string;
    rollback_guidance: string;
  } | null;
}

export interface AgentProposalValidationEvidence {
  job_id?: string;
  data_from?: string;
  data_until_exclusive?: string;
  total_trades?: number;
  total_return_pct?: number;
  max_drawdown_pct?: number;
  dsr?: number | null;
  weekly_ci95_low_pct?: number | null;
  weekly_ci95_high_pct?: number | null;
  turnover_ratio?: number | null;
  gate_passed?: boolean | null;
  gate_warnings?: string[];
}

export interface AgentPatrolRecurrence {
  consecutive_runs: number;
  recent_runs: number;
  status: 'new' | 'recurring' | 'reappeared' | string;
}

export interface AgentPatrolFinding {
  issue_key?: string;
  severity: string;
  category: string;
  title: string;
  detail: string;
  evidence?: string;
  impact?: string;
  recommendation?: string;
  verification?: string;
  action_path?: string;
  recurrence?: AgentPatrolRecurrence;
}

export interface AgentPatrolIssueTracker {
  active_count: number;
  recurring_count: number;
  recurring_keys: string[];
  resolved_since_last: string[];
  consecutive_max: number;
}

export interface AgentPatrolReport {
  enabled?: boolean;
  read_only?: boolean;
  generated_at?: number;
  generated_at_bj?: string;
  status?: 'healthy' | 'warning' | 'critical' | string;
  health_score?: number;
  findings_count?: number;
  findings?: AgentPatrolFinding[];
  issue_tracker?: AgentPatrolIssueTracker;
  digest_md?: string;
}

export function safeAdminPath(raw: string | undefined): string {
  if (typeof raw === 'string' && /^\/admin\/[A-Za-z0-9/_-]+$/.test(raw)) return raw;
  return '/admin/system/health';
}

export interface AgentProposalItem {
  approval?: { expires: number };
  id: string;
  domain: string;
  action?: string;
  title: string;
  reason?: string;
  evidence?: string;
  validation_evidence?: AgentProposalValidationEvidence | null;
  precheck?: AgentProposalPrecheck | null;
  diff_type?: 'kv' | 'text' | string;
  diff?: AgentProposalKvDiff[] | string;
  unified_diff?: string[];
  warnings?: string[];
  high_risk?: boolean;
  required_phrase?: string;
  required_phrase_reason?: string;
  payload?: Record<string, any>;
}

export interface AgentProposalApplyResultItem {
  verification?: 'verified' | 'receipt' | 'unknown' | 'matched' | 'not_started';
  settings?: { before: Record<string, string>; after: Record<string, string> };
  item_id: string;
  title?: string;
  ok: boolean;
  detail?: string;
  error?: string;
}

export interface AgentProposal {
  execution?: {
    approved_at?: string;
    steps?: { item_id: string; operation: string; reversible: boolean }[];
  };
  id: string;
  session_id: string;
  title?: string;
  summary?: string;
  status: 'pending' | 'applied' | 'partially_applied' | 'failed' | 'rejected' | string;
  snapshot_hash?: string | null;
  items: AgentProposalItem[];
  applied_result?: {
    results?: AgentProposalApplyResultItem[];
    needs_reconciliation?: boolean;
    reconciled?: boolean;
    applied_count?: number;
    failed_count?: number;
    rejected_reason?: string;
    rolled_back?: boolean;
    rolled_back_at?: string;
    rolled_back_by?: string;
    rollback_details?: string[];
  } | null;
  rolled_back?: boolean;
  created_at?: string;
  applied_at?: string | null;
  applied_by?: string | null;
}

/** Only recorded receipts establish execution. Current values alone do not. */
export function proposalStepLabel(proposal: AgentProposal, itemId: string) {
  const row = proposal.applied_result?.results?.find((r) => r.item_id === itemId);
  if (row?.verification) return ({
    verified: 'stepVerified', receipt: 'stepReceipt', matched: 'stepMatched',
    unknown: 'stepUnknown', not_started: 'stepNotStarted',
  } as const)[row.verification];
  if (row || !proposal.execution?.steps?.length) return null;
  if (!proposal.execution.steps.some((step) => step.item_id === itemId)) return 'stepNotSelected';
  return proposal.applied_result?.needs_reconciliation ? 'reviewPending' : 'stepNotStarted';
}

export interface AgentToolTrace {
  id: string;
  name: string;
  arguments?: Record<string, any>;
  status?: 'running' | 'ok' | 'error' | string;
  summary?: string;
  duration_ms?: number;
  result_preview?: string;
}

export interface AgentInsightItem {
  id: string;
  severity: 'critical' | 'warning' | 'info' | string;
  category: string;
  title: string;
  detail: string;
  metric?: string;
  suggested_prompt: string;
}

export interface AgentInsightsPayload {
  health_score: number;
  critical_count: number;
  warning_count: number;
  insights: AgentInsightItem[];
  funnel_snapshot?: {
    cycles_analyzed?: number;
    opened_signals?: number;
    total_slots?: number;
    omitted_rate_pct?: number;
    hours_since_last_trade?: number | null;
  };
  generated_at?: string;
}

export interface AgentInspectorPayload {
  overview: Record<string, any>;
  risk: Record<string, any>;
  prompt: Record<string, any>;
  council: Record<string, any>;
  snapshots: Record<string, any>;
  workbench?: Record<string, any>;
}

export interface UnifiedDiffLine {
  kind: 'add' | 'del' | 'hunk' | 'ctx';
  text: string;
}

export const DIFF_LINE_CLASS: Record<UnifiedDiffLine['kind'], string> = {
  add: 'diff-line--add',
  del: 'diff-line--del',
  hunk: 'diff-line--hunk',
  ctx: 'diff-line--ctx',
};

export const INSIGHT_CARD_CLASS: Record<string, string> = {
  critical: 'insight-card--critical',
  warning: 'insight-card--warning',
  info: 'insight-card--info',
};

/**
 * Classify unified diff text lines into typed syntax tokens for UI rendering.
 */
export function parseUnifiedDiff(diffText: string): UnifiedDiffLine[] {
  const lines = String(diffText || '').replace(/\r\n/g, '\n').split('\n');
  return lines.map((line) => {
    if (line.startsWith('@@') || line.startsWith('---') || line.startsWith('+++')) {
      return { kind: 'hunk', text: line };
    }
    if (line.startsWith('+')) {
      return { kind: 'add', text: line };
    }
    if (line.startsWith('-')) {
      return { kind: 'del', text: line };
    }
    return { kind: 'ctx', text: line };
  });
}

export function replayableUid(uid: unknown): uid is string {
  return typeof uid === 'string' && /^[a-zA-Z0-9_.:-]{1,128}$/.test(uid);
}

export interface AgentRichCardPayload {
  kind: 'account_positions' | 'strategy_health_funnel' | 'backtest_comparison' | 'shared_signal_hub' | string;
  [key: string]: any;
}

export interface AgentPreferenceItem {
  id: string;
  content: string;
  category: 'general' | 'style' | 'risk_focus' | 'reporting' | string;
  created_by: string;
  updated_by: string;
  created_at: string;
  updated_at: string;
  active: boolean;
}

export interface AgentModelMeta {
  mode?: string;
  budget_used?: number;
  token_budget?: number;
  model?: string;
  reasoning_effort?: string;
  duration_ms?: number;
  fallback_from?: string;
  fallback_to?: string;
  stopped?: boolean;
  kind?: string;
  receipt_event?: string;
  proposal_id?: string;
  actor?: string;
}

export interface AgentMessageItem {
  id: string | number;
  role: 'user' | 'assistant';
  content: string;
  reasoning?: string;
  tool_calls?: AgentToolTrace[];
  proposal_ids?: string[];
  cards?: AgentRichCardPayload[];
  followups?: string[];
  usage?: Record<string, any>;
  model_meta?: AgentModelMeta;
  created_at?: string;
}

export interface AgentSlashCommand {
  command: string;
  labelKey: string;
  descKey: string;
  promptKey: string;
}

export const SLASH_COMMANDS: AgentSlashCommand[] = [
  { command: '/diagnose', labelKey: 'admin.agent.slashDiagnoseLabel', descKey: 'admin.agent.slashDiagnoseDesc', promptKey: 'admin.agent.slashDiagnosePrompt' },
  { command: '/funnel', labelKey: 'admin.agent.slashFunnelLabel', descKey: 'admin.agent.slashFunnelDesc', promptKey: 'admin.agent.slashFunnelPrompt' },
  { command: '/risk', labelKey: 'admin.agent.slashRiskLabel', descKey: 'admin.agent.slashRiskDesc', promptKey: 'admin.agent.slashRiskPrompt' },
  { command: '/positions', labelKey: 'admin.agent.slashPositionsLabel', descKey: 'admin.agent.slashPositionsDesc', promptKey: 'admin.agent.slashPositionsPrompt' },
  { command: '/signals', labelKey: 'admin.agent.slashSignalsLabel', descKey: 'admin.agent.slashSignalsDesc', promptKey: 'admin.agent.slashSignalsPrompt' },
  { command: '/patrol', labelKey: 'admin.agent.slashPatrolLabel', descKey: 'admin.agent.slashPatrolDesc', promptKey: 'admin.agent.slashPatrolPrompt' },
  { command: '/whatif', labelKey: 'admin.agent.slashWhatifLabel', descKey: 'admin.agent.slashWhatifDesc', promptKey: 'admin.agent.slashWhatifPrompt' },
];

export interface EditableProposalField {
  key: string;
  label: string;
  kind: 'number' | 'boolean' | 'select';
  value: any;
  options?: string[];
}

const EDITABLE_DOMAINS = new Set([
  'risk',
  'order_mode',
  'council',
  'trading_session',
  'llm',
  'evolution',
  'shared_signal',
]);

export function isProposalItemEditable(item: AgentProposalItem): boolean {
  const domain = String(item?.domain || '');
  const action = String(item?.action || 'update');
  if (domain === 'risk' && action !== 'update') return false;
  return EDITABLE_DOMAINS.has(domain);
}

export function extractEditableFields(item: AgentProposalItem): EditableProposalField[] {
  if (!isProposalItemEditable(item)) return [];
  const p = item.payload || {};
  const domain = String(item.domain || '');
  const fields: EditableProposalField[] = [];

  if (domain === 'risk' && p.values && typeof p.values === 'object') {
    const labelMap: Record<string, string> = {};
    if (Array.isArray(item.diff)) {
      for (const row of item.diff) {
        if (row?.field) labelMap[String(row.field)] = String(row.label || row.field);
      }
    }
    for (const [k, v] of Object.entries(p.values)) {
      if (typeof v === 'boolean') {
        fields.push({ key: k, label: labelMap[k] || k, kind: 'boolean', value: v });
      } else if (typeof v === 'number' || (typeof v === 'string' && v.trim() !== '' && !Number.isNaN(Number(v)))) {
        fields.push({ key: k, label: labelMap[k] || k, kind: 'number', value: Number(v) });
      }
    }
    return fields;
  }

  if (domain === 'order_mode') {
    fields.push({ key: 'order_mode', label: 'ASTRA_ORDER_MODE', kind: 'select', value: p.order_mode || 'smart', options: ['limit', 'market', 'smart'] });
    return fields;
  }

  if (domain === 'shared_signal') {
    if ('paused' in p) fields.push({ key: 'paused', label: 'paused', kind: 'boolean', value: Boolean(p.paused) });
    if ('fallback_override' in p) {
      fields.push({ key: 'fallback_override', label: 'fallback_override', kind: 'select', value: String(p.fallback_override ?? ''), options: ['', 'skip', 'local'] });
    }
    return fields;
  }

  if (domain === 'council') {
    if (p.enabled !== undefined) fields.push({ key: 'enabled', label: 'enabled', kind: 'boolean', value: Boolean(p.enabled) });
    if (p.consensus_mode) fields.push({ key: 'consensus_mode', label: 'consensus_mode', kind: 'select', value: String(p.consensus_mode), options: ['standard', 'cross_examination', 'debate'] });
    if (p.timeout_seconds !== undefined) fields.push({ key: 'timeout_seconds', label: 'timeout_seconds', kind: 'number', value: Number(p.timeout_seconds) });
    return fields;
  }

  if (domain === 'trading_session') {
    if (p.enabled !== undefined) fields.push({ key: 'enabled', label: 'enabled', kind: 'boolean', value: Boolean(p.enabled) });
    if (p.mode_outside) fields.push({ key: 'mode_outside', label: 'mode_outside', kind: 'select', value: String(p.mode_outside), options: ['manage_only', 'off'] });
    return fields;
  }

  if (domain === 'llm') {
    if (p.reasoning_effort) fields.push({ key: 'reasoning_effort', label: 'reasoning_effort', kind: 'select', value: String(p.reasoning_effort), options: ['none', 'minimal', 'low', 'medium', 'high'] });
    if (p.thinking_timeout !== undefined) fields.push({ key: 'thinking_timeout', label: 'thinking_timeout', kind: 'number', value: Number(p.thinking_timeout) });
    if (p.request_attempts !== undefined) fields.push({ key: 'request_attempts', label: 'request_attempts', kind: 'number', value: Number(p.request_attempts) });
    return fields;
  }

  if (domain === 'evolution') {
    if (p.reasoning_effort) fields.push({ key: 'reasoning_effort', label: 'reasoning_effort', kind: 'select', value: String(p.reasoning_effort), options: ['low', 'medium', 'high', 'max'] });
    if (p.thinking_timeout !== undefined) fields.push({ key: 'thinking_timeout', label: 'thinking_timeout', kind: 'number', value: Number(p.thinking_timeout) });
    if (p.analysis_depth) fields.push({ key: 'analysis_depth', label: 'analysis_depth', kind: 'select', value: String(p.analysis_depth), options: ['standard', 'deep'] });
    return fields;
  }

  return fields;
}

export function formatUsageSummary(usage?: Record<string, any> | null): string {
  if (!usage || typeof usage !== 'object') return '';
  const total = usage.total_tokens ?? (
    (Number(usage.prompt_tokens || usage.input_tokens || 0))
    + (Number(usage.completion_tokens || usage.output_tokens || 0))
  );
  if (!total || !Number.isFinite(Number(total))) return '';
  return `${Math.round(Number(total))} tok`;
}

export function matchSlashCommands(draft: string): AgentSlashCommand[] {
  const trimmed = String(draft || '');
  if (!trimmed.startsWith('/')) return [];
  const token = trimmed.split(/\s+/)[0].toLowerCase();
  if (trimmed.includes(' ')) return [];
  return SLASH_COMMANDS.filter((c) => c.command.startsWith(token));
}

export const STARTER_PROMPTS = [
  { key: 'admin.agent.starterDiagnose', id: 'diagnose' },
  { key: 'admin.agent.starterRiskTighten', id: 'risk_tighten' },
  { key: 'admin.agent.starterPromptReview', id: 'prompt_review' },
  { key: 'admin.agent.starterCouncilReview', id: 'council_review' },
  { key: 'admin.agent.starterDryRun', id: 'dry_run' },
] as const;

export function itemIdOf(item: AgentProposalItem): string {
  return String(item.id || '');
}

/**
 * Collect unique required confirmation phrases across selected proposal items.
 */
export function collectRequiredPhrases(
  items: AgentProposalItem[],
  selectedIds: string[],
): string[] {
  const chosen = new Set(selectedIds);
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of items || []) {
    if (!chosen.has(itemIdOf(item))) continue;
    const phrase = String(item.required_phrase || '').trim();
    if (phrase && !seen.has(phrase)) {
      seen.add(phrase);
      out.push(phrase);
    }
  }
  return out;
}

/**
 * Return any required confirmation phrases not yet matched verbatim (case-insensitive / trimmed).
 */
export function missingConfirmations(
  items: AgentProposalItem[],
  selectedIds: string[],
  inputs: Record<string, string>,
): string[] {
  const required = collectRequiredPhrases(items, selectedIds);
  const missing: string[] = [];
  for (const phrase of required) {
    const typed = String(inputs?.[phrase] || '').trim().toUpperCase();
    if (typed !== phrase.toUpperCase()) {
      missing.push(phrase);
    }
  }
  return missing;
}

/**
 * Parse a complete or partial SSE text buffer into `{ events, rest }`.
 */
export function parseSseBuffer(rawBuffer: string): {
  events: Array<Record<string, any>>;
  rest: string;
} {
  const normalized = String(rawBuffer || '').replace(/\r\n/g, '\n');
  const events: Array<Record<string, any>> = [];
  let cursor = 0;

  while (true) {
    const idx = normalized.indexOf('\n\n', cursor);
    if (idx === -1) break;
    const frame = normalized.slice(cursor, idx);
    cursor = idx + 2;
    const dataLines: string[] = [];
    for (const line of frame.split('\n')) {
      if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    const payload = dataLines.join('\n').trim();
    if (!payload) continue;
    try {
      events.push(JSON.parse(payload));
    } catch {
      /* ignore malformed JSON frame */
    }
  }

  return { events, rest: normalized.slice(cursor) };
}

export function formatDiffValue(value: any): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export interface StagedPromptContext {
  label: string;
  prompt: string;
}

/**
 * Compose the final prompt sent to the Agent from an optional staged sidebar topic
 * and the user's own preference note typed in the composer.
 */
export function composeStagedMessage(
  staged: StagedPromptContext | null,
  userNote: string,
  labels: { refPrefix: string; notePrefix: string },
): string {
  const note = String(userNote || '').trim();
  if (!staged) return note;
  const base = String(staged.prompt || '').trim();
  if (!note) return base;
  return `[${labels.refPrefix}: ${staged.label}]\n${base}\n\n${labels.notePrefix}:\n${note}`;
}

export interface AgentDeepLinkLabels {
  defaultLabel: string;
  cycleLabel: (id: string) => string;
  cyclePrompt: (id: string) => string;
  positionLabel: (uid: string) => string;
  positionPrompt: (uid: string) => string;
  versionLabel: (id: string) => string;
  versionPrompt: (id: string) => string;
}

function firstQueryValue(v: unknown): string {
  if (Array.isArray(v)) return String(v[0] ?? '').trim();
  if (v === null || v === undefined) return '';
  return String(v).trim();
}

/**
 * Parse route query parameters into a staged prompt context for the Agent composer.
 */
export function parseAgentDeepLinkQuery(
  query: Record<string, unknown> | null | undefined,
  labels: AgentDeepLinkLabels,
): StagedPromptContext | null {
  if (!query || typeof query !== 'object') return null;
  const prompt = firstQueryValue(query.prompt);
  const label = firstQueryValue(query.label);
  if (prompt) {
    return { label: label || labels.defaultLabel, prompt };
  }
  const cycleId = firstQueryValue(query.cycle_id);
  if (cycleId) {
    return { label: label || labels.cycleLabel(cycleId), prompt: labels.cyclePrompt(cycleId) };
  }
  const positionUid = firstQueryValue(query.position_uid);
  if (positionUid) {
    return { label: label || labels.positionLabel(positionUid), prompt: labels.positionPrompt(positionUid) };
  }
  const versionId = firstQueryValue(query.version_id);
  if (versionId) {
    return { label: label || labels.versionLabel(versionId), prompt: labels.versionPrompt(versionId) };
  }
  return null;
}
