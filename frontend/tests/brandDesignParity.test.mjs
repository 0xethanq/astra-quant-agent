/**
 * 现代金融旗舰风（OKX / Vercel 质感 + 小菲鹅冰川蓝点缀）与去落地页守卫测试。
 *
 * 锁定以下核心不变量，防止后续迭代发生品牌回退或材质漂移：
 * 1. 高对比黑白主控按钮 + 冰川蓝/闪电金克制品牌点缀 + 中性炭灰/纯白中性表面色阶
 * 2. 现代克制材质（卡片/侧栏/登录卡去 backdrop-filter、去翡翠炫光阴影、暗色画布与面板去除色彩渐变）
 * 3. 现代大圆角刻度（8 / 14 / 16 / 100px）且金融红绿/CVD 色盲令牌不被误改
 * 4. 品牌 SVG 标识与 AstraQuant 双色字标、ChartWorkstation 几何水印
 * 5. LandingView 与 locales/{zh,en}/landing.ts 已彻底移除，根路由 `/` 直达实盘工作台
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';

const FRONTEND = path.resolve(import.meta.dirname, '..');
const SRC = path.join(FRONTEND, 'src');

function collectSourceFiles(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) collectSourceFiles(full, out);
    else if (name.endsWith('.vue') || name.endsWith('.ts') || name.endsWith('.css')) out.push(full);
  }
  return out;
}

test('核心令牌严格对齐现代金融旗舰风（高对比单色主控 + 小菲鹅冰川蓝）色阶', () => {
  const tokens = readFileSync(path.join(SRC, 'styles', 'tokens.css'), 'utf8');
  const indexCss = readFileSync(path.join(SRC, 'styles', 'index.css'), 'utf8');

  // 暗色中性炭灰画布 + 高对比雪白主按钮 + 小菲鹅冰川蓝点缀
  for (const expected of [
    '--ds-color-brand: #6eb3f2;',
    '--ds-color-brand-deep: #4e9ae3;',
    '--ds-color-spark: #f7d052;',
    '--ds-color-bg-page: #0d0d0d;',
    '--ds-color-bg-surface-1: #141414;',
    '--ds-color-bg-sidebar: #111111;',
    '--ds-color-bg-surface-card: #171717;',
    '--ds-color-text-primary: #f5f5f5;',
    '--ds-color-text-description: #a3a3a3;',
    '--ds-color-border-subtle: rgba(255, 255, 255, 0.08);',
    '--ds-color-border-default: rgba(255, 255, 255, 0.14);',
    '--ds-panel-image: none;',
    '--ds-color-bg-selected: var(--ds-color-bg-surface-3);',
    '--ds-color-bg-surface-2: #1d1d1f;',
    '--ds-color-bg-surface-3: #252527;',
    '--ds-color-bg-surface-4: #303033;',
    '--ds-btn-primary-bg: #f3f6fa;',
    '--ds-btn-primary-text: #090c12;',
    '--ds-btn-primary-hover-bg: #ffffff;',
    '--grad-surface: none;',
    '--astra-brand-bg: rgba(110, 179, 242, 0.11);',
    '--astra-brand-line: var(--ds-color-border-strong);',
  ]) {
    assert.ok(tokens.includes(expected), `tokens.css 缺少预期暗色同步令牌: ${expected}`);
  }

  // 浅色纯白旗舰画布 + 纯黑主按钮 + 冰川蓝点缀
  for (const expected of [
    '--ds-color-brand: #2563c9;',
    '--ds-color-brand-deep: #1d4fb0;',
    '--ds-color-spark: #d9a014;',
    '--ds-color-bg-page: #ffffff;',
    '--ds-color-bg-surface-1: #ffffff;',
    '--ds-color-bg-surface-2: #f4f5f7;',
    '--ds-color-bg-surface-3: #eaedf1;',
    '--ds-btn-primary-bg: #0b0f17;',
    '--ds-btn-primary-hover-bg: #1e2533;',
  ]) {
    assert.ok(tokens.includes(expected), `tokens.css 缺少预期浅色同步令牌: ${expected}`);
  }

  // 旧品牌橙不得回潮
  assert.ok(!tokens.includes('#ff5e2b'), 'tokens.css 不得残留旧品牌橙 #ff5e2b');

  // 现代大圆角刻度（tokens.css + @theme index.css）
  assert.ok(tokens.includes('--ds-radius-sm: 8px;'));
  assert.ok(tokens.includes('--ds-radius-card: 14px;'));
  assert.ok(tokens.includes('--r-float: 16px;'));
  assert.ok(indexCss.includes('--radius-md: 8px;'));
  assert.ok(indexCss.includes('--radius-lg: 14px;'));
  assert.ok(indexCss.includes('--radius-xl: 16px;'));

  // 金融涨跌与 CVD 模式保持独立语义，不被品牌改色误伤
  assert.ok(tokens.includes('--astra-up: #48c78e;'));
  assert.ok(tokens.includes(":root[data-cvd='true']"));
  assert.ok(tokens.includes('--astra-up: #7aa6ff;'));
});

test('Inter 可变字体随站点加载，正文和标题共享中文回退字体', () => {
  const tokens = readFileSync(path.join(SRC, 'styles', 'tokens.css'), 'utf8');
  const html = readFileSync(path.join(FRONTEND, 'index.html'), 'utf8');
  assert.match(tokens, /@font-face\s*\{[^}]*font-family: 'Inter Variable';[^}]*font-weight: 100 900;[^}]*inter-latin-wght-normal\.woff2/);
  assert.match(tokens, /--ds-font-body:[^;]*'Inter Variable'[^;]*'PingFang SC'[^;]*'Microsoft YaHei'/);
  assert.ok(tokens.includes('--ds-font-display: var(--ds-font-body);'));
  assert.doesNotMatch(html, /fonts\.(googleapis|gstatic)\.com/);
});

test('AI 助手历史对话和输入区沿用全站面板底色，选中行使用统一选中色', () => {
  const admin = path.join(SRC, 'views', 'admin');
  const history = readFileSync(path.join(admin, 'agent', 'AgentSessionDrawer.vue'), 'utf8');
  const assistant = readFileSync(path.join(admin, 'AgentConsolePage.vue'), 'utf8');
  assert.match(history, /\.ag-sess-rail\s*\{[^}]*background-color:\s*var\(--ds-color-bg-surface-1\)/);
  assert.match(history, /\.ag-sess-row\.is-active\s*\{[^}]*background-color:\s*var\(--ds-color-bg-selected\)/);
  assert.match(assistant, /\.ag-composer\s*\{[^}]*background-color:\s*var\(--ds-color-bg-surface-card\)/);
  assert.match(assistant, /\.ag-starter-btn\s*\{[^}]*background:\s*var\(--ds-panel-image\),\s*var\(--surface-1\)/);
});

test('现代克制材质：卡片/侧栏/登录卡去除 backdrop-filter 与翡翠炫光阴影', () => {
  const components = readFileSync(path.join(SRC, 'styles', 'components.css'), 'utf8');
  const login = readFileSync(path.join(SRC, 'views', 'admin', 'LoginPage.vue'), 'utf8');
  const adminLayout = readFileSync(path.join(SRC, 'layouts', 'AdminLayout.vue'), 'utf8');
  const chart = readFileSync(path.join(SRC, 'components', 'dashboard', 'ChartWorkstation.vue'), 'utf8');

  assert.ok(!components.includes('16, 185, 129'), 'components.css 不得保留硬编码翡翠 RGB');
  assert.ok(!components.includes('--grad-surface'), 'components.css 不得再叠加表面材质渐变');
  assert.ok(!login.includes('.auth-page::before'), 'LoginPage 不得保留径向光晕伪元素');
  assert.ok(!login.includes('16, 185, 129'), 'LoginPage 不得保留翡翠发光阴影');
  assert.ok(!chart.includes('wm-emerald-glow'), 'ChartWorkstation 水印不得保留旧版翡翠光晕');

  const cardRule = components.match(/\.card,\s*\.dsh-card,\s*\.section\s*\{[\s\S]*?\}/)?.[0] || '';
  assert.ok(!cardRule.includes('backdrop-filter'), '.card 不得再启用 backdrop-filter 磨砂');
  const authCardRule = login.match(/\.auth-card\s*\{[\s\S]*?\}/)?.[0] || '';
  assert.ok(!authCardRule.includes('backdrop-filter'), '.auth-card 不得再启用 backdrop-filter 磨砂');
  const wbRailRule = adminLayout.match(/\.wb-rail\s*\{[\s\S]*?\}/)?.[0] || '';
  assert.ok(!wbRailRule.includes('backdrop-filter'), '.wb-rail 不得再启用 backdrop-filter 磨砂');
});

test('兄弟品牌图标、双色字标与主题元信息保持一致', () => {
  const favicon = readFileSync(path.join(FRONTEND, 'public', 'favicon.svg'), 'utf8');
  const components = readFileSync(path.join(SRC, 'styles', 'components.css'), 'utf8');
  const topBar = readFileSync(path.join(SRC, 'components', 'dashboard', 'TopBar.vue'), 'utf8');
  const adminLayout = readFileSync(path.join(SRC, 'layouts', 'AdminLayout.vue'), 'utf8');
  const indexHtml = readFileSync(path.join(FRONTEND, 'index.html'), 'utf8');
  const useTheme = readFileSync(path.join(SRC, 'composables', 'useTheme.ts'), 'utf8');

  assert.ok(
    favicon.includes('#0B0F17') &&
      favicon.includes('#253042') &&
      favicon.includes('#4E9AE3') &&
      favicon.includes('#89C8FF') &&
      favicon.includes('#F7D052'),
  );
  assert.ok(!favicon.includes('10b981') && !favicon.includes('34d399') && !favicon.includes('FF5E2B'));
  const settingsPopover = readFileSync(path.join(SRC, 'components', 'dashboard', 'SettingsPopover.vue'), 'utf8');
  assert.ok(topBar.includes('Astra<span class="text-[var(--ds-color-brand)]">Quant</span>'));
  assert.ok(settingsPopover.includes('OFFICIAL_REPO'), 'GitHub 仓库入口统一收口至 SettingsPopover');
  assert.ok(topBar.includes('aq-topbar') && topBar.includes("'is-scrolled': scrolled"), 'TopBar 需启用 ZCode 滚动磨砂玻璃态');
  assert.ok(!topBar.includes('border-b'), 'TopBar 不得再保留静态全宽分割线');
  assert.ok(components.includes('.aq-topbar') && components.includes('border-bottom: 1px solid transparent'), 'components.css 需定义无分割线顶栏基类');
  assert.ok(adminLayout.includes('Astra<span class="text-[var(--ds-color-brand)]">Quant</span>'));
  assert.ok(indexHtml.includes('<meta name="theme-color" content="#0d0d0d"'));
  assert.ok(indexHtml.includes('--surface-0: #0d0d0d;'));
  const boot = readFileSync(path.join(FRONTEND, 'public', 'boot.js'), 'utf8');
  for (const script of [boot, useTheme]) {
    assert.ok(script.includes("'light' ? '#ffffff' : '#0d0d0d'"));
  }
  assert.ok(useTheme.includes('colorScheme') && useTheme.includes('meta[name="theme-color"]'));
});

test('LandingView 与 landing 语言包已彻底移除，根路由 `/` 直达实盘矩阵', () => {
  assert.equal(existsSync(path.join(SRC, 'views', 'landing')), false, 'src/views/landing 必须删除');
  assert.equal(existsSync(path.join(SRC, 'locales', 'zh', 'landing.ts')), false, 'locales/zh/landing.ts 必须删除');
  assert.equal(existsSync(path.join(SRC, 'locales', 'en', 'landing.ts')), false, 'locales/en/landing.ts 必须删除');

  const router = readFileSync(path.join(SRC, 'router', 'public.ts'), 'utf8');
  assert.ok(!router.includes('LandingView'), 'router 不得再引用 LandingView');
  assert.match(router, /path:\s*'\/'[\s\S]*?DashboardLayout\.vue/);

  for (const file of collectSourceFiles(SRC)) {
    const content = readFileSync(file, 'utf8');
    assert.ok(!content.includes("t('landing."), `${path.relative(SRC, file)} 存在残留 landing.* 翻译键`);
  }
});

test('手机顶栏按剩余空间收起字标，保留版本切换和带无障碍名称的后台入口', () => {
  const bar = readFileSync(path.join(SRC, 'components/dashboard/TopBar.vue'), 'utf8');
  assert.match(bar, /\.desk-identity\s*\{[^}]*container-type:\s*inline-size/);
  assert.match(bar, /@container\s*\(max-width: \d+px\)\s*\{\s*\.desk-wordmark\s*\{\s*display: none/);
  assert.match(bar, /<EditionSwitcher compact/);
  assert.match(bar, /<RouterLink\s+to="\/admin"[^>]*:aria-label="t\('nav.actions.console'\)"/);
});

test('两种主题使用中性焦点线，输入区只保留外层焦点反馈', () => {
  const tokens = readFileSync(path.join(SRC, 'styles/tokens.css'), 'utf8');
  const base = readFileSync(path.join(SRC, 'styles/base.css'), 'utf8');
  const assistant = readFileSync(path.join(SRC, 'views/admin/AgentConsolePage.vue'), 'utf8');
  const focus = [...tokens.matchAll(/--ds-color-border-input-focus: #([\da-f]{6});/gi)];
  assert.equal(focus.length, 2);
  for (const [, color] of focus) {
    assert.equal(new Set(color.match(/../g)).size, 1);
  }
  assert.match(base, /:focus-visible\s*\{[^}]*outline: 2px solid var\(--ds-color-border-input-focus\)/);
  assert.match(assistant, /\.ag-composer:focus-within[^{]*\{[^}]*border-color: var\(--ds-color-border-input-focus\)/);
  assert.match(assistant, /\.ag-input\s*\{[^}]*box-shadow: none/);
});

test('助手任务卡仅显示标题，选中后完整预览，预算放在模型设置中', () => {
  const page = readFileSync(path.join(SRC, 'views/admin/AgentConsolePage.vue'), 'utf8');
  const starter = page.match(/<button[^>]*class="ag-starter-btn"[\s\S]*?<\/button>/)?.[0];
  assert.ok(starter);
  assert.match(starter, /@click="stagePrompt\([^"]*prompt: t\(sp\.key\)/);
  assert.doesNotMatch(starter, /\{\{\s*t\(sp\.key\)|sendMessage\(/);
  assert.match(page, /class="ag-staged-preview">\{\{ stagedContext\.prompt \}\}/);
  const settings = page.match(/<BaseDialog :open="showModelSettings"[\s\S]*?<\/BaseDialog>/)?.[0];
  assert.ok(settings?.includes('v-model.number="tokenBudget"'));
  assert.equal(page.match(/v-model\.number="tokenBudget"/g)?.length, 1);
});
