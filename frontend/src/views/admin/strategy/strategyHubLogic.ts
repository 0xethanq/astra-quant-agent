/**
 * Pure TypeScript contracts & helpers for `.astra` v1.0 Strategy Hub exchange
 * and local declarative factor/factor_set composition.
 */

export type PackageKind = 'strategy' | 'prompt' | 'factor' | 'factor_set' | 'council';
export type VenueName = 'okx' | 'gate' | 'binance';
export type RuleOp = '>' | '>=' | '<' | '<=';

export interface RuleCondition {
  feature: string;
  op: RuleOp;
  value: string | number;
}

export interface StrategyRules {
  long: RuleCondition[];
  short: RuleCondition[];
  stop_atr: number;
  trail_atr: number;
}

export interface BuiltinFeatureMeta {
  id: string;
  category: string;
  timeframe: string;
  unit: string;
  label_zh: string;
  label_en: string;
  desc_zh: string;
  desc_en: string;
}

export interface StoredFactorItem {
  id: string;
  kind: 'factor' | 'factor_set';
  name: string;
  description: string;
  payload: Record<string, any>;
  created_at: string;
  updated_at: string;
  updated_by?: string;
  source_meta?: Record<string, any>;
}

export interface RiskDiffRow {
  key: string;
  label: string;
  local_current: number | null;
  package_advisory: number;
  clamped_value: number;
  exceeds_local_cap: boolean;
  reason: string;
}

export interface PackageInspectionReport {
  ok: boolean;
  origin_format: string;
  kind?: PackageKind;
  package_id?: string;
  version?: string;
  metadata?: {
    name: string;
    summary: string;
    author?: { handle: string; display_name: string; url?: string };
    license?: string;
    tags?: string[];
    style?: string;
    timeframe?: string;
    risk_tier?: string;
  };
  canonical_sha256?: string;
  integrity_valid?: boolean;
  signature_status?: 'unsigned' | 'verified' | 'rejected';
  duplicate_match?: {
    version_id: string;
    name?: string | null;
    created_at?: string | null;
    signature_status?: string | null;
    canonical_sha256?: string | null;
    effective_import_fingerprint?: string | null;
  } | null;
  errors: string[];
  warnings: string[];
  compatibility: {
    client_version?: string;
    min_client_version?: string;
    edition?: string;
    venues?: string[];
    venue_compatible?: boolean;
    features?: string[];
    playbooks?: string[];
    requires_llm?: boolean;
    llm_ready?: boolean;
    requires_council?: boolean;
  };
  symbol_localization: {
    edition?: string;
    enabled?: boolean;
    replacements: number;
  };
  risk_diff: RiskDiffRow[];
  clamped_risk_overrides: Record<string, number>;
  evidence?: {
    source?: string;
    disclaimer?: string;
    venue?: string;
    symbols?: string[];
    metrics?: Record<string, number | string | null>;
  } | null;
  summary?: {
    mode?: string | null;
    veto_mode?: string | null;
    has_rules?: boolean;
    has_custom_instruction?: boolean;
    has_embedded_prompt?: boolean;
    has_embedded_council?: boolean;
    prompt_texts_count?: number;
  };
}

export interface DraftConditionRow {
  feature: string;
  op: RuleOp;
  valueType: 'number' | 'feature';
  numericValue: string;
  featureValue: string;
}

export function serializeConditionRows(rows: DraftConditionRow[]): RuleCondition[] {
  const out: RuleCondition[] = [];
  for (const row of rows) {
    if (!row.feature) continue;
    if (row.valueType === 'feature') {
      if (!row.featureValue) continue;
      out.push({ feature: row.feature, op: row.op, value: row.featureValue });
    } else {
      const parsed = Number(row.numericValue);
      if (!Number.isFinite(parsed)) continue;
      out.push({ feature: row.feature, op: row.op, value: parsed });
    }
  }
  return out;
}

export function deserializeConditions(conditions: RuleCondition[] | undefined): DraftConditionRow[] {
  if (!Array.isArray(conditions)) return [];
  return conditions.map((cond) => {
    const isFeat = typeof cond.value === 'string';
    return {
      feature: String(cond.feature || 'close_4h'),
      op: cond.op || '>',
      valueType: isFeat ? 'feature' : 'number',
      numericValue: isFeat ? '0' : String(cond.value ?? '0'),
      featureValue: isFeat ? String(cond.value) : 'ema55_4h',
    };
  });
}

export function buildRulesFromDraft(
  longRows: DraftConditionRow[],
  shortRows: DraftConditionRow[],
  stopAtr: number,
  trailAtr: number,
): StrategyRules | null {
  const long = serializeConditionRows(longRows);
  const short = serializeConditionRows(shortRows);
  if (!long.length && !short.length) return null;
  const clampedStop = Math.min(5, Math.max(1, Number.isFinite(stopAtr) ? stopAtr : 2.5));
  const clampedTrail = Math.min(6, Math.max(1, Number.isFinite(trailAtr) ? trailAtr : 3.0));
  return {
    long,
    short,
    stop_atr: Number(clampedStop.toFixed(2)),
    trail_atr: Number(clampedTrail.toFixed(2)),
  };
}

export function formatRulesSummary(rules: StrategyRules | null | undefined): string {
  if (!rules) return '';
  return `L:${rules.long?.length || 0} / S:${rules.short?.length || 0} · SL ${rules.stop_atr}x / Trail ${rules.trail_atr}x ATR`;
}

export function parsePackageJsonText(rawText: string): { ok: true; data: Record<string, any> } | { ok: false; error: string } {
  const trimmed = String(rawText || '').trim();
  if (!trimmed) return { ok: false, error: 'empty' };
  try {
    const parsed = JSON.parse(trimmed);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { ok: false, error: 'not_object' };
    }
    return { ok: true, data: parsed as Record<string, any> };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

export function extractSafeImportUrl(raw: unknown): string {
  const value = Array.isArray(raw) ? String(raw[0] || '') : String(raw || '');
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > 1024) return '';
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'https:') return '';
    return parsed.toString();
  } catch {
    return '';
  }
}
