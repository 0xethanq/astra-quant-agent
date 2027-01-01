<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import {
  AlertTriangle,
  Copy,
  ExternalLink,
  Eye,
  Loader2,
  Save,
  Share2,
  Upload,
} from 'lucide-vue-next';
import BaseDialog from '../../../components/base/BaseDialog.vue';
import BaseSwitch from '../../../components/base/BaseSwitch.vue';
import { useConfirm } from '../../../composables/useConfirm';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';
import { editionState } from '../../../config/edition';
import type { WorkbenchPayload } from './workbenchLogic';
import SuiteCatalog from './SuiteCatalog.vue';

const props = defineProps<{
  state: Record<string, any> | null;
  isSuperadmin: boolean;
}>();

const emit = defineEmits<{
  (e: 'open-import-url', url: string): void;
  (e: 'open-import-modal'): void;
  (e: 'open-import-json', jsonText: string): void;
  (e: 'go-run', versionId?: string): void;
  (e: 'changed'): void;
}>();

const { api } = useApi();
const { ask } = useConfirm();
const { t } = useI18n();
const toast = useToast();

const starterPackages = ref<any[]>([]);

const plazaSettings = ref({
  enabled: false,
  nickname: '0xEthan',
  show_performance: true,
  show_balance: false,
  show_model: true,
  show_strategy_params: true,
  plaza_hub_url: editionState.community_url || 'https://community.astraquant.top',
});
const plazaIsLive = ref(false);
const loadingPlaza = ref(false);
const savingPlaza = ref(false);
const showPlazaPreview = ref(false);
const loadingPlazaPreview = ref(false);
const plazaPreviewData = ref<any>(null);
const plazaLoadError = ref('');

const communityHubHref = computed(() =>
  editionState.strict_promo_mode ? '' : String(editionState.community_url || '').trim(),
);

const plazaPublicUrl = computed(() => {
  if (typeof window !== 'undefined' && window.location) {
    return `${window.location.origin}/api/v1/public/plaza/profile`;
  }
  return '/api/v1/public/plaza/profile';
});

const inventory = ref<WorkbenchPayload>();
const inventoryError = ref('');
const inventoryBusy = ref(false);
const importedVersions = computed(() => inventory.value?.versions.filter(v => v.source_meta?.package_id) || []);
function installed(id: string) {
  const digest = starterPackages.value.find(pkg => pkg.package_id === id)?.integrity?.canonical_sha256;
  const matches = importedVersions.value.filter(v => v.source_meta?.package_id === id
    && (!digest || v.source_meta?.canonical_sha256 === digest));
  return matches.find(v => v.id === inventory.value?.active_version) || matches[0];
}

async function loadInventory() {
  if (inventoryBusy.value) return;
  inventoryBusy.value = true;
  inventoryError.value = '';
  try {
    inventory.value = await api<WorkbenchPayload>('/api/v1/admin/strategy-workbench');
  } catch (err) {
    inventoryError.value = err instanceof Error ? err.message : String(err);
  } finally {
    inventoryBusy.value = false;
  }
}

defineExpose({ loadInventory });

const previewCloneRisk = computed(() => plazaPreviewData.value?.strategy_clone_payload?.risk_settings || null);
const previewCloneVisible = computed(() => Boolean(plazaPreviewData.value?.strategy_clone_payload?.visible));
const previewAstraPackage = computed(() => plazaPreviewData.value?.strategy_clone_payload?.astra_package || null);

async function loadPlazaSettings() {
  loadingPlaza.value = true;
  plazaLoadError.value = '';
  try {
    const res = await api<any>('/api/v1/admin/plaza/settings');
    if (res?.settings) {
      plazaSettings.value = {
        enabled: Boolean(res.settings.enabled),
        nickname: String(res.settings.nickname || '0xEthan'),
        show_performance: Boolean(res.settings.show_performance ?? true),
        show_balance: Boolean(res.settings.show_balance ?? false),
        show_model: Boolean(res.settings.show_model ?? true),
        show_strategy_params: Boolean(res.settings.show_strategy_params ?? true),
        plaza_hub_url: String(res.settings.plaza_hub_url || editionState.community_url || 'https://community.astraquant.top'),
      };
    }
    plazaIsLive.value = Boolean(res?.is_live);
  } catch (err) {
    plazaLoadError.value = err instanceof Error ? err.message : String(err);
  } finally {
    loadingPlaza.value = false;
  }
}

