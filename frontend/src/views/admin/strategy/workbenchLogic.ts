/**
 * Pure TypeScript helpers & contracts for the LLM Strategy Workbench (`StrategyWorkbenchTab.vue`).
 * Zero Vue / DOM dependencies so Node tests can import and verify directly.
 */

export type StrategyMode =
  | 'candidate_portfolio_v3'
  | 'quant_pure'
  | 'llm_portfolio_v2'
  | 'llm'
  | 'hybrid'
  | 'quant';

export interface StrategyVersion {
  id: string;
  name: string;
  mode: StrategyMode;
  schema_version?: 'legacy' | 'llm_portfolio_v2' | 'candidate_portfolio_v3' | 'quant_pure';
  veto_mode?: 'llm_veto' | 'council_veto' | 'deterministic' | 'llm';
  include_range_repricing?: boolean;
  allow_experimental_playbooks?: boolean;
  dynamic_weight_enabled?: boolean;
  council_enabled?: boolean;
  cadence_minutes: number;
  exit_policy: 'chandelier' | 'managed';
  entry_policy?: 'original' | 'trend_guard_v1';
  counter_4h_policy?: 'llm_decides' | 'strict_4h';
  parent_version_id?: string | null;
  hypothesis?: string | null;
  risk_overrides?: Record<string, number> | null;
  risk_snapshot?: Record<string, number> | null;
  prompt_profile_id?: string | null;
  model_mode?: 'follow_active' | 'pinned';
  model_binding?: { model?: string; provider_id?: string; api_format?: string };
  rules?: {
    long: { feature: string; op: '>' | '>=' | '<' | '<='; value: string | number }[];
    short: { feature: string; op: '>' | '>=' | '<' | '<='; value: string | number }[];
    stop_atr: number;
    trail_atr: number;
  } | null;
  source_meta?: {
    origin?: string;
    package_id?: string;
    package_version?: string;
    author?: string;
    author_name?: string;
    canonical_sha256?: string;
    imported_at?: string;
    signature_status?: 'unsigned' | 'verified';
  } | null;
  read_only_benchmark?: boolean;
  created_at?: string;
}

export function favoritesFirst(versions: StrategyVersion[], ids: string[]) {
  const favorites = new Set(ids);
  return [...versions].sort((a, b) => Number(favorites.has(b.id)) - Number(favorites.has(a.id)));
}

export function packageHistory(versions: StrategyVersion[], packageId?: string) {
  if (!packageId) return [];
  return versions.filter(v => v.source_meta?.package_id === packageId);
}

export function isNewerRelease(candidate: string, installed: string[]) {
  const stable = /^\d+\.\d+\.\d+$/;
  if (!installed.length || !stable.test(candidate) || !installed.every(v => stable.test(v))) return false;
  const parts = candidate.split('.').map(BigInt);
  return installed.every(version => {
    const base = version.split('.').map(BigInt);
    const index = parts.findIndex((value, i) => value !== base[i]);
    return index >= 0 && parts[index] > base[index];
  });
}

export interface StrategyModelStatus {
  status: 'ok' | 'follow_active' | 'fallback_active' | 'unavailable' | 'deterministic' | 'none' | string;
  model_mode?: string | null;
  bound_model?: string | null;
  effective_model?: string | null;
}

export interface ActivationHistoryEntry {
  review?: RecordedReview;
  from_version: string | null;
  to_version: string | null;
  at: string;
  actor?: string;
  reason?: string;
  action?: 'activate' | 'rollback' | string;
}

export interface VersionDetail extends StrategyVersion {
  prompt_override: string;
  prompt_snapshot_summary?: {
    id: string;
    name: string;
    trading_system_chars: number;
    trading_system_sha256: string;
  };
}

export interface VersionDiffPayload {
  base_version_id: string;
  target_version_id: string;
  field_diffs: { field: string; before: unknown; after: unknown }[];
  risk_diffs: { key: string; before: unknown; after: unknown }[];
  prompt_diff: string[];
  summary: {
    field_changes: number;
    risk_changes: number;
    prompt_diff_lines: number;
  };
}

