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

export interface AgentPatrolReport {
  enabled?: boolean;
  read_only?: boolean;
  generated_at?: number;
  generated_at_bj?: string;
  status?: 'healthy' | 'warning' | 'critical' | string;
  health_score?: number;
  findings_count?: number;
  findings?: { severity: string; category: string; title: string; detail: string }[];
  digest_md?: string;
}

export interface AgentProposalItem {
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
  item_id: string;
  title?: string;
  ok: boolean;
  detail?: string;
  error?: string;
}

export interface AgentProposal {
  id: string;
  session_id: string;
  title?: string;
  summary?: string;
  status: 'pending' | 'applied' | 'partially_applied' | 'failed' | 'rejected' | string;
  snapshot_hash?: string | null;
  items: AgentProposalItem[];
  applied_result?: {
    results?: AgentProposalApplyResultItem[];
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

export interface AgentMessageItem {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  reasoning?: string;
  tool_calls?: AgentToolTrace[];
  proposal_ids?: string[];
  created_at?: string;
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