async function savePlazaSettings() {
  if (!props.isSuperadmin) return;
  if (!plazaIsLive.value) {
    toast.warn(t('admin.strategy.plazaLiveOnlyAlert'));
    return;
  }
  savingPlaza.value = true;
  try {
    await api('/api/v1/admin/plaza/settings', {
      method: 'POST',
      body: JSON.stringify({
        enabled: plazaSettings.value.enabled,
        nickname: plazaSettings.value.nickname,
        show_performance: plazaSettings.value.show_performance,
        show_balance: plazaSettings.value.show_balance,
        show_model: plazaSettings.value.show_model,
        show_strategy_params: plazaSettings.value.show_strategy_params,
        plaza_hub_url: plazaSettings.value.plaza_hub_url,
      }),
    });
    toast.ok(t('admin.strategy.plazaSavedToast'));
    await loadPlazaSettings();
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    savingPlaza.value = false;
  }
}

function copyPlazaUrl() {
  if (!navigator.clipboard) return;
  void navigator.clipboard.writeText(plazaPublicUrl.value);
  toast.ok(t('admin.strategy.plazaCopiedToast'));
}

async function openPlazaPreview() {
  showPlazaPreview.value = true;
  loadingPlazaPreview.value = true;
  try {
    plazaPreviewData.value = await api<any>('/api/v1/public/plaza/profile');
  } catch {
    plazaPreviewData.value = null;
  } finally {
    loadingPlazaPreview.value = false;
  }
}

function copyStrategyCloneData() {
  if (!plazaPreviewData.value?.strategy_clone_payload || !navigator.clipboard) return;
  const payload = previewAstraPackage.value || plazaPreviewData.value.strategy_clone_payload;
  void navigator.clipboard.writeText(JSON.stringify(payload, null, 2));
  toast.ok(t('admin.strategy.plazaCloneSuccess'));
}

function importPreviewPackage() {
  if (!previewAstraPackage.value) return;
  showPlazaPreview.value = false;
  emit('open-import-json', JSON.stringify(previewAstraPackage.value, null, 2));
}

async function loadStarterPackages() {
  try {
    const res = await api<{ starter_packages?: any[]; experimental_starters?: any[] }>('/api/v1/admin/strategy-hub/capabilities');
    starterPackages.value = [...(res?.starter_packages || []), ...(res?.experimental_starters || [])]
      .filter(pkg => pkg.kind === 'strategy');
  } catch {
    starterPackages.value = [];
  }
}

const starterCards = computed(() => starterPackages.value.map((pkg) => {
  const pid = String(pkg.package_id || '');
  if (pid === 'astra-official/ai-range-reclaim') {
    return { pkg, title: t('admin.strategy.rangeTitle'), description: t('admin.strategy.rangeDesc') };
  }
  if (pid === 'astra-official/ai-volatility-squeeze') {
    return { pkg, title: t('admin.strategy.plazaSqueezeTitle'), description: t('admin.strategy.plazaSqueezeDesc') };
  }
  if (pid === 'astra-official/ai-trend-swing') {
    return { pkg, title: t('admin.strategy.plazaTrendSwingTitle'), description: t('admin.strategy.plazaTrendSwingDesc') };
  }
  if (pid === 'astra-official/ai-defensive-4h') {
    return { pkg, title: t('admin.strategy.plazaDefensive4hTitle'), description: t('admin.strategy.plazaDefensive4hDesc') };
  }
  return {
    pkg,
    title: pkg.metadata?.name || pid,
    description: pkg.metadata?.summary,
  };
}));

const installingStarter = ref('');
const canInstall = computed(() => Boolean(
  props.isSuperadmin && !installingStarter.value && !inventoryBusy.value && !inventoryError.value &&
  inventory.value?.account_scope && inventory.value.account_scope === props.state?.strategy_workbench?.account_scope,
));