export function formatSettingValue(value: unknown): string {
  return value === undefined ? '—' : JSON.stringify(value);
}

// Compare JSON objects by key and ordered rules by index. Keep empty containers
// visible so clearing a rule list cannot disappear from the review.
export function changedSettings(rows: VersionDiffPayload['field_diffs']): VersionDiffPayload['field_diffs'] {
  const changes: VersionDiffPayload['field_diffs'] = [];
  function visit(field: string, before: unknown, after: unknown) {
    if (before === after) return;
    if (before && after && typeof before === 'object' && typeof after === 'object'
        && Array.isArray(before) === Array.isArray(after)) {
      const keys = new Set([...Object.keys(before), ...Object.keys(after)]);
      for (const key of keys) {
        const suffix = Array.isArray(before) ? `[${key}]`
          : /^[a-zA-Z_$][a-zA-Z0-9_$]*$/.test(key) ? `.${key}` : `[${JSON.stringify(key)}]`;
        const path = field + suffix;
        visit(path, Object.hasOwn(before, key) ? Reflect.get(before, key) : undefined,
          Object.hasOwn(after, key) ? Reflect.get(after, key) : undefined);
      }
      return;
    }
    changes.push({ field, before, after });
  }
  for (const row of rows) visit(row.field, row.before, row.after);
  return changes;
}

export function utcReplayDay(ms: number) {
  return {
    start: new Date(ms).toISOString().slice(0, 10),
    end: new Date(ms + 86_400_000).toISOString().slice(0, 10),
  };
}

export function replayWindow(version: unknown, timestamp: unknown, versions: StrategyVersion[]) {
  if (typeof version !== 'string' || !versions.some(v => v.id === version)) return null;
  if (typeof timestamp !== 'string' || !/^\d{13}$/.test(timestamp)) return null;
  return { version, ...utcReplayDay(Number(timestamp)) };
}

export type ReplayNewsMode = 'off' | 'context' | 'compare';

export function replayArmKey(arm: { version_id: string; news_events_enabled?: boolean }, index = 0): string {
  return `${arm.version_id}:${arm.news_events_enabled === true}:${index}`;
}

export interface ReplayArm {
  version_id: string;
  name: string;
  mode?: StrategyMode;
  schema_version?: string;
  model: string | null;
  news_events_enabled?: boolean;
  metrics: {
    sharpe_ratio?: number;
    profit_factor?: number;
    payoff_ratio?: string | null;
    funding_symbols_supplied?: number;
    losing_trades?: number;
    funding_usdt?: number;
    total_trades: number;
    total_return_pct: number;
    max_drawdown_pct: number;
    fees_usdt: number;
    equity_curve?: unknown[];
  };
  decisions: Record<string, number>;
  action_counts?: Record<string, number>;
  token_usage?: Record<string, number>;
  rolling_validation?: { test_start: string; train_pct: string; test_pct: string }[];
  breakdown?: { by_regime?: Record<string, ReplayDimensionalBucket> };
}

export function regimeRows(arms: ReplayArm[]) {
  const regimes = new Set(arms.flatMap(arm => Object.keys(arm.breakdown?.by_regime || {})));
  return [...regimes].sort().map(regime => ({
    regime,
    buckets: arms.map(arm => arm.breakdown?.by_regime?.[regime]),
  }));
}

export function matchesReplay(job: ReplayJob | undefined, id: string, account?: string): job is ReplayJob {
  return Boolean(account && job?.id === id && job.account_scope === account);
}

export interface ReplayJob {
  account_scope?: string;
  id: string;
  status: 'running' | 'completed' | 'failed' | 'interrupted';
  steps: number;
  error?: string;
  request: { version_ids: string[]; start: string; end: string; news_events?: ReplayNewsMode };
  report?: {
    limitations: string[];
    data_from?: string;
    data_until_exclusive?: string;
    market_study?: Record<string, {
      samples?: number;
      momentum_rank_ic?: Record<string, number>;
      transitions?: { at_ms: number; state: string }[];
    }>;
    market_manifest?: Record<string, { sha256: string; counts: Record<string, number> }>;
    symbols: string[];
    comparison?: {
      return_diff_pct?: number;
      max_dd_diff_pct?: number;
      fees_diff_usdt?: number;
      trade_count_diff?: number;
      divergence_count?: number;
      divergence_points?: {
        as_of: number | string;
        arm0_actions: Record<string, string>;
        arm1_actions: Record<string, string>;
        arm0_equity?: number;
        arm1_equity?: number;
      }[];
    };
    arms: ReplayArm[];
  };
}

