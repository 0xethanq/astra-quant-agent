import { editionState } from '../config/edition';

export const CF_BEACON_SCRIPT_ATTR = 'data-astra-cf-beacon';
export const CF_BEACON_SCRIPT_URL = 'https://static.cloudflareinsights.com/beacon.min.js';
export const CF_ANALYTICS_TOKEN_RE = /^[a-f0-9]{32}$/;

export const OFFICIAL_ANALYTICS_HOSTS: ReadonlySet<string> = new Set([
  'astraquant.top',
  'okx.astraquant.top',
  'gate.astraquant.top',
  'bn.astraquant.top',
]);

export const PUBLIC_ANALYTICS_PATHS: ReadonlySet<string> = new Set([
  '/',
  '/decisions',
  '/news',
  '/review',
  '/ledger',
  '/docs',
  '/trading',
  '/factors',
  '/lab',
  '/history',
  '/doc',
]);

const SENSITIVE_PATH_PREFIXES = ['/admin', '/login', '/api'];

let activeToken = '';

export interface AnalyticsRuntimeContext {
  loaded?: boolean;
  officialEnabled?: boolean;
  token?: string;
  protocol?: string;
  hostname?: string;
  pathname?: string;
}

export interface AnalyticsEligibility {
  enabled: boolean;
  token: string;
}

export function isValidCfAnalyticsToken(raw: string | null | undefined): boolean {
  return CF_ANALYTICS_TOKEN_RE.test(String(raw || '').trim().toLowerCase());
}

export function normalizeAnalyticsHostname(host: string | null | undefined): string {
  const text = String(host || '').trim().toLowerCase();
  if (!text || /[\/\\@\[\]\s]/.test(text)) return '';
  if (text.includes(':')) {
    const idx = text.lastIndexOf(':');
    const hostname = text.slice(0, idx);
    const port = text.slice(idx + 1);
    if (port !== '443') return '';
    return hostname;
  }
  return text;
}

export function isOfficialAnalyticsHost(host: string | null | undefined): boolean {
  const normalized = normalizeAnalyticsHostname(host);
  return Boolean(normalized && OFFICIAL_ANALYTICS_HOSTS.has(normalized));
}

export function isPublicAnalyticsPath(pathname: string | null | undefined): boolean {
  const raw = String(pathname || '').trim().split('?', 1)[0].split('#', 1)[0];
  if (!raw) return false;
  const cleaned = '/' + raw.replace(/^\/+|\/+$/g, '');
  for (const prefix of SENSITIVE_PATH_PREFIXES) {
    if (cleaned === prefix || cleaned.startsWith(`${prefix}/`)) {
      return false;
    }
  }
  return PUBLIC_ANALYTICS_PATHS.has(cleaned);
}

export function resolveAnalyticsConfig(ctx?: AnalyticsRuntimeContext): AnalyticsEligibility {
  const hasWindow = typeof window !== 'undefined';
  const loaded = ctx?.loaded ?? editionState.loaded;
  const officialEnabled = ctx?.officialEnabled ?? editionState.official_analytics_enabled;
  const token = String(ctx?.token ?? editionState.cf_analytics_token ?? '').trim().toLowerCase();
  const protocol = ctx?.protocol ?? (hasWindow ? window.location.protocol : '');
  const hostname = ctx?.hostname ?? (hasWindow ? window.location.host : '');
  const pathname = ctx?.pathname ?? (hasWindow ? window.location.pathname : '');

  if (!loaded || !officialEnabled || !isValidCfAnalyticsToken(token)) {
    return { enabled: false, token: '' };
  }
  if (protocol !== 'https:' || !isOfficialAnalyticsHost(hostname)) {
    return { enabled: false, token: '' };
  }
  if (!isPublicAnalyticsPath(pathname)) {
    return { enabled: false, token: '' };
  }
  return { enabled: true, token };
}

function removeInjectedCfBeaconScripts(): void {
  if (typeof document === 'undefined') return;
  try {
    const nodes = document.querySelectorAll(`script[${CF_BEACON_SCRIPT_ATTR}="1"]`);
    nodes.forEach((node) => node.parentNode?.removeChild(node));
  } catch {
    // ignore
  }
}

export function isolateAnalytics(): void {
  removeInjectedCfBeaconScripts();
  activeToken = '';
}

function ensureCfBeaconLoaded(token: string): boolean {
  if (typeof window === 'undefined' || typeof document === 'undefined') return false;
  const normalized = String(token || '').trim().toLowerCase();
  if (!isValidCfAnalyticsToken(normalized)) return false;

  const existing = document.querySelector(`script[${CF_BEACON_SCRIPT_ATTR}="1"]`) as HTMLScriptElement | null;
  if (existing && activeToken === normalized) {
    return true;
  }
  if (existing) {
    removeInjectedCfBeaconScripts();
  }
  if (!document.head) return false;

  const script = document.createElement('script');
  script.defer = true;
  script.src = CF_BEACON_SCRIPT_URL;
  script.setAttribute('data-cf-beacon', JSON.stringify({ token: normalized, spa: true }));
  script.setAttribute(CF_BEACON_SCRIPT_ATTR, '1');
  document.head.appendChild(script);
  activeToken = normalized;
  return true;
}

export function syncAnalyticsForRoute(pathname?: string): boolean {
  if (typeof window === 'undefined') return false;
  const targetPath = pathname ?? window.location.pathname;
  const { enabled, token } = resolveAnalyticsConfig({ pathname: targetPath });
  if (!enabled || !token) {
    isolateAnalytics();
    return false;
  }
  return ensureCfBeaconLoaded(token);
}

/**
 * Retained as a no-op so existing public UI link handlers remain compatible;
 * Cloudflare Web Analytics operates cookie-lessly via beacon.min.js.
 */
export function trackEvent(
  _eventName: string,
  _props?: Record<string, string | number | boolean>,
): void {
  // No-op: custom event telemetry removed in favor of cookie-less Cloudflare Web Analytics
}

export function resetAnalyticsInternalStateForTests(): void {
  activeToken = '';
}
