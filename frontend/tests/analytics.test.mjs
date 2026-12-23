import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { registerHooks } from 'node:module';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !path.extname(specifier) &&
      context.parentURL
    ) {
      const parentDir = path.dirname(new URL(context.parentURL).pathname.replace(/^\/([A-Za-z]:)/, '$1'));
      const candidate = path.resolve(parentDir, `${specifier}.ts`);
      if (fs.existsSync(candidate)) {
        return nextResolve(`${specifier}.ts`, context);
      }
    }
    return nextResolve(specifier, context);
  },
});

const { editionState } = await import('../src/config/edition.ts');
const {
  CF_BEACON_SCRIPT_ATTR,
  CF_BEACON_SCRIPT_URL,
  isOfficialAnalyticsHost,
  isPublicAnalyticsPath,
  isValidCfAnalyticsToken,
  resetAnalyticsInternalStateForTests,
  resolveAnalyticsConfig,
  syncAnalyticsForRoute,
} = await import('../src/utils/analytics.ts');

const SRC_DIR = path.resolve('src');
const FAKE_TEST_CF_TOKEN = '0123456789abcdef0123456789abcdef';

function walkFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkFiles(full));
    else if (/\.(ts|vue|js|mjs)$/.test(entry.name)) out.push(full);
  }
  return out;
}

function createFakeDom({ protocol = 'https:', host = 'okx.astraquant.top', pathname = '/' } = {}) {
  const scripts = [];
  const head = {
    appendChild(node) {
      scripts.push(node);
      return node;
    },
  };
  const win = {
    location: {
      protocol,
      host,
      origin: `${protocol}//${host}`,
      hostname: host.split(':')[0],
      pathname,
    },
  };
  const doc = {
    head,
    createElement(tag) {
      const attrs = new Map();
      return {
        tagName: tag.toUpperCase(),
        defer: false,
        src: '',
        setAttribute: (k, v) => attrs.set(k, String(v)),
        getAttribute: (k) => attrs.get(k) ?? null,
        get parentNode() {
          return {
            removeChild(node) {
              const idx = scripts.indexOf(node);
              if (idx >= 0) scripts.splice(idx, 1);
            },
          };
        },
      };
    },
    querySelectorAll(selector) {
      if (selector === `script[${CF_BEACON_SCRIPT_ATTR}="1"]`) {
        return [...scripts];
      }
      return [];
    },
    querySelector(selector) {
      if (selector === `script[${CF_BEACON_SCRIPT_ATTR}="1"]`) {
        return scripts[0] ?? null;
      }
      return null;
    },
  };
  return { win, doc, scripts };
}

function withFakeBrowser(opts, fn) {
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  const { win, doc, scripts } = createFakeDom(opts);
  globalThis.window = win;
  globalThis.document = doc;
  resetAnalyticsInternalStateForTests();
  try {
    return fn({ win, doc, scripts });
  } finally {
    resetAnalyticsInternalStateForTests();
    globalThis.window = prevWindow;
    globalThis.document = prevDocument;
  }
}

