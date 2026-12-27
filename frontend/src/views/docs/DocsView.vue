<script setup lang="ts">
import { usePublicLinks } from '../../composables/usePublicLinks';
import PublicIntro from '../../components/dashboard/PublicIntro.vue';
/**
 * DocsView.vue · AstraQuant 系统文档与使用教程
 * 包含：双轨工作台布局、左侧目录索引 (TOC) 与滚动高亮、图集放大预览灯箱，
 * 覆盖公开大屏、AI 助手控制台、6 标签策略配置与工作台、智能路由与分批止盈、安全隔离及部署排障。
 */
import { computed, ref, onMounted, onUnmounted, onBeforeUnmount, watch } from 'vue';
import { editionState } from '../../config/edition';
import { useModalFocus } from '../../composables/useModalFocus';
import { useRouter } from 'vue-router';
import {
  ShieldCheck,
  Cpu,
  ArrowLeft,
  Terminal,
  Brain,
  TrendingUp,
  Layers,
  Lock,
  ChevronRight,
  Menu,
  X,
  Server,
  BookOpen,
  Github,
  Scale,
  SlidersHorizontal,
  ExternalLink,
} from 'lucide-vue-next';
import {
  APP_VERSION,
  APP_NAME,
  OFFICIAL_REPO,
  SKILLHUB_SITE,
  SKILLHUB_REPO,
} from '../../config/version';
import { useI18n } from '../../composables/useI18n';
import { trackEvent } from '../../utils/analytics';

const router = useRouter();
const { t } = useI18n();

const activeSection = ref('overview');
const mobileMenuOpen = ref(false);
const scrolled = ref(false);
const zoomImage = ref<string | null>(null);
const zoomPanel = ref<HTMLElement | null>(null);
function openZoom(ev: MouseEvent, fallback: string) {
  const btn = ev.currentTarget as HTMLElement | null;
  const img = btn?.querySelector('img') as HTMLImageElement | null;
  zoomImage.value = img?.currentSrc || img?.src || fallback;
}
const { sync: syncZoomFocus, release: releaseZoomFocus } = useModalFocus(
  zoomPanel,
  () => { zoomImage.value = null; },
);
watch(() => Boolean(zoomImage.value), syncZoomFocus);
onBeforeUnmount(releaseZoomFocus);

const repoHref = computed(() => editionState.repo_url || OFFICIAL_REPO);
const skillsHref = computed(() => editionState.tradeskill_url || SKILLHUB_SITE);
const guideHref = computed(() => editionState.docs_guide_url || '');
const siblingEditions = computed(() =>
  editionState.strict_promo_mode || editionState.sibling_editions.length <= 1
    ? []
    : editionState.sibling_editions,
);
const repoSlug = computed(() => {
  try {
    const parts = new URL(repoHref.value).pathname.split('/').filter(Boolean);
    return parts[parts.length - 1] || 'astra-quant-agent';
  } catch {
    return 'astra-quant-agent';
  }
});
const sections = computed(() => [
  { id: 'overview', title: t('docs.chapters.overview'), icon: TrendingUp },
  { id: 'dashboard', title: t('docs.chapters.dashboard'), icon: Terminal },
  { id: 'agent_console', title: t('docs.chapters.agent_console'), icon: Brain },
  { id: 'strategy_center', title: t('docs.chapters.strategy_center'), icon: SlidersHorizontal },
  { id: 'llm_council', title: t('docs.chapters.llm_council'), icon: Cpu },
  { id: 'security_okx', title: t('docs.chapters.security_okx', undefined, { api: editionState.api_label }), icon: ShieldCheck },
  { id: 'notify_backup', title: t('docs.chapters.notify_backup'), icon: Layers },
  { id: 'deployment', title: t('docs.chapters.deployment'), icon: Server },
  { id: 'license_rider', title: t('docs.chapters.license_rider'), icon: Scale },
  { id: 'faq', title: t('docs.chapters.faq'), icon: BookOpen },
]);

function scrollToSection(id: string) {
  activeSection.value = id;
  mobileMenuOpen.value = false;
  const el = document.getElementById(id);
  if (el) {
    // base.css 的 prefers-reduced-motion 只能关掉 CSS 滚动，
    // 关不掉 JS 的 behavior:'smooth' —— 前庭敏感用户仍会被强制平滑滚动。
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false;
    el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
  }
}