export interface ReplayDimensionalBucket {
  trades: number;
  wins: number;
  win_rate_pct: number;
  net_pnl_usdt: number;
  return_pct?: number;
  fees_usdt?: number;
  avg_r?: number;
  max_drawdown_pct?: number;
  turnover_ratio?: number;
}

export interface ReplayRobustness {
  deflated_sharpe?: {
    dsr: number;
    sharpe_annualized?: number;
    n_obs?: number;
    n_trials?: number;
    sufficient_samples?: boolean;
  };
  weekly_bootstrap?: {
    weeks: number;
    trades: number;
    mean_return_pct: number;
    ci95_return_low_pct: number;
    ci95_return_high_pct: number;
    positive_resample_pct?: number;
    sufficient_samples?: boolean;
  };
  turnover_usdt?: number;
  turnover_ratio?: number;
  activation_gate?: {
    passed: boolean;
    checks?: Record<string, boolean>;
    warnings?: string[];
  };
}

export interface ReplayAttributionArm {
  version_id: string;
  name: string;
  mode?: string;
  schema_version?: string;
  model?: string | null;
  news_events_enabled?: boolean;
  metrics_summary: Record<string, any>;
  robustness?: ReplayRobustness;
  action_counts: Record<string, number>;
  decisions: Record<string, number>;
  token_usage: Record<string, number>;
  trade_count_sampled: number;
  by_symbol: Record<string, { trades: number; wins: number; win_rate_pct: number; net_pnl_usdt: number; fees_usdt: number }>;
  by_regime?: Record<string, ReplayDimensionalBucket>;
  by_session?: Record<string, ReplayDimensionalBucket>;
  by_exit_reason: Record<string, { trades: number; wins: number; win_rate_pct: number; net_pnl_usdt: number }>;
  playbook_breakdown?: Record<string, { playbook?: string; trades: number; wins: number; win_rate_pct: number; net_pnl_usdt: number; fees_usdt?: number }>;
  funnel_summary?: {
    totals?: Record<string, number>;
    playbook_counts?: Record<string, number>;
  };
}

export interface ReplayAttributionPayload {
  job_id: string;
  status: string;
  symbols: string[];
  cost_model?: { source?: string; total_samples?: number };
  sub_bars_1m_symbols?: string[];
  comparison?: ReplayJob['report'] extends infer R
    ? R extends { comparison?: infer C }
      ? C
      : Record<string, any>
    : Record<string, any>;
  arms: ReplayAttributionArm[];
}

export interface GoldenScenarioMeta {
  id: string;
  title: string;
  description: string;
  symbols: string[];
  tags: string[];
  expected_v2_edge: string;
}

export interface GoldenComparePayload {
  scenario: GoldenScenarioMeta;
  comparison: NonNullable<NonNullable<ReplayJob['report']>['comparison']>;
  legacy: ReplayArm;
  v2: ReplayArm;
  attribution: ReplayAttributionPayload;
}

export interface ShadowArmSummary {
  account_key: string;
  last_step_at_ms: number | null;
  arm_id: string;
  session_id?: string;
  status: 'active' | 'stopped' | string;
  candidate_version_id: string;
  cycles_evaluated: number;
  virtual_equity: number;
  virtual_return_pct: number;
  alpha_vs_live_pct?: number | null;
  max_drawdown_pct: number;
  total_trades?: number;
  win_rate_pct?: number;
  profit_factor?: number | null;
}

