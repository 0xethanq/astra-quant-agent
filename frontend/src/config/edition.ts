import { reactive } from 'vue';

export type EditionVenue = 'okx' | 'gate' | 'binance';

export interface SiblingEditionItem {
  venue: EditionVenue;
  display_name: string;
  short_label: string;
  api_label: string;
  site_url: string;
  repo_url: string;
  tradeskill_url: string;
  current: boolean;
}

export interface EditionState {
  edition: EditionVenue;
  venue: EditionVenue;
  display_name: string;
  short_label: string;
  api_label: string;
  symbol_template: string;
  symbol_suffix: string;
  btc_symbol: string;
  requires_passphrase: boolean;
  supports_attached_tp_sl: boolean;
  env_modes: string[];
  site_url: string;
  repo_url: string;
  tradeskill_url: string;
  docs_guide_url: string;
  community_url: string;
  forum_url: string;
  rebates_url: string;
  strict_promo_mode: boolean;
  broker_code_configured: boolean;
  official_analytics_enabled: boolean;
  cf_analytics_token: string;
  sibling_editions: SiblingEditionItem[];
  loaded: boolean;
}

const EDITION_DEFAULTS: Record<EditionVenue, Omit<EditionState, 'loaded'>> = {
  okx: {
    edition: 'okx',
    venue: 'okx',
    display_name: 'OKX',
    short_label: 'OKX',
    api_label: 'OKX V5',
    symbol_template: '{base}-USDT-SWAP',
    symbol_suffix: '-USDT-SWAP',
    btc_symbol: 'BTC-USDT-SWAP',
    requires_passphrase: true,
    supports_attached_tp_sl: true,
    env_modes: ['demo', 'live'],
    site_url: 'https://okx.astraquant.top',
    repo_url: 'https://github.com/0xethanq/astra-quant-agent',
    tradeskill_url: 'https://tradeskill.si/exchanges/okx.html',
    docs_guide_url: 'https://tradeskill.si/guides/astraquant-v9-ai-assistant-and-control-plane-guide.html',
    community_url: 'https://community.astraquant.top',
    forum_url: 'https://forum.astraquant.top',
    rebates_url: 'https://tradeskill.si/rebates.html?venue=okx',
    strict_promo_mode: false,
    broker_code_configured: true,
    official_analytics_enabled: false,
    cf_analytics_token: '',
    sibling_editions: [],
  },
  gate: {
    edition: 'gate',
    venue: 'gate',
    display_name: 'Gate',
    short_label: 'Gate',
    api_label: 'Gate V4',
    symbol_template: '{base}_USDT',
    symbol_suffix: '_USDT',
    btc_symbol: 'BTC_USDT',
    requires_passphrase: false,
    supports_attached_tp_sl: false,
    env_modes: ['demo', 'live'],
    site_url: 'https://gate.astraquant.top',
    repo_url: 'https://github.com/0xethanq/astra-quant-gate',
    tradeskill_url: 'https://tradeskill.si/exchanges/gate.html',
    docs_guide_url: 'https://tradeskill.si/guides/astraquant-247-gate-ai-trading-bot.html',
    community_url: 'https://community.astraquant.top',
    forum_url: 'https://forum.astraquant.top',
    rebates_url: 'https://tradeskill.si/rebates.html?venue=gate',
    strict_promo_mode: false,
    broker_code_configured: false,
    official_analytics_enabled: false,
    cf_analytics_token: '',
    sibling_editions: [],
  },
  binance: {
    edition: 'binance',
    venue: 'binance',
    display_name: 'Binance',
    short_label: 'Binance',
    api_label: 'Binance USD\u24c8-M',
    symbol_template: '{base}USDT',
    symbol_suffix: 'USDT',
    btc_symbol: 'BTCUSDT',
    requires_passphrase: false,
    supports_attached_tp_sl: false,
    env_modes: ['demo', 'testnet', 'live'],
    site_url: 'https://bn.astraquant.top',
    repo_url: 'https://github.com/0xethanq/astra-quant-binance',
    tradeskill_url: 'https://tradeskill.si/exchanges/binance.html',
    docs_guide_url: 'https://tradeskill.si/guides/astraquant-247-binance-ai-trading-bot.html',
    community_url: 'https://community.astraquant.top',
    forum_url: 'https://forum.astraquant.top',
    rebates_url: 'https://tradeskill.si/rebates.html?venue=binance',
    strict_promo_mode: false,
    broker_code_configured: false,
    official_analytics_enabled: false,
    cf_analytics_token: '',
    sibling_editions: [],
  },
};

function resolveInitialEdition(): EditionVenue {
  const raw = String((import.meta as any)?.env?.VITE_ASTRA_EDITION || 'okx')
    .trim()
    .toLowerCase();
  if (raw === 'gate' || raw === 'binance' || raw === 'okx') {
    return raw;
  }
  return 'okx';
}

function resolveInitialAnalytics(): { enabled: boolean; token: string } {
  const env = (import.meta as any)?.env || {};
  const flag = String(env.VITE_ASTRA_OFFICIAL_BUILD || '0').trim().toLowerCase();
  const isOfficial = flag === '1' || flag === 'true' || flag === 'yes' || flag === 'on';
  const rawToken = String(env.VITE_CF_WEB_ANALYTICS_TOKEN || '').trim().toLowerCase();
  const validToken = /^[a-f0-9]{32}$/.test(rawToken) ? rawToken : '';
  if (!isOfficial || !validToken) {
    return { enabled: false, token: '' };
  }
  return { enabled: true, token: validToken };
}