function onScroll() {
  scrolled.value = typeof window !== 'undefined' && window.scrollY > 0;
  const scrollPos = window.scrollY + 120;
  for (let i = sections.value.length - 1; i >= 0; i--) {
    const el = document.getElementById(sections.value[i].id);
    if (el && el.offsetTop <= scrollPos) {
      activeSection.value = sections.value[i].id;
      break;
    }
  }
}

const menuPanel = ref<HTMLElement | null>(null);
const { sync: syncMenuFocus, release: releaseMenuFocus } = useModalFocus(
  menuPanel,
  () => { mobileMenuOpen.value = false; },
);
watch(mobileMenuOpen, syncMenuFocus);
onBeforeUnmount(releaseMenuFocus);

function closeDesktopMenu() {
  if (window.innerWidth >= 640) mobileMenuOpen.value = false;
}

onMounted(() => {
  onScroll();
  window.addEventListener('resize', closeDesktopMenu);
  window.addEventListener('scroll', onScroll, { passive: true });
});

onUnmounted(() => {
  window.removeEventListener('scroll', onScroll);
  window.removeEventListener('resize', closeDesktopMenu);
});
const { publicHref, externalClick } = usePublicLinks();
</script>

<template>
  <div class="min-h-screen font-sans selection:bg-[var(--ds-color-brand)] selection:text-white" style="background-color: var(--surface-0); color: var(--ink-1);">
    <!-- Top Header Navigation -->
    <header
      class="sticky top-0 z-[var(--z-header)] aq-topbar px-4 sm:px-6 min-h-16 sm:min-h-[72px] flex items-center justify-between"
      :class="{ 'is-scrolled': scrolled }"
    >
      <div class="flex items-center gap-3 min-w-0">
        <button type="button"
          @click="router.push('/')"
          class="btn btn-quiet h-8 px-2.5 text-xs font-medium cursor-pointer inline-flex items-center gap-1.5 rounded-md"
          :title="t('docs.backTerminal')"
        >
          <ArrowLeft class="w-3.5 h-3.5" />
          <span class="hidden sm:inline">{{ t('docs.backTerminalShort') }}</span>
        </button>
        <div class="flex items-center gap-2.5 min-w-0">
          <img src="/favicon.svg" alt="" class="h-8 w-8 sm:h-9 sm:w-9 rounded-lg shrink-0" />
          <h1 class="font-bold text-base sm:text-lg tracking-[-0.02em] shrink-0 whitespace-nowrap text-[var(--ink-strong)]">
            {{ APP_NAME }}
          </h1>
          <span class="hidden md:inline font-mono text-3xs text-[var(--ink-3)]">
            {{ t('docs.versionSubtitle', undefined, { version: APP_VERSION }) }}
          </span>
        </div>
      </div>

      <div class="flex items-center space-x-2 shrink-0">
        <button type="button"
          @click="mobileMenuOpen = !mobileMenuOpen"
          class="sm:hidden btn btn-quiet btn-icon h-7 w-7 cursor-pointer rounded-md"
          :title="t('docs.tocBtn')"
          :aria-label="t('docs.tocBtn')"
          :aria-expanded="mobileMenuOpen"
          :aria-controls="'docs-mobile-drawer'"
        >
          <Menu v-if="!mobileMenuOpen" class="w-3.5 h-3.5" />
          <X v-else class="w-3.5 h-3.5" />
        </button>

        <button type="button"
          @click="router.push('/admin')"
          class="hidden sm:inline-flex btn btn-ghost h-7 px-3 text-xs font-medium cursor-pointer items-center gap-1.5 rounded-md border-[var(--line-1)] hover:border-[var(--line-2)]"
        >
          <Lock class="w-3.5 h-3.5 text-[var(--ink-2)]" />
          <span>{{ t('docs.consoleShort') }}</span>
        </button>

        <a
          :href="repoHref"
          target="_blank"
          rel="noopener noreferrer"
          class="btn btn-primary h-7 px-3 text-xs font-medium inline-flex items-center gap-1.5 rounded-md"
        >
          <Github class="w-3.5 h-3.5" aria-hidden="true" />
          <span class="hidden sm:inline">GitHub</span>
          <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
        </a>
      </div>
    </header>
    <PublicIntro />

    <!-- Mobile TOC Backdrop Overlay -->
    <div
      v-if="mobileMenuOpen"
      class="fixed inset-0 bg-black/60 z-40 sm:hidden"
      @click="mobileMenuOpen = false"
    />

    <!-- Main Container -->
    <div class="max-w-7xl mx-auto px-4 sm:px-6 py-6 sm:py-8 flex gap-8">
      <!-- Left Sticky Sidebar (TOC) -->
      <aside
        id="docs-mobile-drawer"
        ref="menuPanel"
        :role="mobileMenuOpen ? 'dialog' : undefined"
        :aria-modal="mobileMenuOpen || undefined"
        :aria-label="t('docs.tocBtn')"
        tabindex="-1"
        class="w-64 sm:w-48 lg:w-64 shrink-0 fixed top-16 bottom-0 left-0 z-50 sm:z-30 sm:bg-transparent p-4 sm:p-0 border-r sm:border-r-0 transition-transform duration-200 sm:translate-x-0 sm:sticky sm:top-20 sm:h-[calc(100vh-6rem)] overflow-y-auto"
        :class="mobileMenuOpen ? 'translate-x-0 bg-[var(--surface-1)]' : '-translate-x-full sm:translate-x-0 invisible sm:visible'"
        style="border-color: var(--line-1);"
      >
        <div class="flex items-center justify-between mb-3 px-2">
          <div class="text-3xs font-bold uppercase tracking-wider text-[var(--ink-3)]">
            {{ t('docs.tocBtn') }} (TOC)
          </div>
          <button type="button"
            @click="mobileMenuOpen = false"
            class="sm:hidden btn btn-quiet btn-icon h-6 w-6"
            :title="t('docs.closeToc')"
            :aria-label="t('docs.closeToc')"
          >
            <X class="w-3.5 h-3.5" />
          </button>
        </div>
        <nav class="space-y-1">
          <button type="button"
            v-for="s in sections"
            :key="s.id"
            @click="scrollToSection(s.id)"
            :aria-current="activeSection === s.id ? 'location' : undefined"
            class="w-full text-left px-3 py-2 rounded-md text-xs font-medium transition-colors flex items-center justify-between group cursor-pointer border"
            :style="activeSection === s.id
              ? { backgroundColor: 'var(--surface-2)', color: 'var(--ink-strong)', borderColor: 'var(--line-2)', fontWeight: 'bold' }
              : { backgroundColor: 'transparent', borderColor: 'transparent', color: 'var(--ink-2)' }"
          >
            <div class="flex items-center space-x-2.5 truncate" :title="s.title">
              <component :is="s.icon" class="w-3.5 h-3.5 shrink-0 transition-colors" :class="activeSection === s.id ? 'text-[var(--ink-strong)]' : 'opacity-70 group-hover:opacity-100'" />
              <span class="leading-relaxed whitespace-normal">{{ s.title }}</span>
            </div>
            <ChevronRight class="w-3 h-3 transition-opacity" :class="activeSection === s.id ? 'opacity-100 text-[var(--ink-strong)]' : 'opacity-0 group-hover:opacity-100'" />
          </button>
        </nav>
      </aside>

      <!-- Right Content Area -->
      <main class="min-w-0 flex-1 max-w-4xl space-y-10 pb-24">
        <!-- Chapter 01 -->
        <section id="overview" class="space-y-4 pt-2 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">01</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c1.heading') }}</h2>
          </div>

          <p class="text-sm sm:text-base leading-body font-sans text-[var(--ink-2)]">
            <strong>AstraQuant</strong> {{ t('docs.c1.introPre') }} <strong>{{ t('docs.c1.introTitle', undefined, { venue: editionState.display_name }) }}</strong>{{ t('docs.c1.introMid', undefined, { api: editionState.api_label }) }}<code>ASTRA_TIMEZONE</code>{{ t('docs.c1.introPost') }}
          </p>

          <div class="grid grid-cols-1 lg:grid-cols-2 gap-3 pt-2">
            <div class="dsh-card-sub p-4 space-y-2">
              <div class="flex items-center space-x-2 text-xs font-bold text-[var(--up)]">
                <TrendingUp class="w-4 h-4" />
                <span>{{ t('docs.c1.card1Title') }}</span>
              </div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                <code>market_radar.py</code> {{ t('docs.c1.card1Post') }}
              </p>
            </div>
            <div class="dsh-card-sub p-4 space-y-2">
              <div class="flex items-center space-x-2 text-xs font-bold text-[var(--ds-color-brand)]">
                <Brain class="w-4 h-4" />
                <span>{{ t('docs.c1.card2Title') }}</span>
              </div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                {{ t('docs.c1.card2Body') }}
              </p>
            </div>
            <div class="dsh-card-sub p-4 space-y-2">
              <div class="flex items-center space-x-2 text-xs font-bold text-[var(--ink-strong)]">
                <ShieldCheck class="w-4 h-4" />
                <span>{{ t('docs.c1.card3Title') }}</span>
              </div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                {{ t('docs.c1.card3Body') }}
              </p>
            </div>
            <div class="dsh-card-sub p-4 space-y-2">
              <div class="flex items-center space-x-2 text-xs font-bold text-[var(--ink-strong)]">
                <SlidersHorizontal class="w-4 h-4" />
                <span>{{ t('docs.c1.card4Title') }}</span>
              </div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                {{ t('docs.c1.card4Pre') }} <code>/admin/agent</code> {{ t('docs.c1.card4Post') }}
              </p>
            </div>
          </div>

          <div class="dsh-card p-3 space-y-2">
            <button type="button"
              @click="openZoom($event, '/images/v920_dashboard.png')"
              class="block w-full text-left cursor-zoom-in group"
              :title="t('docs.zoomHint')"
            >
              <img
                src="/images/v920_dashboard.png"
                :alt="t('docs.c1.fig1Alt')"
                decoding="async"
                fetchpriority="high"
                class="w-full rounded-xs"
              />
            </button>
            <div class="flex items-center justify-between text-3xs text-[var(--ink-3)] px-1">
              <span>{{ t('docs.c1.fig1Caption') }}</span>
              <span class="font-mono">{{ t('docs.zoomHint') }}</span>
            </div>
          </div>
        </section>

        <!-- Chapter 02 -->
        <section id="dashboard" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">02</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c2.heading') }}</h2>
          </div>

          <p class="text-sm sm:text-base leading-body text-[var(--ink-2)]">
            {{ t('docs.c2.introPre') }}<code>/</code>, <code>/decisions</code>, <code>/news</code>, <code>/review</code>, <code>/ledger</code>, <code>/docs</code>{{ t('docs.c2.introPost') }}
          </p>

          <ul class="space-y-2 text-sm text-[var(--ink-2)] list-disc pl-5 leading-body">
            <li><strong>{{ t('docs.c2.item1Label') }} (<code>/</code>)</strong>: {{ t('docs.c2.item1Pre') }}<code>TP1 / TP2</code>{{ t('docs.c2.item1Post') }}</li>
            <li><strong>{{ t('docs.c2.item2Label') }} (<code>/decisions</code>)</strong>: {{ t('docs.c2.item2Body') }}</li>
            <li><strong>{{ t('docs.c2.item3Label') }} (<code>/review</code>)</strong>: {{ t('docs.c2.item3Body') }}</li>
            <li><strong>{{ t('docs.c2.item4Label') }} (<code>/ledger</code>) {{ t('docs.c2.item4And') }} {{ t('docs.c2.item4News') }} (<code>/news</code>)</strong>: {{ t('docs.c2.item4Pre') }} <code>AI_CLOSE</code>, <code>TIME_BREAKEVEN</code>, <code>TP1</code>{{ t('docs.c2.item4Post', undefined, { venue: editionState.display_name }) }}</li>
          </ul>

          <div class="grid grid-cols-1 md:grid-cols-2 gap-3 pt-1">
            <div class="dsh-card p-3 space-y-2">
              <button type="button"
                @click="openZoom($event, '/images/v920_decisions.png')"
                class="block w-full text-left cursor-zoom-in"
                :title="t('docs.zoomHint')"
              >
                <img
                  src="/images/v920_decisions.png"
                  :alt="t('docs.c2.fig2Alt')"
                  loading="lazy"
                  decoding="async"
                  class="w-full rounded-xs"
                />
              </button>
              <div class="text-3xs text-[var(--ink-3)]">{{ t('docs.c2.fig2Caption') }}</div>
            </div>
            <div class="dsh-card p-3 space-y-2">
              <button type="button"
                @click="openZoom($event, '/images/v920_cot_drawer.png')"
                class="block w-full text-left cursor-zoom-in"
                :title="t('docs.zoomHint')"
              >
                <img
                  src="/images/v920_cot_drawer.png"
                  :alt="t('docs.c2.fig3Alt')"
                  loading="lazy"
                  decoding="async"
                  class="w-full rounded-xs"
                />
              </button>
              <div class="text-3xs text-[var(--ink-3)]">{{ t('docs.c2.fig3Caption') }}</div>
            </div>
            <div class="dsh-card p-3 space-y-2">
              <button type="button"
                @click="openZoom($event, '/images/v920_review.png')"
                class="block w-full text-left cursor-zoom-in"
                :title="t('docs.zoomHint')"
              >
                <img
                  src="/images/v920_review.png"
                  :alt="t('docs.c2.fig4Alt')"
                  loading="lazy"
                  decoding="async"
                  class="w-full rounded-xs"
                />
              </button>
              <div class="text-3xs text-[var(--ink-3)]">{{ t('docs.c2.fig4Caption') }}</div>
            </div>
            <div class="dsh-card p-3 space-y-2">
              <button type="button"
                @click="openZoom($event, '/images/v920_ledger.png')"
                class="block w-full text-left cursor-zoom-in"
                :title="t('docs.zoomHint')"
              >
                <img
                  src="/images/v920_ledger.png"
                  :alt="t('docs.c2.fig5Alt')"
                  loading="lazy"
                  decoding="async"
                  class="w-full rounded-xs"
                />
              </button>
              <div class="text-3xs text-[var(--ink-3)]">{{ t('docs.c2.fig5Caption') }}</div>
            </div>
          </div>
        </section>

        <!-- Chapter 03 -->
        <section id="agent_console" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">03</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c3.heading') }}</h2>
          </div>

          <p class="text-sm sm:text-base leading-body text-[var(--ink-2)]">
            {{ t('docs.c3.introPre') }} <strong>{{ t('docs.c3.introLabel') }}</strong> (<code>/admin/agent</code>) {{ t('docs.c3.introPost') }}
          </p>

          <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div class="dsh-card-sub p-4 space-y-1.5">
              <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c3.card1Title') }}</div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                {{ t('docs.c3.card1Body') }}
              </p>
            </div>
            <div class="dsh-card-sub p-4 space-y-1.5">
              <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c3.card2Title') }}</div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                {{ t('docs.c3.card2Body') }}
              </p>
            </div>
            <div class="dsh-card-sub p-4 space-y-1.5">
              <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c3.card3Title') }}</div>
              <p class="text-xs text-[var(--ink-2)] leading-body">
                {{ t('docs.c3.card3Body') }}
              </p>
            </div>
          </div>

          <div class="dsh-card-sub p-4 space-y-2 border-l-4 border-[var(--ds-color-brand)]">
            <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c3.boundaryTitle') }}</div>
            <p class="text-xs text-[var(--ink-2)] leading-body">
              {{ t('docs.c3.boundaryBody') }}
            </p>
          </div>

          <div class="dsh-card p-3 space-y-2">
            <button type="button"
              @click="openZoom($event, '/images/v920_admin_agent.png')"
              class="block w-full text-left cursor-zoom-in"
              :title="t('docs.zoomHint')"
            >
              <img
                src="/images/v920_admin_agent.png"
                :alt="t('docs.c3.fig6Alt')"
                loading="lazy"
                decoding="async"
                class="w-full rounded-xs"
              />
            </button>
            <div class="flex items-center justify-between text-3xs text-[var(--ink-3)] px-1">
              <span>{{ t('docs.c3.fig6Caption') }}</span>
              <span class="font-mono">{{ t('docs.zoomHint') }}</span>
            </div>
          </div>
        </section>

        <section id="strategy_center" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">04</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c4.heading') }}</h2>
          </div>

          <p class="text-sm sm:text-base leading-body text-[var(--ink-2)]">
            {{ t('docs.c4.introPre') }} <strong>{{ t('docs.c4.introLabel') }}</strong> (<code>/admin/strategy</code>) {{ t('docs.c4.introPost') }}
          </p>

          <div class="dsh-card-sub p-4 space-y-2">
            <h3 class="text-sm font-bold text-[var(--ink-strong)]">{{ t('docs.c4.starterTitle') }}</h3>
            <ol class="list-decimal pl-4 space-y-2 text-sm leading-body text-[var(--ink-2)]">
              <li>{{ t('docs.c4.starterImport') }}</li>
              <li>{{ t('docs.c4.starterSignal') }}</li>
              <li>{{ t('docs.c4.starterReview') }}</li>
            </ol>
          </div>

          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div class="dsh-card-sub p-4 space-y-2">
              <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c4.orderTitle') }}</div>
              <ul class="text-3xs text-[var(--ink-2)] space-y-1 list-disc pl-4 leading-body">
                <li><strong>{{ t('docs.c4.orderLimitLabel') }} (<code>limit</code>)</strong>: {{ t('docs.c4.orderLimitBody') }}</li>
                <li><strong>{{ t('docs.c4.orderMarketLabel') }} (<code>market</code>)</strong>: {{ t('docs.c4.orderMarketBody') }}</li>
                <li><strong>{{ t('docs.c4.orderSmartLabel') }} (<code>smart</code>)</strong>: {{ t('docs.c4.orderSmartPre') }} <code>0.15</code> {{ t('docs.c4.orderSmartPost') }}</li>
              </ul>
            </div>
            <div class="dsh-card-sub p-4 space-y-2">
              <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c4.scaleTitle') }}</div>
              <ul class="text-3xs text-[var(--ink-2)] space-y-1 list-disc pl-4 leading-body">
                <li>{{ t('docs.c4.scaleItem1Pre', undefined, { venue: editionState.display_name }) }} <strong>TP1</strong> {{ t('docs.c4.scaleItem1Post') }}</li>
                <li>{{ t('docs.c4.scaleItem2Pre') }} <strong>{{ t('docs.c4.scaleItem2Highlight') }}</strong> {{ t('docs.c4.scaleItem2Mid') }} <strong>{{ t('docs.c4.scaleItem2Bold') }}</strong>{{ t('docs.c4.scaleItem2Post') }}</li>
              </ul>
            </div>
          </div>

          <div class="dsh-card-sub p-4 space-y-2">
            <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c4.presetsTitle') }}</div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-4 pt-2 border-t border-[var(--line-1)] text-3xs text-[var(--ink-2)]">
              <div class="space-y-1">
                <div class="font-bold text-[var(--ink-strong)]">{{ t('docs.c4.consTitle') }}</div>
                <p>{{ t('docs.c4.consBody') }}</p>
              </div>
              <div class="border-l-2 border-[var(--ds-color-brand)] pl-3 space-y-1">
                <div class="font-bold text-[var(--ds-color-brand)]">{{ t('docs.c4.balTitle') }}</div>
                <p>{{ t('docs.c4.balBody') }}</p>
              </div>
              <div class="space-y-1">
                <div class="font-bold text-[var(--ink-strong)]">{{ t('docs.c4.aggTitle') }}</div>
                <p>{{ t('docs.c4.aggBody') }}</p>
              </div>
            </div>
          </div>

          <div class="dsh-card p-3 space-y-2">
            <button type="button"
              @click="openZoom($event, '/images/v920_admin_strategy.png')"
              class="block w-full text-left cursor-zoom-in"
              :title="t('docs.zoomHint')"
            >
              <img
                src="/images/v920_admin_strategy.png"
                :alt="t('docs.c4.fig7Alt')"
                loading="lazy"
                decoding="async"
                class="w-full rounded-xs"
              />
            </button>
            <div class="flex items-center justify-between text-3xs text-[var(--ink-3)] px-1">
              <span>{{ t('docs.c4.fig7Caption') }}</span>
              <span class="font-mono">{{ t('docs.zoomHint') }}</span>
            </div>
          </div>
        </section>

        <!-- Chapter 05 -->
        <section id="llm_council" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">05</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c5.heading') }}</h2>
          </div>

          <p class="text-sm sm:text-base leading-body text-[var(--ink-2)]">
            {{ t('docs.c5.introPre') }} <strong>{{ t('docs.c5.introLabel') }}</strong> (<code>/admin/llm</code>) {{ t('docs.c5.introPost') }}
          </p>

          <ul class="space-y-2 text-sm text-[var(--ink-2)] list-disc pl-5 leading-body">
            <li><strong>{{ t('docs.c5.item1Label') }}</strong>: {{ t('docs.c5.item1Pre') }}<code>reasoning_effort</code>{{ t('docs.c5.item1Post') }}</li>
            <li><strong>{{ t('docs.c5.item2Label') }}</strong>: {{ t('docs.c5.item2Body') }}</li>
            <li><strong>{{ t('docs.c5.item3Label') }}</strong>: {{ t('docs.c5.item3Pre') }} <code>/admin/strategy/council</code> {{ t('docs.c5.item3Post') }}</li>
            <li><strong>{{ t('docs.c5.item4Label') }}</strong>: {{ t('docs.c5.item4Body') }}</li>
          </ul>
        </section>

        <!-- Chapter 06 -->
        <section id="security_okx" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">06</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c6.heading', undefined, { api: editionState.api_label }) }}</h2>
          </div>

          <div class="dsh-card-sub p-4 space-y-2">
            <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c6.stepTitle') }}</div>
            <ol class="text-3xs text-[var(--ink-2)] list-decimal pl-4 space-y-1.5 leading-body">
              <li>{{ t('docs.c6.step1Body', undefined, { venue: editionState.display_name }) }}</li>
              <li>{{ t('docs.c6.step2Prefix') }} <code>/admin/account</code> (<strong>{{ t('docs.c6.step2Label') }}</strong>), {{ t('docs.c6.step2Select') }} <code>LIVE</code>, {{ t('docs.c6.step2Enter') }} {{ editionState.requires_passphrase ? 'API Key / Secret Key / Passphrase' : 'API Key / Secret Key' }} {{ t('docs.c6.step2Test') }}</li>
              <li>{{ t('docs.c6.step3Pre') }} <code>/admin/agent</code> {{ t('docs.c6.step3Mid') }} <code>/review</code> {{ t('docs.c6.step3Post') }}</li>
            </ol>
          </div>

          <div class="dsh-card-sub p-4 space-y-1.5">
            <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c6.secretTitle') }}</div>
            <p class="text-xs text-[var(--ink-2)] leading-body">
              {{ t('docs.c6.secretPre') }}<code>0600</code>{{ t('docs.c6.secretMid') }} <strong>{{ t('docs.c6.secretLabel') }}</strong> (<code>/admin/logs</code>){{ t('docs.c6.secretPost') }}
            </p>
          </div>
        </section>

        <!-- Chapter 07 -->
        <section id="notify_backup" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">07</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c7.heading') }}</h2>
          </div>

          <ul class="space-y-2 text-sm text-[var(--ink-2)] list-disc pl-5 leading-body">
            <li><strong>{{ t('docs.c7.item1Label') }} (<code>/admin/notify</code>)</strong>: {{ t('docs.c7.item1Body') }}</li>
            <li><strong>{{ t('docs.c7.item2Label') }} (<code>/admin/system</code>)</strong>: {{ t('docs.c7.item2Body') }}</li>
            <li><strong>{{ t('docs.c7.item3Label') }} (<code>/admin/system/accounts</code> / <code>/admin/system/version</code>)</strong>: {{ t('docs.c7.item3Body') }}</li>
          </ul>
        </section>

        <!-- Chapter 08 -->
        <section id="deployment" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">08</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c8.heading') }}</h2>
          </div>

          <p class="text-sm sm:text-base leading-body text-[var(--ink-2)]">
            {{ t('docs.c8.introPre') }} <code>docker-compose.yml</code> {{ t('docs.c8.introMid') }}
          </p>

          <pre tabindex="0" class="p-4 rounded-lg text-3xs font-mono leading-relaxed overflow-x-auto border bg-[var(--surface-1)] border-[var(--line-1)] text-[var(--ink-1)]"><code>git clone {{ repoHref }}.git