test('旧 /t、sendBeacon、GA4 与同意弹窗/Cookie 清理逻辑均已彻底移除', () => {
  for (const file of walkFiles(SRC_DIR)) {
    const text = fs.readFileSync(file, 'utf8');
    assert.equal(text.includes('sendBeacon'), false, `${file} 不应再包含 sendBeacon`);
    assert.equal(/[`'"]\/t\?/.test(text), false, `${file} 不应再包含 /t? 上报`);
    assert.equal(text.includes('googletagmanager.com'), false, `${file} 不应再包含 googletagmanager`);
    assert.equal(text.includes('google-analytics.com'), false, `${file} 不应再包含 google-analytics`);
    assert.equal(text.includes('G-WBVDPCBK5K'), false, `${file} 不应硬编码旧 GA4 ID`);
  }
  assert.equal(fs.existsSync(path.join(SRC_DIR, 'components/dashboard/AnalyticsConsentBanner.vue')), false);
  assert.equal(fs.existsSync(path.join(SRC_DIR, 'composables/useAnalyticsConsent.ts')), false);
  const adminLayout = fs.readFileSync(path.join(SRC_DIR, 'layouts/AdminLayout.vue'), 'utf8');
  assert.equal(adminLayout.includes('analytics'), false, 'AdminLayout 不得引入或调用 analytics');
});

test('Cloudflare Token 与官方域名、公开路径白名单校验严格', () => {
  assert.equal(isValidCfAnalyticsToken(''), false);
  assert.equal(isValidCfAnalyticsToken('G-TEST123456'), false);
  assert.equal(isValidCfAnalyticsToken('xyz'), false);
  assert.equal(isValidCfAnalyticsToken(FAKE_TEST_CF_TOKEN), true);

  for (const host of ['astraquant.top', 'okx.astraquant.top', 'gate.astraquant.top', 'bn.astraquant.top', 'okx.astraquant.top:443']) {
    assert.equal(isOfficialAnalyticsHost(host), true, `官方域名应通过: ${host}`);
  }
  for (const host of ['localhost', '127.0.0.1:8080', 'evil.astraquant.top', 'astraquant.top.evil.com', 'okx.astraquant.top:8443', '']) {
    assert.equal(isOfficialAnalyticsHost(host), false, `非官方域名必须拒绝: ${host}`);
  }

  for (const p of ['/', '/decisions', '/news', '/review', '/ledger', '/docs', '/trading', '/factors', '/lab', '/history', '/doc']) {
    assert.equal(isPublicAnalyticsPath(p), true, `公开路径应允许: ${p}`);
  }
  for (const p of ['/admin', '/admin/agent', '/admin/login', '/login', '/api/v1/health', '/unknown']) {
    assert.equal(isPublicAnalyticsPath(p), false, `非公开/敏感路径必须拒绝: ${p}`);
  }
});

test('自托管、未配置或无效 Token 默认零统计（无任何脚本注入）', () => {
  withFakeBrowser({ host: 'selfhosted.example.com', pathname: '/' }, ({ scripts }) => {
    editionState.loaded = true;
    editionState.official_analytics_enabled = false;
    editionState.cf_analytics_token = '';
    assert.equal(syncAnalyticsForRoute('/'), false);
    assert.equal(scripts.length, 0);
  });

  withFakeBrowser({ host: 'okx.astraquant.top', pathname: '/' }, ({ scripts }) => {
    editionState.loaded = true;
    editionState.official_analytics_enabled = true;
    editionState.cf_analytics_token = 'not-a-valid-token';
    assert.equal(resolveAnalyticsConfig().enabled, false);
    assert.equal(syncAnalyticsForRoute('/'), false);
    assert.equal(scripts.length, 0);
  });
});

test('官方构建与官方域名公开页无弹窗直接加载 CF Beacon，切入敏感路由立即移除脚本', () => {
  withFakeBrowser({ host: 'okx.astraquant.top', pathname: '/' }, ({ scripts, win }) => {
    editionState.loaded = true;
    editionState.official_analytics_enabled = true;
    editionState.cf_analytics_token = FAKE_TEST_CF_TOKEN;

    assert.equal(syncAnalyticsForRoute('/'), true);
    assert.equal(scripts.length, 1);
    assert.equal(scripts[0].src, CF_BEACON_SCRIPT_URL);
    assert.equal(scripts[0].defer, true);
    assert.deepEqual(JSON.parse(scripts[0].getAttribute('data-cf-beacon')), {
      token: FAKE_TEST_CF_TOKEN,
      spa: true,
    });

    // SPA 切换到公开页 /docs：复用已注入脚本不重复插入
    win.location.pathname = '/docs';
    assert.equal(syncAnalyticsForRoute('/docs'), true);
    assert.equal(scripts.length, 1);

    // SPA 切入敏感路由 /admin/login、/admin/agent、/login、/api/v1/health：必须立即移除注入脚本
    for (const sensitive of ['/admin/login', '/admin/agent', '/login', '/api/v1/health']) {
      win.location.pathname = sensitive;
      assert.equal(syncAnalyticsForRoute(sensitive), false);
      assert.equal(scripts.length, 0, `${sensitive} 必须移除 CF Beacon 脚本`);
    }

    // 返回公开页 /review 后恢复注入
    win.location.pathname = '/review';
    assert.equal(syncAnalyticsForRoute('/review'), true);
    assert.equal(scripts.length, 1);
  });
});