async function quickInstallStarter(pkg: Record<string, any>, enableShadow: boolean) {
  const pid = String(pkg.package_id || '');
  if (!canInstall.value || !pid || installed(pid)) return;
  installingStarter.value = pid;
  try {
    const scope = inventory.value?.account_scope;
    const cfg = inventory.value?.shadow_portfolio?.portfolio;
    if (enableShadow) {
      if (!cfg || cfg.selected_version_ids.length >= cfg.max_concurrent_arms) {
        toast.warn(t('admin.strategy.noShadowSlot'));
        return;
      }
      const selected = cfg.selected_version_ids.map(id =>
        inventory.value?.versions.find(v => v.id === id)?.name || id.slice(0, 10));
      if (!await ask({
        title: t('admin.strategy.plazaInstallAndShadowBtn'),
        desc: t('admin.strategy.previewShadow', undefined, {
          slots: cfg.max_concurrent_arms - selected.length, selected: selected.join(' · ') || '—',
          daily: cfg.max_daily_cost_usd, limit: cfg.max_cost_usd_per_arm, equity: cfg.initial_equity,
        }),
        okText: t('admin.strategy.plazaInstallAndShadowBtn'),
      })) return;
    }
    if (!scope || scope !== props.state?.strategy_workbench?.account_scope || inventory.value?.account_scope !== scope) {
      throw new Error(t('admin.strategy.reviewError'));
    }
    const res = await api<{ installed?: { version_id: string }[] }>('/api/v1/admin/strategy-hub/starters/install', {
      method: 'POST',
      body: JSON.stringify({
        account_scope: props.state?.strategy_workbench?.account_scope,
        expected_revision: cfg?.revision ?? 0,
        package_ids: [pid],
        apply_advisory_risk: false,
        enable_shadow: enableShadow,
      }),
    });
    toast.ok(t('admin.strategy.plazaStarterInstalledToast', undefined, { count: res.installed?.length || 1 }));
    if (enableShadow) emit('go-run', res.installed?.[0]?.version_id);
    else emit('changed');
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    installingStarter.value = '';
  }
}

function inspectStarterPackage(pkg: Record<string, any>) {
  emit('open-import-json', JSON.stringify(pkg, null, 2));
}

onMounted(() => {
  void loadStarterPackages();
  void loadInventory();
  void loadPlazaSettings();
});
</script>