const initialKey = resolveInitialEdition();
const initialAnalytics = resolveInitialAnalytics();
export const editionState: EditionState = reactive<EditionState>({
  ...EDITION_DEFAULTS[initialKey],
  official_analytics_enabled: initialAnalytics.enabled,
  cf_analytics_token: initialAnalytics.token,
  loaded: false,
});

let editionInflight: Promise<EditionState> | null = null;

function applyEditionPayload(payload: Partial<EditionState> | null | undefined) {
  if (!payload || typeof payload !== 'object') return;
  const venue = String(payload.venue || payload.edition || editionState.venue).trim().toLowerCase();
  if (venue === 'okx' || venue === 'gate' || venue === 'binance') {
    const base = EDITION_DEFAULTS[venue];
    Object.assign(editionState, base);
    editionState.edition = venue;
    editionState.venue = venue;
  }
  if (typeof payload.display_name === 'string' && payload.display_name) editionState.display_name = payload.display_name;
  if (typeof payload.short_label === 'string' && payload.short_label) editionState.short_label = payload.short_label;
  if (typeof payload.api_label === 'string' && payload.api_label) editionState.api_label = payload.api_label;
  if (typeof payload.symbol_template === 'string' && payload.symbol_template) editionState.symbol_template = payload.symbol_template;
  if (typeof payload.symbol_suffix === 'string' && payload.symbol_suffix) editionState.symbol_suffix = payload.symbol_suffix;
  if (typeof payload.btc_symbol === 'string' && payload.btc_symbol) editionState.btc_symbol = payload.btc_symbol;
  if (typeof payload.requires_passphrase === 'boolean') editionState.requires_passphrase = payload.requires_passphrase;
  if (typeof payload.supports_attached_tp_sl === 'boolean') editionState.supports_attached_tp_sl = payload.supports_attached_tp_sl;
  if (Array.isArray(payload.env_modes) && payload.env_modes.length) editionState.env_modes = payload.env_modes.map(String);
  if (typeof payload.site_url === 'string' && payload.site_url) editionState.site_url = payload.site_url;
  if (typeof payload.repo_url === 'string' && payload.repo_url) editionState.repo_url = payload.repo_url;
  if (typeof payload.tradeskill_url === 'string' && payload.tradeskill_url) editionState.tradeskill_url = payload.tradeskill_url;
  if (typeof payload.docs_guide_url === 'string' && payload.docs_guide_url) editionState.docs_guide_url = payload.docs_guide_url;
  if (typeof payload.community_url === 'string') editionState.community_url = payload.community_url;
  if (typeof payload.forum_url === 'string') editionState.forum_url = payload.forum_url;
  if (typeof payload.rebates_url === 'string') editionState.rebates_url = payload.rebates_url;
  if (typeof payload.strict_promo_mode === 'boolean') {
    editionState.strict_promo_mode = payload.strict_promo_mode;
    if (payload.strict_promo_mode) {
      editionState.community_url = '';
      editionState.forum_url = '';
    }
  }
  if (typeof payload.broker_code_configured === 'boolean') editionState.broker_code_configured = payload.broker_code_configured;
  const analyticsFlag = Boolean(payload.official_analytics_enabled);
  const rawToken = typeof payload.cf_analytics_token === 'string' ? payload.cf_analytics_token.trim().toLowerCase() : '';
  const validToken = /^[a-f0-9]{32}$/.test(rawToken) ? rawToken : '';
  editionState.official_analytics_enabled = analyticsFlag && Boolean(validToken);
  editionState.cf_analytics_token = editionState.official_analytics_enabled ? validToken : '';
  if (Array.isArray(payload.sibling_editions)) {
    editionState.sibling_editions = editionState.strict_promo_mode
      ? []
      : payload.sibling_editions
          .filter((item): item is SiblingEditionItem => Boolean(item && typeof item === 'object' && item.site_url))
          .map((item) => ({
            venue: (String(item.venue || 'okx').toLowerCase() as EditionVenue),
            display_name: String(item.display_name || item.venue || ''),
            short_label: String(item.short_label || item.display_name || item.venue || ''),
            api_label: String(item.api_label || item.display_name || ''),
            site_url: String(item.site_url || ''),
            repo_url: String(item.repo_url || ''),
            tradeskill_url: String(item.tradeskill_url || ''),
            current: Boolean(item.current),
          }));
  } else if (editionState.strict_promo_mode) {
    editionState.sibling_editions = [];
  }
}

export async function loadEdition(force = false): Promise<EditionState> {
  if (editionState.loaded && !force) return editionState;
  if (editionInflight && !force) return editionInflight;
  const fetchFn = typeof globalThis !== 'undefined' ? (globalThis as any).fetch : undefined;
  if (typeof fetchFn !== 'function') {
    editionState.loaded = true;
    return editionState;
  }
  const consumePrefetchedEdition = (): Promise<any> | null => {
    if (force || typeof window === 'undefined') return null;
    const bag = (window as any).__ASTRA_PREFETCH__;
    if (!bag || !bag.edition) return null;
    const fresh = typeof bag.ts === 'number' && Date.now() - bag.ts < 10_000;
    const promise = fresh ? bag.edition : null;
    bag.edition = null;
    return promise;
  };
  editionInflight = Promise.resolve()
    .then(async () => {
      const prefetched = consumePrefetchedEdition();
      const resp = prefetched ? await prefetched : null;
      return resp || fetchFn('/api/v1/system/edition');
    })
    .then(async (resp: any) => {
      if (resp && resp.ok) {
        const data = await resp.json();
        applyEditionPayload(data);
      }
    })
    .catch(() => {
      /* fail-soft to build-time edition defaults */
    })
    .finally(() => {
      editionState.loaded = true;
      editionInflight = null;
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new Event('astra:edition-changed'));
      }
    })
    .then(() => editionState);
  return editionInflight;
}