export interface ShadowReport {
  last_step_at_ms: number | null;
  session_id: string;
  status: 'active' | 'stopped' | string;
  account_key: string;
  candidate_version_id: string;
  cycles_evaluated: number;
  virtual_equity: number;
  virtual_return_pct: number;
  alpha_vs_live_pct?: number | null;
  max_drawdown_pct: number;
  live_return_pct?: number | null;
  divergence_count: number;
  total_trades?: number;
  win_rate_pct?: number;
  equity_curve?: { ts_ms?: number; equity?: number }[];
  arms?: ShadowArmSummary[];
  recent_divergences?: {
    cycle?: number;
    ts_ms?: number;
    instId: string;
    shadow_action: string;
    live_action: string;
    virtual_equity?: number;
  }[];
}

export interface ParityAuditReport {
  ts?: number;
  ts_ms?: number;
  lookback_hours: number;
  checked_cycles: number;
  intent_total: number;
  intent_matches: number;
  intent_match_rate_pct: number;
  recorded_blocked_count?: number;
  geometry_drift_bps_median: number;
  slippage_drift_bps_median: number;
  favorable_slippage_samples?: number;
  favorable_slippage_bps_median?: number | null;
  exit_parity?: {
    closed_positions?: number;
    scale_out_rate_pct?: number;
    sl_ratchet_rate_pct?: number;
    by_close_cause?: Record<string, number>;
  };
  cost_model_source?: string;
  drift_alerts_count: number;
  drift_alerts: string[];
}

export interface FeatureGraduationItem {
  key: string;
  name: string;
  risk_level: 'low' | 'medium' | 'high' | string;
  current_value: number;
  recommended_value: number;
  status: 'ready' | 'already_enabled' | 'needs_more_data' | 'not_recommended' | string;
  summary: string;
  evidence?: Record<string, any>;
  blockers?: string[];
}

export interface FeatureGraduationReport {
  evaluated_at?: number;
  summary?: {
    ready_count?: number;
    enabled_count?: number;
    needs_data_count?: number;
    not_recommended_count?: number;
  };
  features: FeatureGraduationItem[];
  suggested_risk_updates?: Record<string, number>;
  golden_stress?: Record<string, any> | null;
}

export interface PlaybookScorecardRow {
  playbook: string;
  label: string;
  timeframe: string;
  state: 'ACTIVE' | 'CANARY' | 'SHADOW_ONLY' | 'DEMOTED' | 'DISABLED' | string;
  empirical_tier: string;
  description?: string;
  configured_weight: number;
  bayesian_weight: number;
  bayesian_win_rate: number;
  live_trades: number;
  live_wins: number;
  live_net_pnl_usdt: number;
  shadow_trades: number;
  shadow_wins: number;
  shadow_net_pnl_usdt: number;
  total_samples: number;
  min_promotion_trades: number;
  latest_replay_dsr?: number | null;
  latest_replay_pbo?: number | null;
  mean_gross_bps?: number | null;
  promote_eligible: boolean;
  demote_recommended: boolean;
  promotion_blockers: string[];
}

export interface WhatIfExitPolicyRow {
  policy: string;
  sample_count: number;
  win_rate_pct: number;
  mean_r: number;
  delta_expectancy_r: number;
  avg_give_back_r: number;
  give_back_improvement_r?: number | null;
  max_drawdown_r: number;
}

export interface WhatIfExitReport {
  account_scope?: string;
  evaluated_positions: number;
  actual_baseline: {
    sample_count: number;
    mean_r: number;
    avg_give_back_r?: number | null;
    max_drawdown_r: number;
  };
  policies: WhatIfExitPolicyRow[];
}

export interface CausalLessonArmStats {
  sample_size: number;
  win_rate_pct: number;
  mean_r?: number | null;
  net_pnl: number;
}

export interface CausalLessonImpact {
  lesson_id: string;
  method: string;
  sufficient_evidence: boolean;
  treated: CausalLessonArmStats;
  control: CausalLessonArmStats;
  win_rate_delta_pct?: number | null;
  expectancy_delta_r?: number | null;
}

export interface ProposalQueueEntry {
  proposal_key: string;
  version: number;
  status: string;
  note?: string;
  appended_at?: string;
  gate?: {
    approved: boolean;
    sample_count: number;
    mean_r: number;
    max_drawdown_r: number;
    bootstrap_ci_95: [number, number];
    blockers: string[];
  } | null;
}