<template>
  <div class="sp-stack">
    <!-- Section 1b: Built-in Offline Starter Packages -->
    <section v-if="starterPackages.length" class="card sp-panel">
      <div>
        <h2>{{ t('admin.strategy.plazaStartersTitle') }}</h2>
        <p class="sp-muted">{{ t('admin.strategy.plazaStartersDesc') }}</p>
      </div>
      <div class="sp-grid">
        <article v-for="{ pkg, title, description } in starterCards" :key="pkg.package_id" class="sp-card sp-starter">
          <div class="sp-card-head">
            <strong>{{ title }}</strong>
            <span class="badge mono" :class="pkg.metadata?.tags?.includes('experimental') ? 'badge-warn' : ''">
              {{ pkg.metadata?.tags?.includes('experimental') ? t('admin.strategy.experimental') : 'v' + pkg.version }}
            </span>
          </div>
          <p class="sp-muted">{{ description }}</p>
          <p class="sp-muted">{{ t('admin.strategy.plannedCalls', undefined, { count: 1440 / pkg.payload.cadence_minutes }) }}</p>
          <div class="sp-card-foot">
            <span class="sp-muted mono">{{ pkg.metadata?.timeframe }}</span>
            <div class="sp-actions">
              <button v-if="installed(pkg.package_id)" type="button" class="btn btn-ghost btn-sm" @click="emit('go-run', installed(pkg.package_id)?.id)">
                {{ t('admin.strategy.plazaGoRunBtn') }}
              </button>
              <button
                v-if="isSuperadmin && !installed(pkg.package_id)"
                type="button"
                class="btn btn-primary btn-sm"
                :disabled="!canInstall"
                @click="quickInstallStarter(pkg, true)"
              >
                <span>{{ t('admin.strategy.plazaInstallAndShadowBtn') }}</span>
              </button>
              <button
                v-if="isSuperadmin && !installed(pkg.package_id)"
                type="button"
                class="btn btn-ghost btn-sm"
                :disabled="!canInstall"
                @click="quickInstallStarter(pkg, false)"
              >
                <span>{{ t('admin.strategy.plazaQuickInstallBtn') }}</span>
              </button>
              <button type="button" class="btn btn-ghost btn-sm" @click="inspectStarterPackage(pkg)">
                <Upload :size="13" aria-hidden="true" />
                <span>{{ t('admin.strategy.plazaStarterInspectBtn') }}</span>
              </button>
            </div>
          </div>
        </article>
      </div>
    </section>

    <!-- Section 1: Community Catalog & Exchange -->
    <section class="card sp-panel">
      <div class="sp-head">
        <div>
          <h2>{{ t('admin.strategy.hubCatalogTitle') }}</h2>
          <p class="sp-muted">{{ t('admin.strategy.hubCatalogDesc') }}</p>
        </div>
        <div class="sp-actions">
          <button type="button" class="btn btn-primary btn-sm" @click="emit('open-import-modal')">
            <Upload :size="14" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubImportBtn') }}</span>
          </button>
          <a
            v-if="communityHubHref"
            :href="communityHubHref"
            target="_blank"
            rel="noopener noreferrer"
            class="btn btn-ghost btn-sm"
          >
            <ExternalLink :size="14" aria-hidden="true" />
            <span>{{ t('admin.strategy.hubOpenCommunity') }}</span>
            <span class="sr-only"> ({{ t('common.opensInNewTab') }})</span>
          </a>
        </div>
      </div>

      <SuiteCatalog @select-url="emit('open-import-url', $event)" />
    </section>

    <!-- Section 2: Locally Imported .astra Assets -->
    <section class="card sp-panel">
      <h2>{{ t('admin.strategy.plazaLocalTitle') }}</h2>
      <p v-if="inventoryError" role="alert">{{ inventoryError }}
        <button type="button" class="btn btn-ghost btn-sm" :disabled="inventoryBusy" @click="loadInventory">{{ t('common.retry') }}</button>
      </p>
      <p v-else-if="!inventory" role="status">{{ t('common.loading') }}</p>
      <div v-else-if="importedVersions.length" class="sp-list">
        <article v-for="ver in importedVersions" :key="ver.id" class="sp-card">
          <div class="sp-card-head">
            <strong>{{ ver.name }}</strong>
            <span class="badge badge-accent">{{ t(ver.id === inventory?.active_version ? 'admin.strategy.runPrimaryActiveBadge' : 'admin.strategy.plazaLocalVersionBadge') }}</span>
            <span class="badge">{{ t(`admin.strategy.workbenchMode.${ver.mode}`, ver.mode) }}</span>
            <span class="badge">{{ t(`admin.strategy.hubSignature.${ver.source_meta?.signature_status || 'unsigned'}`) }}</span>
          </div>
          <div class="sp-card-foot">
            <p class="sp-muted mono">
              {{ t('admin.strategy.hubSourceBadge', undefined, {
                id: ver.source_meta?.package_id || ver.id,
                ver: ver.source_meta?.package_version || '1.0.0',
              }) }}
            </p>
            <button type="button" class="btn btn-ghost btn-sm" @click="emit('go-run', ver.id)">
              {{ t('admin.strategy.plazaGoRunBtn') }}
            </button>
          </div>
        </article>
      </div>
      <p v-else class="sp-muted">{{ t('admin.strategy.plazaLocalEmpty') }}</p>
    </section>

    <!-- Section 3: Live Node Outbound Plaza Sharing -->
    <section class="card sp-panel">
      <div class="sp-head">
        <div>
          <h2 class="sp-title-row">
            <Share2 :size="15" aria-hidden="true" />
            <span>{{ t('admin.strategy.plazaShareTitle') }}</span>
          </h2>
          <p class="sp-muted">{{ t('admin.strategy.plazaShareDesc') }}</p>
        </div>
        <span class="badge mono" :class="!plazaIsLive ? 'badge-warn' : plazaSettings.enabled ? 'badge-accent' : ''">
          {{ !plazaIsLive ? t('admin.strategy.plazaDemoLocked') : plazaSettings.enabled ? t('admin.strategy.plazaActive') : t('admin.strategy.plazaOff') }}
        </span>
      </div>

      <p v-if="plazaLoadError" role="alert" class="sp-error">{{ plazaLoadError }}</p>
      <p v-if="!plazaIsLive" class="sp-warn-line">
        <AlertTriangle :size="14" class="shrink-0" aria-hidden="true" />
        <span>{{ t('admin.strategy.plazaLiveOnlyAlert') }}</span>
      </p>

      <div class="sp-toggle-row">
        <div>
          <div class="sp-setting-title">{{ t('admin.strategy.plazaEnableLabel') }}</div>
        </div>
        <BaseSwitch
          v-model="plazaSettings.enabled"
          :disabled="!isSuperadmin || !plazaIsLive || savingPlaza"
          :label="t('admin.strategy.plazaEnableLabel')"
        />
      </div>

      <div class="sp-grid-2">
        <label class="sp-col">
          <span class="form-label">{{ t('admin.strategy.plazaNicknameLabel') }}</span>
          <input
            v-model="plazaSettings.nickname"
            type="text"
            class="field"
            maxlength="40"
            :disabled="!isSuperadmin || !plazaIsLive || savingPlaza"
            :placeholder="t('admin.strategy.plazaNicknamePlaceholder')"
          />
        </label>

        <div class="sp-col">
          <span class="form-label">{{ t('admin.strategy.plazaApiUrlLabel') }}</span>
          <div class="sp-url-row">
            <input
              type="text"
              readonly
              class="field mono"
              :aria-label="t('admin.strategy.plazaApiUrlLabel')"
              :value="plazaPublicUrl"
            />
            <button
              type="button"
              class="btn btn-quiet btn-sm shrink-0"
              :disabled="!plazaSettings.enabled || !plazaIsLive"
              @click="copyPlazaUrl"
            >
              <Copy :size="13" aria-hidden="true" />
              <span>{{ t('admin.strategy.plazaCopyUrl') }}</span>
            </button>
          </div>
        </div>
      </div>

      <div class="sp-privacy">
        <span class="form-label">{{ t('admin.strategy.plazaPrivacyCustom') }}</span>
        <div class="sp-grid-2">
          <label class="sp-chk-item">
            <input v-model="plazaSettings.show_performance" class="sp-chk-box" type="checkbox" :disabled="!isSuperadmin || !plazaIsLive || savingPlaza" />
            <span>{{ t('admin.strategy.plazaShowPerf') }}</span>
          </label>
          <label class="sp-chk-item">
            <input v-model="plazaSettings.show_balance" class="sp-chk-box" type="checkbox" :disabled="!isSuperadmin || !plazaIsLive || savingPlaza" />
            <span>{{ t('admin.strategy.plazaShowBalance') }}</span>
          </label>
          <label class="sp-chk-item">
            <input v-model="plazaSettings.show_model" class="sp-chk-box" type="checkbox" :disabled="!isSuperadmin || !plazaIsLive || savingPlaza" />
            <span>{{ t('admin.strategy.plazaShowModel') }}</span>
          </label>
          <label class="sp-chk-item">
            <input v-model="plazaSettings.show_strategy_params" class="sp-chk-box" type="checkbox" :disabled="!isSuperadmin || !plazaIsLive || savingPlaza" />
            <span>{{ t('admin.strategy.plazaShowParams') }}</span>
          </label>
        </div>
      </div>

      <div class="sp-actions">
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          :disabled="!plazaIsLive || !plazaSettings.enabled"
          @click="openPlazaPreview"
        >
          <Eye :size="13" aria-hidden="true" />
          <span>{{ t('admin.strategy.plazaPreviewCard') }}</span>
        </button>

        <button
          v-if="isSuperadmin"
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="!plazaIsLive || savingPlaza"
          @click="savePlazaSettings"
        >
          <Loader2 v-if="savingPlaza" :size="13" class="animate-spin shrink-0" aria-hidden="true" />
          <Save v-else :size="13" aria-hidden="true" />
          <span>{{ t('admin.strategy.plazaSaveSettings') }}</span>
        </button>
      </div>
    </section>

    <BaseDialog
      :open="showPlazaPreview"
      :title="t('admin.strategy.plazaPreviewTitle')"
      size="md"
      @close="showPlazaPreview = false"
    >
      <div v-if="loadingPlazaPreview" class="sp-preview-load">
        <Loader2 :size="24" class="animate-spin shrink-0" aria-hidden="true" />
      </div>
      <div v-else-if="plazaPreviewData" class="sp-preview-box">
        <div class="sp-head">
          <div class="sp-title-row">
            <strong>{{ plazaPreviewData.node_info?.nickname || plazaSettings.nickname }}</strong>
            <span class="badge badge-accent">{{ t('admin.strategy.plazaVerifiedBadge') }}</span>
          </div>
          <span class="sp-muted mono">{{ plazaPreviewData.node_info?.system_version }}</span>
        </div>

        <div v-if="plazaPreviewData.performance?.visible" class="sp-perf-grid">
          <div class="sp-perf-cell">
            <span class="form-label">{{ t('admin.strategy.plazaRoi') }}</span>
            <strong class="mono is-up">
              {{ plazaPreviewData.performance?.total_roi_pct >= 0 ? '+' : '' }}{{ plazaPreviewData.performance?.total_roi_pct }}%
            </strong>
          </div>
          <div class="sp-perf-cell">
            <span class="form-label">{{ t('admin.strategy.plazaWinRate') }}</span>
            <strong class="mono">{{ plazaPreviewData.performance?.win_rate_pct }}%</strong>
          </div>
          <div class="sp-perf-cell">
            <span class="form-label">{{ t('admin.strategy.plazaTotalTrades') }}</span>
            <strong class="mono">{{ plazaPreviewData.performance?.all_trades }} {{ t('admin.strategy.plazaTradeUnit') }}</strong>
          </div>
        </div>

        <div v-if="plazaPreviewData.model_specs?.visible" class="sp-muted">
          <span>{{ t('admin.strategy.plazaDriverModel') }}: </span>
          <strong class="mono">{{ plazaPreviewData.model_specs?.primary_model }}</strong>
          <span> ({{ plazaPreviewData.model_specs?.reasoning_effort }})</span>
        </div>

        <div v-if="previewCloneVisible && previewCloneRisk" class="sp-muted">
          <span>{{ t('admin.strategy.plazaRiskConfig') }}: </span>
          <span class="mono">
            {{ t('admin.strategy.plazaRiskSummary', undefined, {
              min: previewCloneRisk.min_leverage,
              max: previewCloneRisk.max_leverage,
              pct: (Number(previewCloneRisk.max_margin_equity_ratio || 0.35) * 100).toFixed(0),
            }) }}
          </span>
        </div>

        <div class="sp-actions">
          <button v-if="previewAstraPackage" type="button" class="btn btn-primary btn-sm" @click="importPreviewPackage">
            <Upload :size="13" aria-hidden="true" />
            <span>{{ t('admin.strategy.plazaImportPreviewBtn') }}</span>
          </button>
          <button type="button" class="btn btn-quiet btn-sm" @click="copyStrategyCloneData">
            <Copy :size="13" aria-hidden="true" />
            <span>{{ t('admin.strategy.plazaTestCopy') }}</span>
          </button>
          <button type="button" class="btn btn-ghost btn-sm" @click="showPlazaPreview = false">
            {{ t('admin.strategy.plazaPreviewClose') }}
          </button>
        </div>
      </div>
    </BaseDialog>
  </div>
