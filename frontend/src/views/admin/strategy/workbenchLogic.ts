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

export interface SuitePolicy {
  weights: Record<string, number>;
  states?: Record<string, string>;
  routing: 'auto' | 'maker_only';
  max_spread_bps?: number;
  max_drift_bps?: number;
  min_score: number;
  position_instruction: string;
  long: Array<{feature: string; op: string; value: number | string; weight: number}>;
  short: SuitePolicy['long'];
}

export function newSuite(): SuitePolicy {
  return { weights: {}, routing: 'auto', min_score: 100, position_instruction: '', long: [], short: [] };
}

export function suitePayload(suite: SuitePolicy, ai: boolean) {
  return {
    ...suite,
    weights: Object.fromEntries(Object.entries(suite.weights).filter(([, v]) => Number.isFinite(v))),
    max_spread_bps: String(suite.max_spread_bps) === '' ? null : suite.max_spread_bps,
    max_drift_bps: String(suite.max_drift_bps) === '' ? null : suite.max_drift_bps,
    position_instruction: ai ? suite.position_instruction.trim() : '',
  };
}

export interface StrategyVersion {
  suite?: SuitePolicy;
  suite_summary?: { council_roles: string[]; prompt_chars: number; risk_count: number };
  playbook_overrides?: Record<string, string>;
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
  entry_policy?: 'original' | 'trend_guard_v1' | 'dual_enhanced_v1';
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
  inference_health?: {
    regular_windows?: number;
    eligible_windows?: number;
    attempted_batches?: number;
    succeeded_batches?: number;
    failed_batches?: number;
    budget_halted?: boolean;
    inference_coverage_pct?: number;
    fail_closed_candidates?: number;
    genuine_approve?: number;
    genuine_reduce?: number;
    genuine_veto?: number;
    anonymization_mode?: string;
    council_replayed?: boolean;
    council_windows?: number;
    council_avg_seat_agreement_pct?: number | null;
  };
  cutoff_exposure?: {
    cutoff_date?: string | null;
    status?: string;
    in_cutoff_pct?: number | null;
  };
  blind_audit?: {
    compared_reviews: number;
    verdict_flip_count: number;
    verdict_flip_rate_pct: number | null;
    return_contamination_delta_pct: string;
    contamination_warning: boolean;
  } | null;
  repeat_stability?: {
    trials: number;
    verdict_agreement_pct?: number;
    return_median_pct?: string;
    return_iqr_pct?: string;
    return_std_pct?: string;
  } | null;
  total_trades_recorded?: number;
  trades_truncated?: boolean;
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

export interface ShadowPortfolioConfig {
  revision?: number;
  schema_version: number;
  account_key: string;
  enabled: boolean;
  selected_version_ids: string[];
  max_concurrent_arms: number;
  initial_equity: number;
  risk_ratio: number;
  max_total_tokens_per_arm: number;
  max_cost_usd_per_arm: number;
  max_daily_cost_usd: number;
  daily_cost_date: string;
  daily_cost_spent_usd: number;
  daily_budget_halted: boolean;
  updated_at_ms?: number;
  updated_by?: string;
}

export interface PrimaryBaselineSummary {
  version_id: string | null;
  name?: string | null;
  cadence_minutes?: number | null;
  effective_model?: string | null;
  account_mode?: string;
  live_equity_usdt?: number | null;
  live_return_pct?: number | null;
  open_positions_count?: number | null;
}

export interface ShadowFill {
  ts_ms: number;
  base: string;
  pos_side: string;
  contracts: number;
  price?: number;
  entry_price?: number;
  exit_price?: number;
  net_pnl?: number;
  fee?: number;
  exit_reason?: string;
  decision_reason?: string;
}

export interface ShadowPortfolioArm extends ShadowArmSummary {
  compared_actions?: number;
  unmatched?: number;
  due?: number;
  successful?: number;
  price_only?: number;
  minute_bars_replayed?: number;
  minute_gaps?: number;
  lock_count?: number;
  mark_gaps?: number;
  watch_count?: number;
  comparisons?: {
    ts_ms: number;
    trigger?: string;
    as_of_ms?: number;
    instId: string;
    difference?: string;
    primary_action: string;
    shadow_action: string;
    primary_state?: string;
    shadow_state: string;
    primary_price?: string;
    shadow_price?: string;
    primary_exit?: string;
    shadow_exit?: string;
    primary_reject?: string;
    source?: string;
    reason?: string;
    live_reason?: string;
    quote?: { original?: string; adjusted?: string };
  }[];
  last_error?: string | null;
  next_eval_at_ms?: number | null;
  recent_trades: ShadowFill[];
  candidate_name?: string | null;
  cadence_minutes?: number | null;
  last_llm_eval_at_ms?: number | null;
  cadence_skipped_ticks?: number;
  open_positions_count?: number;
  fees_usdt?: number;
  initial_equity?: number;
  live_return_pct?: number | null;
  divergence_count?: number;
  recent_divergences?: {
    cycle: number;
    ts_ms: number;
    instId: string;
    shadow_action: string;
    live_action: string;
    virtual_equity: number;
    reason?: string;
    live_reason?: string;
  }[];
  equity_curve?: { ts_ms: number; equity: number }[];
  token_usage?: Record<string, any>;
  is_selected: boolean;
  effective_status: string;
}

export type ComparisonWindow = 'common' | '24h' | '7d' | '30d';

export interface ComparisonRow {
  samples?: number;
  due?: number;
  successful?: number;
  events?: number;
  gaps?: number;
  compared?: number;
  observation_only?: boolean;
  rank?: number;
  return_pct: number;
  drawdown_pct: number;
  curve: [number, number][];
  alpha_pct?: number;
  calls?: number;
  trades?: number;
  win_rate?: number | null;
  profit_factor?: number | null;
  cost_usd?: string;
  divergences?: number;
}

export interface ShadowComparison {
  simulated_id?: string | null;
  primary_id?: string | null;
  day?: string;
  window: ComparisonWindow;
  start_ms: number | null;
  end_ms: number | null;
  rows: Record<string, ComparisonRow>;
  ranking: string[];
}

export interface ShadowPortfolioView {
  experiments?: { mirror?: string; half?: string; lock?: string; confirm?: string };
  delivery?: { delayed?: number; replaced?: number; discarded?: number };
  as_of_ms?: number;
  default_model_ready?: boolean;
  comparison: ShadowComparison;
  daily_report: ShadowComparison;
  account_scope: string;
  portfolio: ShadowPortfolioConfig;
  primary: PrimaryBaselineSummary;
  arms: ShadowPortfolioArm[];
}

export interface WorkbenchPayload {
  versions: StrategyVersion[];
  active_version: string | null;
  previous_version: string | null;
  activation_history?: ActivationHistoryEntry[];
  rollback_version_ids?: string[];
  account_risk_overrides?: Record<string, number>;
  active_model_status?: StrategyModelStatus | null;
  active_prompt_status?: { status: string; bound?: string; effective?: string; default?: string } | null;
  account_scope: string;
  account_mode: string;
  replays: ReplayJob[];
  shadow?: ShadowReport | null;
  shadow_portfolio?: ShadowPortfolioView | null;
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
  const s = String(status || '').toLowerCase();
  if (s === 'active') return 'badge-up';
  if (s === 'budget_halted' || s === 'error' || s === 'market_stale') return 'badge-down';
  if (s === 'promoted') return 'badge-accent';
  return 'badge-warn';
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

export interface ForwardAIAttributionSummary {
  strategy_version_id?: string;
  account_key?: string;
  model_name?: string;
  evidence_type: string;
  open_tracks_count: number;
  settled_tracks_count: number;
  early_exit_count?: number;
  early_exit_net_impact_usdt?: string;
  reduce_count?: number;
  reduce_net_impact_usdt?: string;
  capital_guard_blocked_count?: number;
  capital_guard_net_impact_usdt?: string;
  gross_ai_impact_usdt: string;
  actual_llm_cost_usd: string;
  net_ai_value_usdt: string;
  fail_closed_error_count: number;
  budget_halted_count: number;
  negative_ai_warning: boolean;
  recommendation?: string;
}

export interface ReviewVerdict {
  status: 'reject' | 'needs_evidence' | 'ready_for_confirmation';
  environment_policy?: 'live_strict' | 'demo_permissive';
  blocking_gaps: string[];
  evidence_gaps: string[];
  checklist: { key: string; status: 'pass' | 'warn' | 'missing' | 'fail' }[];
  profitability_note?: string;
}

export interface ReplayPreflightArm {
  version_id: string;
  name: string;
  mode: string;
  veto_mode?: string | null;
  uses_llm: boolean;
  model: string | null;
  theoretical_windows: number;
  eligible_windows: number;
  idle_windows: number;
  zero_token_idle_pct: number;
  estimated_calls_upper: number;
  estimated_tokens_upper: number;
  estimated_cost_usd: string;
  council_seats_count?: number;
  pricing_known: boolean;
  within_budget: boolean;
}

export interface ReplayPreflightPayload {
  budget_confirmation?: string;
  budget_limits: { max_llm_calls: number; max_total_tokens: number; max_cost_usd: string };
  account_scope: string;
  venue: string;
  symbols: string[];
  data_from: string;
  data_until_exclusive: string;
  arms: ReplayPreflightArm[];
  total_estimated_calls: number;
  total_estimated_tokens: number;
  total_estimated_cost_usd: string;
  ready: boolean;
  warnings: string[];
}

export interface AIAttributionFrontierRow {
  usable?: boolean;
  arm_net_pnl_usdt?: string;
  replay_equivalent_cost_usd?: string;
  arm: string;
  model: string | null;
  gross_ai_delta_usdt: string;
  actual_llm_cost_usd: string;
  net_ai_value_usdt: string;
  break_even_equity_usdt: string | null;
  roi_verdict: string;
  ci95_significant: boolean;
  inference_coverage_pct: number | null;
  verdict_flip_rate_pct: number | null;
}

export interface AIAttributionDetail {
  usable?: boolean;
  evaluation_mode?: string;
  arm_net_pnl_usdt?: string;
  baseline_net_pnl_usdt?: string | null;
  gross_ai_delta_usdt: string;
  actual_llm_cost_usd: string;
  replay_equivalent_cost_usd?: string;
  net_ai_value_usdt: string;
  break_even_equity_usdt: string | null;
  roi_verdict: string;
  repeat_stability?: {
    trials: number;
    return_median_pct?: string;
    return_std_pct?: string;
  } | null;
  cutoff_exposure?: {
    cutoff_date?: string | null;
    in_cutoff?: { trades: number; win_rate_pct: number | null; net_pnl_usdt: string } | null;
    post_cutoff?: { trades: number; win_rate_pct: number | null; net_pnl_usdt: string } | null;
  } | null;
}

export interface AIAttributionLabPayload {
  account_scope: string;
  venue: string;
  version_id: string;
  version_name?: string;
  symbols: string[];
  data_from: string;
  data_until_exclusive: string;
  span_days: number;
  attributions: Record<string, AIAttributionDetail>;
  blind_audit?: {
    compared_reviews: number;
    verdict_flip_count: number;
    verdict_flip_rate_pct: number | null;
    return_contamination_delta_pct: string;
    contamination_warning: boolean;
  } | null;
  cost_efficiency_frontier: AIAttributionFrontierRow[];
}

export interface EffectiveSettingsRow {
  key: string;
  local_cap: number;
  account_override: number | null;
  suite_proposed: number | null;
  effective_value: number;
  source: string;
  enforcement?: 'enforced' | 'advisory';
  zero_semantics: 'unlimited' | 'disabled' | 'value';
}

export interface EffectiveSettingsPayload {
  account_scope: string;
  version_id: string;
  name?: string;
  mode?: string;
  is_suite: boolean;
  execution_profile: {
    cadence_minutes: number;
    entry_policy: string;
    exit_policy: string;
    position_handoff: string;
    council_enabled?: boolean;
    routing: string;
    max_spread_bps: number | null;
  };
  summary?: {
    enforced_count: number;
    advisory_count: number;
    total_count: number;
  };
  risk_rows: EffectiveSettingsRow[];
}

export interface AIAttributionJobSummary {
  id: string;
  account_scope: string;
  status: 'running' | 'completed' | 'failed' | 'interrupted';
  progress?: { pct?: number; stage?: string; done?: number; total?: number };
  progress_pct?: number;
  stage?: string;
  created_at?: string;
  finished_at?: string | null;
  error?: string | null;
  request?: {
    version_id?: string;
    symbols?: string[];
    start?: string;
    end?: string;
    modes?: string[];
  };
}

export interface AIAttributionJobDetail extends AIAttributionJobSummary {
  report?: AIAttributionLabPayload | null;
}

export interface VersionLineageNode {
  version: StrategyVersion;
  depth: number;
  parentName: string | null;
}

export function buildVersionLineageTree(versions: StrategyVersion[]): VersionLineageNode[] {
  const byId = new Map<string, StrategyVersion>();
  const children = new Map<string, StrategyVersion[]>();
  for (const v of versions) byId.set(v.id, v);
  const roots: StrategyVersion[] = [];
  for (const v of versions) {
    const pid = v.parent_version_id;
    if (pid && pid !== v.id && byId.has(pid)) {
      const list = children.get(pid) || [];
      list.push(v);
      children.set(pid, list);
    } else {
      roots.push(v);
    }
  }
  const out: VersionLineageNode[] = [];
  const visited = new Set<string>();
  function visit(node: StrategyVersion, depth: number) {
    if (visited.has(node.id)) return;
    visited.add(node.id);
    const parent = node.parent_version_id ? byId.get(node.parent_version_id) : null;
    out.push({ version: node, depth: Math.min(depth, 5), parentName: parent?.name || null });
    for (const child of children.get(node.id) || []) {
      visit(child, depth + 1);
    }
  }
  for (const r of roots) visit(r, 0);
  for (const v of versions) visit(v, 0);
  return out;
}

export interface PostPublishObservation {
  status: 'no_active_version' | 'observing' | 'healthy' | 'watch' | 'rollback_advised';
  active_version: string | null;
  baseline_version: string | null;
  rollback_target: string;
  auto_rollback_disabled: boolean;
  auto_close_disabled: boolean;
  observation_hours: number | null;
  sample_sufficient: boolean;
  rollback_reasons: string[];
  watch_reasons: string[];
  post_publish?: {
    cycles: number;
    orders_total: number;
    orders_filled: number;
    fill_rate_pct: string | null;
    avg_slippage_bps: string | null;
    avg_fill_wait_ms: number | null;
    closed_trades: number;
    open_trades: number;
    win_rate_pct: string | null;
    net_pnl_usd: string | null;
    cost_drag_usd: string | null;
    open_risk_incidents: number;
    risk_incidents_since_publish: number;
    severe_risk_incidents: number;
    blocked_intents_since_publish: number;
  } | null;
  baseline_comparison?: {
    baseline_version: string;
    available: boolean;
    closed_trades: number;
    win_rate_pct: string | null;
    avg_slippage_bps: string | null;
    net_pnl_usd: string | null;
    slippage_delta_bps: string | null;
  } | null;
}

export function postPublishBadgeClass(status?: string | null): string {
  if (status === 'healthy') return 'badge-up';
  if (status === 'rollback_advised') return 'badge-down';
  if (status === 'watch' || status === 'observing') return 'badge-warn';
  return '';
}

export interface RuntimeDiagnosticsPayload {
  account_scope: string;
  expected_version_id: string | null;
  observed_version_id: string | null;
  observed_at_ms: number | null;
  loaded_version_status: 'confirmed' | 'awaiting_runtime_confirmation' | 'version_mismatch' | 'no_active_version' | 'unknown';
  ambiguous_orders_count: number;
  stage_taxonomy?: string[];
  stage_counts?: Record<string, number>;
  anomalies: string[];
  recovery_guidance: string;
  auto_close_disabled: boolean;
  post_publish_observation?: PostPublishObservation | null;
  live_forward_ai_attribution?: ForwardAIAttributionSummary | null;
  chains: {
    cycle_id: string;
    as_of_ms: number | null;
    strategy_version_id: string;
    items_count: number;
    orders_count: number;
    positions_count: number;
    items: {
      intent_id: string;
      inst_id: string | null;
      action: string | null;
      status: string;
      first_divergence_stage: string;
      reject_code?: string | null;
      position_uids: string[];
    }[];
  }[];
}

export interface HandoffPreview {
  account_scope: string;
  position_handoff: string;
  open_positions_count: number | null;
  unprotected_positions_count: number | null;
  unknown_protection_count?: number | null;
  open_positions: {
    inst_id: string;
    pos_side: string;
    notional_usdt?: number | string | null;
    has_cloud_sl: boolean | null;
    has_cloud_tp: boolean | null;
  }[];
  behavior_summary: string;
  is_first_activation: boolean;
  rollback_target: string;
  rollback_guidance: string;
  auto_close_disabled: boolean;
}

export function reviewVerdictBadgeClass(status?: string | null): string {
  if (status === 'ready_for_confirmation') return 'badge-up';
  if (status === 'reject') return 'badge-down';
  return 'badge-warn';
}

export interface StrategyReview {
  lab_job_id?: string | null;
  handoff_preview?: HandoffPreview | null;
  ai_lab?: {
    usable: boolean;
    job_id: string;
    net_ai_value_usdt: string;
    actual_llm_cost_usd: string;
    inference_coverage_pct: number | null;
    paired_weekly_bootstrap_utc_95ci?: { ci95_low_usdt: string; ci95_high_usdt: string; weeks: number };
  } | null;
  review_id: string;
  job_id: string | null;
  account_scope: string;
  baseline: ReviewVersion | null;
  candidate: ReviewVersion;
  diff: Pick<VersionDiffPayload, 'field_diffs' | 'risk_diffs' | 'summary'> | null;
  gaps: string[];
  verdict?: ReviewVerdict;
  shadow: (Pick<ShadowReport, 'cycles_evaluated' | 'last_step_at_ms' | 'virtual_return_pct' |
    'max_drawdown_pct' | 'recent_divergences' | 'divergence_count'> & {
      started_at_ms?: number;
      forward_ai_attribution?: ForwardAIAttributionSummary | null;
    }) | null;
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