export interface CausalLessonsReport {
  account_scope?: string;
  lessons: CausalLessonImpact[];
  proposal_queue: ProposalQueueEntry[];
}

export interface PlaybooksReport {
  account_scope?: string;
  playbooks: PlaybookScorecardRow[];
  summary?: Record<string, any>;
}

export interface OpportunityFunnelItem {
  candidate_id: string;
  inst_id: string;
  playbook: string;
  direction: string;
  timeframe: string;
  expected_net_edge_bps: number;
  net_rr: number;
  confidence: number;
  execution_style: string;
  veto_verdict: string;
  funnel_stage: string;
  selected: boolean;
  reject_code?: string;
  reject_detail?: string;
  portfolio_rank?: number | null;
}

export interface OpportunityFunnelReport {
  has_report?: boolean;
  cycle_id?: string;
  time_str?: string;
  strategy_version_id?: string | null;
  strategy_mode?: string;
  tokens_saved?: boolean;
  zero_token_idle?: boolean;
  macro_assessment?: string;
  metrics?: Record<string, any>;
  funnel: OpportunityFunnelItem[];
  reevals?: Record<string, any>[];
}

export function playbookStateBadgeClass(state: string): string {
  const s = String(state || '').toUpperCase();
  if (s === 'ACTIVE') return 'badge-up';
  if (s === 'DEMOTED' || s === 'DISABLED') return 'badge-down';
  if (s === 'CANARY') return 'badge-accent';
  return 'badge-warn';
}

export interface WorkbenchPayload {
  versions: StrategyVersion[];
  active_version: string | null;
  previous_version: string | null;
  activation_history?: ActivationHistoryEntry[];
  rollback_version_ids?: string[];
  account_risk_overrides?: Record<string, number>;
  active_model_status?: StrategyModelStatus | null;
  account_scope: string;
  account_mode: string;
  replays: ReplayJob[];
  shadow?: ShadowReport | null;
  golden_scenarios?: GoldenScenarioMeta[];
}

export interface AccountRiskOverridesPayload {
  account_scope: string;
  overrides: Record<string, number>;
  effective: Record<string, number>;
  global_baseline: Record<string, number>;
}

/**
 * Extract numeric equity points from either `{ equity }` objects or `[ts, equity]` tuples.
 */
export function extractEquitySeries(points: unknown): number[] {
  if (!Array.isArray(points)) return [];
  const out: number[] = [];
  for (const pt of points) {
    const value = Array.isArray(pt) ? pt[1] : pt && typeof pt === 'object' ? pt.equity : pt;
    if (typeof value === 'number' && Number.isFinite(value)) out.push(value);
  }
  return out;
}

/**
 * Parse an optional JSON object of risk parameter overrides into `{ key: number | null }`.
 */
export function parseRiskOverridesInput(
  raw: string,
  { allowNull = false } = {},
): Record<string, number | null> | null {
  const trimmed = String(raw || '').trim();
  if (!trimmed) return null;
  const parsed = JSON.parse(trimmed);
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('Risk overrides must be a JSON object mapping env keys to numeric values.');
  }
  const entries = Object.entries(parsed);
  for (const [key, value] of entries) {
    if (allowNull && value === null) continue;
    if (typeof value !== 'number' || !Number.isFinite(value)) {
      throw new Error(`Invalid numeric override for ${key}`);
    }
  }
  return entries.length ? parsed : null;
}

export function buildAskAgentVersionQuery(version: { id: string }): Record<string, string> {
  return { version_id: String(version.id || '').trim() };
}

export function formatSignedPct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return '--';
  const n = Number(v);
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
}

export function formatSignedNumber(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return '--';
  const n = Number(v);
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}`;
}

export function formatSignedR(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return '--';
  const n = Number(v);
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}R`;
}

export function shadowEvidence(shadow: ShadowReport | null | undefined, candidate: string, account: string) {
  let latest: ShadowReport | ShadowArmSummary | undefined;
  for (const run of [shadow, ...(shadow?.arms || [])]) {
    if (!run || run.account_key !== account || run.candidate_version_id !== candidate) continue;
    if (!(run.cycles_evaluated > 0) || !run.last_step_at_ms || !Number.isFinite(run.last_step_at_ms)) continue;
    if (run.last_step_at_ms > (latest?.last_step_at_ms ?? 0)) latest = run;
  }
  return latest;
}