</template>

<style scoped>
.sp-stack,
.sp-panel,
.sp-list,
.sp-preview-box,
.sp-privacy {
  display: grid;
  gap: var(--ds-space-3);
}
.sp-panel {
  padding: var(--ds-space-4);
}
.sp-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.sp-title-row,
.sp-actions,
.sp-card-head,
.sp-card-foot {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.sp-card-foot {
  justify-content: space-between;
}
.sp-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  gap: var(--ds-space-3);
}
.sp-grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  gap: var(--ds-space-3);
}
.sp-card {
  display: grid;
  gap: var(--sp-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
}
.sp-starter {
  grid-template-rows: auto 1fr auto;
  gap: var(--ds-space-3);
  padding: var(--ds-space-4);
}
.sp-starter .sp-muted {
  line-height: 1.65;
}
.sp-muted {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sp-error {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--down);
}
.sp-warn-line {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0;
  padding: var(--sp-2) var(--ds-space-3);
  border: 1px solid var(--warn-line);
  border-radius: var(--r-ctl);
  background: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-xs);
}
.sp-toggle-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-3);
}
.sp-setting-title {
  font-size: var(--text-sm);
  font-weight: 500;
}
.sp-col {
  display: grid;
  gap: var(--sp-1);
}
.sp-url-row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: var(--sp-2);
}
.sp-chk-item {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
}
.sp-chk-box:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.sp-perf-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--ds-space-2);
}
.sp-perf-cell {
  display: grid;
  gap: 2px;
  padding: var(--sp-2);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
}
.sp-preview-load {
  display: flex;
  justify-content: center;
  padding: var(--ds-space-6);
}
</style>