cd {{ repoSlug }}
cp backend/env.example backend/.env &amp;&amp; chmod 600 backend/.env
docker compose up -d --build
curl -sS http://127.0.0.1:8080/api/v1/health</code></pre>

          <div class="dsh-card-sub p-4 space-y-2">
            <div class="text-xs font-bold text-[var(--ink-strong)]">{{ t('docs.c8.checkTitle') }}</div>
            <ul class="text-3xs text-[var(--ink-2)] space-y-1 list-disc pl-4 leading-body">
              <li>{{ t('docs.c8.check1Pre') }} <code>backend/.env</code> {{ t('docs.c8.check1Mid') }} <strong>{{ t('docs.c8.check1Strong') }}</strong> {{ t('docs.c8.check1Post') }}</li>
              <li>{{ t('docs.c8.check2Body', undefined, { venue: editionState.display_name }) }}</li>
              <li>{{ t('docs.c8.check3Pre') }} <code>/api/*</code> {{ t('docs.c8.check3Post') }}</li>
            </ul>
          </div>
        </section>

        <!-- Chapter 09 -->
        <section id="license_rider" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">09</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c9.heading') }}</h2>
          </div>

          <div class="dsh-card-sub p-4 space-y-2 text-xs text-[var(--ink-2)] leading-body">
            <p>
              <strong>{{ t('docs.c9.prefix') }}</strong> {{ t('docs.c9.body') }}
            </p>
          </div>
        </section>

        <!-- Chapter 10 -->
        <section id="faq" class="space-y-4 scroll-mt-24">
          <div class="flex items-center space-x-2">
            <span class="dsh-pill font-mono font-bold text-3xs">10</span>
            <h2 class="text-lg sm:text-xl font-bold tracking-tight text-[var(--ink-strong)]">{{ t('docs.c10.heading') }}</h2>
          </div>

          <div class="space-y-3 text-xs">
            <div class="dsh-card-sub p-3 space-y-1">
              <h3 class="font-bold text-[var(--ink-strong)]">{{ t('docs.c10.q1Title') }}</h3>
              <p class="text-[var(--ink-2)] leading-body">
                {{ t('docs.c10.q1Body') }}
              </p>
            </div>
            <div class="dsh-card-sub p-3 space-y-1">
              <h3 class="font-bold text-[var(--ink-strong)]">{{ t('docs.c10.q2Title') }}</h3>
              <p class="text-[var(--ink-2)] leading-body">
                {{ t('docs.c10.q2Body', undefined, { venue: editionState.display_name }) }}
              </p>
            </div>
            <div v-if="!editionState.strict_promo_mode" class="dsh-card-sub p-3 space-y-1">
              <h3 class="font-bold text-[var(--ink-strong)]">{{ t('docs.c10.q3Title', undefined, { venue: editionState.display_name }) }}</h3>
              <p class="text-[var(--ink-2)] leading-body">
                {{ t('docs.c10.q3Pre') }} <strong>TradeSkill (tradeskill.si)</strong> {{ t('docs.c10.q3Post', undefined, { venue: editionState.display_name }) }}
              </p>
              <div class="flex flex-wrap items-center gap-2 pt-1">
                <a
                  :href="publicHref(skillsHref, 'docs_faq_skills')"
                  @click.capture="externalClick('docs_faq_skills')"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="btn btn-primary btn-sm inline-flex items-center gap-1.5"
                  @click="trackEvent('crosslink_click', { target: 'skillhub', placement: 'docs_faq' })"
                >
                  <Cpu class="w-3.5 h-3.5" aria-hidden="true" />
                  <span>{{ t('docs.c10.skillHubBtn') }}</span>
                  <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                  <ExternalLink class="w-3.5 h-3.5" aria-hidden="true" />
                </a>
                <a
                  :href="SKILLHUB_REPO"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="btn btn-quiet btn-sm inline-flex items-center gap-1.5"
                  @click="trackEvent('crosslink_click', { target: 'crypto_trading_skills_repo', placement: 'docs_faq' })"
                >
                  <Github class="w-3.5 h-3.5" aria-hidden="true" />
                  <span>crypto-trading-skills</span>
                  <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                  <ExternalLink class="w-3.5 h-3.5" aria-hidden="true" />
                </a>
                <a
                  v-if="guideHref"
                  :href="publicHref(guideHref, 'docs_faq_guide')"
                  @click.capture="externalClick('docs_faq_guide')"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="btn btn-quiet btn-sm inline-flex items-center gap-1.5"
                  @click="trackEvent('crosslink_click', { target: 'tradeskill_guide', placement: 'docs_faq' })"
                >
                  <BookOpen class="w-3.5 h-3.5" aria-hidden="true" />
                  <span>{{ t('dash.shell.nav.guideLink') }}</span>
                  <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                  <ExternalLink class="w-3.5 h-3.5" aria-hidden="true" />
                </a>
              </div>
              <div v-if="siblingEditions.length" class="pt-2 mt-2 border-t border-[var(--line-1)] space-y-1.5">
                <p class="text-3xs font-semibold text-[var(--ink-3)]">{{ t('dash.about.editionsTitle') }}</p>
                <div class="flex flex-wrap items-center gap-2">
                  <a
                    v-for="item in siblingEditions"
                    :key="item.venue"
                    :href="item.site_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="btn btn-sm inline-flex items-center gap-1.5"
                    :class="item.current ? 'btn-primary' : 'btn-quiet'"
                    @click="trackEvent('crosslink_click', { target: `astraquant_${item.venue}`, placement: 'docs_faq' })"
                  >
                    <span>{{ item.api_label }}</span>
                    <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                    <ExternalLink class="w-3.5 h-3.5" aria-hidden="true" />
                  </a>
                </div>
              </div>
            </div>
          </div>
        </section>
      </main>
    </div>

    <!-- Zoom Image Modal -->
    <div
      v-if="zoomImage"
      ref="zoomPanel"
      role="dialog"
      aria-modal="true"
      :aria-label="t('docs.zoomModalAria')"
      tabindex="-1"
      class="fixed inset-0 z-[var(--z-dialog)] flex items-center justify-center p-4 bg-black/80 backdrop-blur-sm cursor-zoom-out outline-none"
      @click="zoomImage = null"
    >
      <img
        :src="zoomImage"
        :alt="t('docs.zoomedAlt')"
        class="max-w-full max-h-[90vh] rounded-lg shadow-2xl cursor-default"
        @click.stop
      />
      <button
        type="button"
        class="absolute top-4 right-4 btn btn-quiet btn-icon text-white hover:bg-white/20"
        :title="t('common.close')"
        :aria-label="t('common.close')"
        @click="zoomImage = null"
      >
        <X class="w-5 h-5" />
      </button>
    </div>
  </div>
</template>