export function shadowArmStatusClass(status: string): string {
  return String(status || '').toLowerCase() === 'active' ? 'badge-up' : 'badge-warn';
}

// Events are in timeline order. Keep their original numbers even outside the chart.
export function marketMarkerGroups(events: { ms: number }[], startMs: number) {
  const groups: { x: number; first: number; last: number }[] = [];
  events.forEach(({ ms }, i) => {
    const x = (ms - startMs) / 900000 * 10;
    if (x < 0 || x >= 480) return;
    const previous = groups.at(-1);
    if (previous && x - previous.x < 60) previous.last = i + 1;
    else groups.push({ x, first: i + 1, last: i + 1 });
  });
  return groups;
}

export function reviewJobs(jobs: ReplayJob[], account: string, candidate: string, base: string | null) {
  const matching = jobs.filter(run => run.account_scope === account && run.status === 'completed'
    && run.request?.version_ids?.includes(candidate));
  if (!base) return matching;
  return matching.sort((a, b) => Number(b.request.version_ids.includes(base)) - Number(a.request.version_ids.includes(base)));
}

interface ReviewVersion {
  id: string;
  name: string;
  mode: string;
  source: { package_id?: string; package_version?: string; signature_status?: string };
}
export type RecordedReview = Omit<StrategyReview, 'diff'> & {
  diff: { summary: VersionDiffPayload['summary']; fields: string[]; risks: string[] } | null;
};

export interface StrategyReview {
  review_id: string;
  job_id: string | null;
  account_scope: string;
  baseline: ReviewVersion | null;
  candidate: ReviewVersion;
  diff: Pick<VersionDiffPayload, 'field_diffs' | 'risk_diffs' | 'summary'> | null;
  gaps: string[];
  shadow: (Pick<ShadowReport, 'cycles_evaluated' | 'last_step_at_ms' | 'virtual_return_pct' |
    'max_drawdown_pct' | 'recent_divergences' | 'divergence_count'> & { started_at_ms?: number }) | null;
  replay: {
    job_id: string;
    data_from: string;
    data_until_exclusive: string;
    costs: Record<string, string | number | null>;
    fingerprints: Record<string, string | null>;
    arms: {
      version_id: string;
      news_events_enabled: boolean | null;
      total_return_pct: number | null;
      max_drawdown_pct: number | null;
      total_trades: number | null;
      fees_usdt: number | null;
      estimated_cost_usd: number | null;
      windows: { test_start: string; train_pct: string; test_pct: string }[];
    }[];
  } | null;
}

export function reviewMatches(review: StrategyReview, account: string, base: string | null, candidate: string, jobId: string) {
  return review.account_scope === account && (review.baseline?.id ?? null) === base
    && review.candidate.id === candidate && (!review.replay || review.replay.job_id === jobId);
}

export function improvementDraft(review: RecordedReview, state: WorkbenchPayload, objective: string) {
  const parent = state.versions.find(v => v.id === review.candidate.id);
  if (!parent || review.account_scope !== state.account_scope || parent.mode !== review.candidate.mode) return null;
  const mode = parent.mode;
  if (mode !== 'quant_pure' && mode !== 'candidate_portfolio_v3' && mode !== 'llm_portfolio_v2') return null;
  const arms = review.replay?.arms.filter(arm => arm.version_id === parent.id) ?? [];
  const evidence = arms.map(arm =>
    `news=${arm.news_events_enabled ?? '—'} DD=${arm.max_drawdown_pct == null ? '—' : arm.max_drawdown_pct + '%'} N=${arm.total_trades ?? '—'}`);
  const hypothesis = [`#${review.review_id}`, objective, ...evidence, ...review.gaps].join(' · ').slice(0, 500);
  return { parent: parent.id, name: parent.name.slice(0, 69) + ' · ' + review.review_id.slice(0, 8), mode, hypothesis } as const;
}
