<script setup lang="ts">
/** 版本与安全更新页（embedded=true 时作为系统设置子页签渲染，隐藏外层说明保留操作区） */
const props = withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })
import { ref, computed } from 'vue';
import { useI18n } from '../../composables/useI18n';
import { useTimezone } from '../../composables/useTimezone';
const { t } = useI18n();
const { activeTz } = useTimezone();
import { useApi } from '../../composables/useApi';
import { useResource } from '../../composables/useResource';
import { setUpdateNotice, type UpdateNoticeStatus } from '../../composables/useUpdateNotice';
import { useAsyncAction } from '../../composables/useAsyncAction';
import { fmtDateTime } from '../../utils/format';
import PageHeader from '../../components/admin/PageHeader.vue';
import BaseDialog from '../../components/base/BaseDialog.vue';
import BaseEmpty from '../../components/base/BaseEmpty.vue';
import { Info, GitBranch, Download, RefreshCw, CheckCircle2, AlertTriangle,
  ShieldCheck, Terminal, Loader2, Link2, ExternalLink, Sparkles } from 'lucide-vue-next';
import { editionState } from '../../config/edition';
import { OFFICIAL_REPO } from '../../config/version';
import BaseLoadingAnnounce from '../../components/base/BaseLoadingAnnounce.vue';
import CopyButton from '../../components/base/CopyButton.vue';

const { api } = useApi();

function safeHttpUrl(raw: string | null | undefined): string {
  const trimmed = String(raw || '').trim();
  return /^https?:\/\/[^\s"'<>]+$/i.test(trimmed) ? trimmed : '';
}

// 失败提示由模板内联横幅呈现，不重复弹 toast
const { data: about, loading, error, loaded, reload: load } = useResource<any>('/api/v1/admin/about', {
  immediate: true,
  onError: (e) => console.error(e),
});

const showSkeleton = computed(() => loading.value && !loaded.value);

interface UpdateStatus extends UpdateNoticeStatus {
  deployment: 'source' | 'docker';
  local: string;
  branch?: string;
  commit: string | null;
  notes_url: string | null;
  guide_url: string;
  current_withdrawn: boolean;
  dirty?: boolean;
  checkout_changed?: boolean;
  checkout_unknown?: boolean;
}

interface UpgradeTarget {
  version: string;
  commit: string;
}

const status = computed<UpdateStatus | undefined>(() => about.value?.update);
const updateError = ref('');
const confirmedGuide = ref('');
const confirmationTarget = ref<UpgradeTarget>();
const showConfirmModal = ref(false);
const confirmPhrase = ref('');
const phaseOk = computed(() => confirmPhrase.value.trim().toUpperCase() === 'UPDATE ASTRA');
const docker = computed(() => status.value?.deployment === 'docker');
const checkoutBlocked = computed(() => status.value?.dirty || status.value?.checkout_changed || status.value?.checkout_unknown);
const canPrepare = computed(() => status.value?.update_available && status.value.check_ok && !checkoutBlocked.value);

const versionLabel = computed(() => {
  if (!status.value?.check_ok) return 'checkFailed';
  if (status.value.current_withdrawn) return 'withdrawn';
  if (status.value.update_available) return 'available';
  return 'upToDate';
});

const versionLabelText = computed(() => {
  switch (versionLabel.value) {
    case 'upToDate': return t('admin.about.upToDate');
    case 'available': return t('admin.about.available');
    case 'withdrawn': return t('admin.about.withdrawn');
    default: return t('admin.about.checkFailed');
  }
});

function displayVersion(version?: string | null) {
  return version ? `v${version.replace(/^v/, '')}` : '—';
}

function openUpdateModal() {
  const current = status.value;
  if (!canPrepare.value || !current?.latest_version || !current.commit) return;
  confirmationTarget.value = { version: current.latest_version, commit: current.commit };
  confirmedGuide.value = '';
  confirmPhrase.value = '';
  showConfirmModal.value = true;
}

const { run: checkUpdate, busy: updateChecking } = useAsyncAction(async () => {
  updateError.value = '';
  confirmedGuide.value = '';
  const res = await api<UpdateStatus>('/api/v1/admin/update/check', { method: 'POST' });
  if (about.value) about.value.update = res;
  setUpdateNotice(res);
}, { onError: (error) => { updateError.value = error.message; } });

const { run: confirmUpdate, busy: updateRunning } = useAsyncAction(async () => {
  if (!confirmationTarget.value || !phaseOk.value) return;
  updateError.value = '';
  showConfirmModal.value = false;
  const result = await api<{ guide_url: string }>('/api/v1/admin/update', {
    method: 'POST',
    body: JSON.stringify({ confirmation: 'UPDATE ASTRA', ...confirmationTarget.value }),
  });
  confirmedGuide.value = result.guide_url;
}, { onError: (error) => { updateError.value = error.message; } });

/** 注册通道：仅渲染当前专版所在交易所的通道，遵循严格推广模式。 */
const channelRows = computed(() => {
  if (editionState.strict_promo_mode) return [];
  const ch = about.value?.channels || {};
  const activeKey = editionState.venue;
  return ch[activeKey] ? [{ key: activeKey, ...ch[activeKey] }] : [];
});
const repoUrl = computed(() => about.value?.repository?.url || editionState.repo_url || OFFICIAL_REPO);

/** 版本状态带（4 项事实，全部取自 about.product / runtime / update） */
const bandFacts = computed(() => {
  const a = about.value
  if (!a) return []
  return [
    {
      icon: Info,
      label: t('admin.about.bandVersion'),
      value: a.product?.version ? `v${a.product.version}` : '--',
      foot: a.product?.name || '',
      tone: '',
    },
    {
      icon: ShieldCheck,
      label: t('admin.about.bandControlPlane'),
      value: a.product?.control_plane || '--',
      foot: a.product?.gateway_version ? `v${a.product.gateway_version}` : '',
      tone: '',
    },
    {
      icon: Terminal,
      label: t('admin.about.bandRuntime'),
      value: a.runtime?.python ? `Python ${a.runtime.python}` : '--',
      foot: a.update?.branch || '',
      tone: '',
    },
    {
      icon: versionLabel.value === 'upToDate' ? CheckCircle2 : AlertTriangle,
      label: t('admin.about.bandSyncGap'),
      value: versionLabelText.value,
      foot: a.update?.local?.slice(0, 12) || '--',
      tone: versionLabel.value === 'upToDate' ? 'is-up' : 'is-warn',
    },
  ]
})
</script>

<template>
  <div class="ab">
    <PageHeader :embedded="props.embedded" :title="t('admin.about.title')">
      <template #actions>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="load">
          <Loader2 v-if="loading && loaded" :size="14" class="animate-spin shrink-0" />
          <RefreshCw v-else :size="14" />
          <span>{{ t('common.refresh') }}</span>
        </button>
      </template>
    </PageHeader>

    <!-- 数据加载失败错误提示 -->
    <div v-if="error && !about" role="alert" class="state-block is-error">
      <span class="state-icon"><AlertTriangle :size="17" /></span>
      <p class="state-title">{{ t('common.loadFailed') }}</p>
      <p class="state-desc">{{ error }}</p>
      <button type="button" class="btn btn-ghost btn-sm mt-1" :disabled="loading" @click="load">
        <RefreshCw :size="14" />
        <span>{{ t('common.retry') }}</span>
      </button>
    </div>

    <template v-else>
      <!-- ══ 版本状态带 ══ -->
      <section class="card band">
        <template v-if="showSkeleton">
          <BaseLoadingAnnounce />
          <div v-for="i in 4" :key="i" class="fact">
            <div class="skeleton skeleton-text" style="width: 48%" />
            <div class="skeleton skeleton-text skeleton-value" style="width: 62%" />
            <div class="skeleton skeleton-text" style="width: 36%" />
          </div>
        </template>

        <template v-else>
          <div v-for="f in bandFacts" :key="f.label" class="fact">
            <span class="fact-label"><component :is="f.icon" :size="12" />{{ f.label }}</span>
            <span class="fact-value" :class="f.tone">{{ f.value }}</span>
            <span class="fact-foot mono truncate" :title="f.foot">{{ f.foot }}</span>
          </div>
        </template>
      </section>

      <template v-if="about">
        <div class="ab-grid">
          <!-- ══ 产品信息 ══ -->
          <section class="card">
            <header class="card-head">
              <h2 class="card-title"><Info :size="14" />{{ t('admin.about.productTitle') }}</h2>
            </header>

            <div class="ab-kv">
              <div class="kv-row">
                <span class="ab-kv-k">{{ t('admin.about.productArchitecture') }}</span>
                <span class="ab-kv-v">{{ about.product?.name }}</span>
              </div>
              <div class="kv-row">
                <span class="ab-kv-k">{{ t('admin.about.systemVersion') }}</span>
                <span class="ab-kv-v mono is-accent">
                  v{{ about.product?.version }}
                  <span class="badge badge-up mono ml-1.5">{{ about.product?.release_stage || 'GA' }}</span>
                </span>
              </div>
              <div class="kv-row">
                <span class="ab-kv-k">{{ t('admin.about.controlPlane') }}</span>
                <span class="ab-kv-v mono">{{ about.product?.control_plane }} (v{{ about.product?.gateway_version }})</span>
              </div>
              <div class="kv-row">
                <span class="ab-kv-k">{{ t('admin.about.runtime') }}</span>
                <span class="ab-kv-v mono">Python {{ about.runtime?.python }}</span>
              </div>
            </div>

            <!-- 核心一句话定调 -->
            <div class="mx-4 mt-3 border-l-2 border-[var(--ds-color-brand)] pl-3 py-1 text-sm text-[var(--ink-1)] leading-relaxed">
              <p class="font-medium text-[var(--ds-color-brand)] mb-1 flex items-center gap-1.5">
                <Sparkles :size="13" />
                <span>{{ t('admin.about.pitchTitle') }}</span>
              </p>
              <p>{{ t('admin.about.pitchBody') }}</p>
            </div>

            <footer class="ab-block-foot">
              <a
                :href="repoUrl"
                target="_blank"
                rel="noopener noreferrer"
                class="btn btn-primary btn-sm"
              >
                <GitBranch :size="13" aria-hidden="true" />
                <span>{{ t('admin.about.repoLink') }}</span>
                <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
              </a>
            </footer>
          </section>

          <!-- ══ 组件版本 ══ -->
          <section class="card">
            <header class="card-head">
              <h2 class="card-title">{{ t('admin.about.componentsTitle') }}</h2>
              <span class="card-sub">{{ t('admin.about.componentsSub') }}</span>
            </header>

            <BaseEmpty v-if="!(about.components || []).length" :text="t('common.noRecords')" />

            <div v-else class="ab-comps">
              <div v-for="c in about.components" :key="c.name" class="kv-row">
                <span class="ab-comp-name">{{ c.name }}</span>
                <span class="ab-comp-ver mono num">{{ c.version }}</span>
              </div>
            </div>
          </section>
        </div>

        <!-- ══ 注册通道（横跨两栏）══ -->
        <section v-if="channelRows.length" class="card ab-channels">
          <header class="card-head">
            <h2 class="card-title"><Link2 :size="14" />{{ t('admin.about.channelsTitle') }}</h2>
            <span class="card-sub">{{ t('admin.about.channelsSub') }}</span>
          </header>

          <p class="ab-channels-lead">{{ t('admin.about.channelsLead') }}</p>

          <div class="ab-channels-grid">
            <div v-for="ch in channelRows" :key="ch.key" class="ab-channel">
              <div class="ab-channel-head">
                <span class="ab-channel-name">{{ ch.name }}</span>
              </div>

              <template v-if="safeHttpUrl(ch.invite_url)">
                <span class="ab-channel-url mono truncate" :title="ch.invite_url">{{ ch.invite_url }}</span>
                <div class="ab-channel-actions">
                  <a :href="safeHttpUrl(ch.invite_url)" target="_blank" rel="noopener noreferrer"
                     class="btn btn-primary btn-sm">
                    <ExternalLink :size="13" aria-hidden="true" />
                    <span>{{ t('admin.about.channelOpen') }}</span>
                    <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
                  </a>
                  <CopyButton :text="ch.invite_url" :label="true" />
                </div>
              </template>
              <span v-else class="ab-channel-url ab-channel-unset">{{ t('admin.about.channelUnset') }}</span>
            </div>
          </div>
        </section>

        <section class="card">
          <header class="card-head">
            <h2 class="card-title"><ShieldCheck :size="14" />{{ t('admin.about.securityUpdate') }}</h2>
          </header>
          <div class="ab-telemetry">
            <div class="ab-tel">
              <span class="label-caps">{{ t('admin.about.bandVersion') }}</span>
              <span class="ab-tel-v mono">{{ displayVersion(status?.current_version) }}</span>
            </div>
            <div class="ab-tel">
              <span class="label-caps">{{ t('admin.about.latestStable') }}</span>
              <span class="ab-tel-v mono is-accent">{{ displayVersion(status?.latest_version) }}</span>
            </div>
            <div class="ab-tel">
              <span class="label-caps">{{ t('admin.about.lastChecked') }}</span>
              <span class="ab-tel-v">{{ status?.last_success_at ? fmtDateTime(status.last_success_at * 1000, activeTz) : '—' }}</span>
            </div>
            <div class="ab-tel">
              <span class="label-caps">{{ t('admin.about.syncGap') }}</span>
              <span class="ab-tel-v" role="status" :class="versionLabel === 'upToDate' ? 'is-up' : 'is-warn'">
                {{ versionLabelText }}
              </span>
            </div>
          </div>

          <div class="ab-actions">
            <button type="button" class="btn btn-ghost btn-sm" :disabled="updateChecking || updateRunning" @click="checkUpdate">
              <Loader2 v-if="updateChecking" :size="14" class="animate-spin shrink-0" />
              <RefreshCw v-else :size="14" />
              <span>{{ updateChecking ? t('admin.about.connecting') : t('admin.about.checkUpdate') }}</span>
            </button>

            <a v-if="safeHttpUrl(status?.notes_url)" :href="safeHttpUrl(status?.notes_url)" class="btn btn-ghost btn-sm" target="_blank" rel="noopener noreferrer">
              <ExternalLink :size="14" aria-hidden="true" />
              <span>{{ t('admin.about.releaseNotes') }}</span>
              <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
            </a>

            <button v-if="canPrepare" type="button" class="btn btn-primary btn-sm" :disabled="updateChecking || updateRunning" @click="openUpdateModal">
              <Download :size="14" />
              <span>{{ t('admin.about.runUpdate') }}</span>
            </button>
          </div>

          <div v-if="updateError || confirmedGuide || status?.current_withdrawn" :role="updateError ? 'alert' : 'status'" aria-live="polite" class="ab-actions">
            <template v-if="updateError"><span class="text-sm text-[var(--warn)]">{{ updateError }}</span></template>
            <a v-else-if="safeHttpUrl(confirmedGuide || status?.guide_url)" :href="safeHttpUrl(confirmedGuide || status?.guide_url)" class="btn btn-ghost btn-sm" target="_blank" rel="noopener noreferrer">
              <ExternalLink :size="14" aria-hidden="true" />
              <span>{{ t('admin.about.hostGuide') }}</span>
              <span class="sr-only">{{ t('common.opensInNewTab') }}</span>
            </a>
            <template v-if="confirmedGuide && confirmationTarget">
              <code class="mono break-all">{{ confirmationTarget.commit }}</code>
              <CopyButton :text="confirmationTarget.commit" :label="true" />
            </template>
          </div>
          <footer class="ab-note">
            <AlertTriangle :size="12" />
            <span>{{ t(checkoutBlocked ? 'admin.about.checkoutBlocked' : status?.current_withdrawn ? 'admin.about.withdrawnNote' : docker ? 'admin.about.dockerNote' : 'admin.about.safetyNote') }}</span>
          </footer>
        </section>
      </template>
    </template>

    <!-- ══ 更新确认 ══ -->
    <BaseDialog
      :open="showConfirmModal"
      :title="t('admin.about.confirmTitle')"
      :desc="t('admin.about.confirmSubtitle')"
      size="sm"
      initial-focus=".ab-confirm-input"
      @close="showConfirmModal = false"
    >
      <div v-if="confirmationTarget" class="ab-confirm">
        <p class="ab-confirm-text mono break-all">{{ displayVersion(confirmationTarget.version) }} · {{ confirmationTarget.commit }}</p>
        <p class="ab-confirm-text">
          {{ t('admin.about.confirmPrefix') }}
          <code class="ab-confirm-phrase">UPDATE ASTRA</code>{{ t('admin.about.confirmSuffix') }}
        </p>
        <input
          v-model="confirmPhrase"
          type="text"
          autocomplete="off"
          spellcheck="false"
          :class="{ 'is-bad': !!confirmPhrase && !phaseOk }"
          :aria-invalid="!!confirmPhrase && !phaseOk ? 'true' : undefined"
          :aria-label="t('admin.about.phrasePlaceholder')"
          :placeholder="t('admin.about.phrasePlaceholder')"
          class="field mono ab-confirm-input"
          @keyup.enter="confirmUpdate"
        />
      </div>

      <template #footer>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="updateRunning" @click="showConfirmModal = false">
          {{ t('admin.about.cancel') }}
        </button>
        <button type="button"
          class="btn btn-primary btn-sm"
          :disabled="!phaseOk || !canPrepare || updateRunning"
          @click="confirmUpdate"
        >
          <Loader2 v-if="updateRunning" :size="14" class="animate-spin shrink-0" />
          <span>{{ updateRunning ? t('admin.about.updating') : t('admin.about.confirmNow') }}</span>
        </button>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
.ab {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}

/* ══ 状态带 ══ */









/* ══ 注册通道 ══ */
.ab-channels {
  margin-top: var(--ds-space-4);
}
.ab-channels-lead {
  margin: 0 0 var(--ds-space-3);
  font-size: var(--text-base);
  line-height: var(--leading-body);
  color: var(--ds-color-text-description);
}
.ab-channels-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-3);
}
@media (min-width: 760px) {
  .ab-channels-grid {
    grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  }
}
.ab-channel {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3) 0;
  border-top: 1px solid var(--ds-color-border-subtle);
  min-width: 0;
}
.ab-channel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.ab-channel-name {
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ab-channel-url {
  font-family: var(--ds-font-mono);
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
  min-width: 0;
}
.ab-channel-unset {
  color: var(--ds-color-text-placeholder);
  font-family: inherit;
}
.ab-channel-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  margin-top: auto;
}

/* ══ 双栏 ══ */
.ab-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-4);
  align-items: start;
}
@media (min-width: 1000px) {
  .ab-grid {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }
}

/* 产品信息 kv */
.ab-kv {
  display: flex;
  flex-direction: column;
}
.ab-kv-k {
  font-size: var(--text-base);
  color: var(--ds-color-text-description);
}
.ab-kv-v {
  font-size: var(--text-base);
  color: var(--ds-color-text-primary);
  text-align: right;
  overflow-wrap: anywhere;
}
.ab-kv-v.is-accent {
  color: var(--ds-color-brand);
}
.ab-block-foot {
  display: flex;
  padding: var(--ds-space-3) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-inset);
}

/* 组件版本 */
.ab-comps {
  display: flex;
  flex-direction: column;
}
.ab-comp-name {
  font-size: var(--text-base);
  color: var(--ds-color-text-secondary);
}
.ab-comp-ver {
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
}

/* ══ git 遥测 ══ */
.ab-telemetry {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  border-bottom: 1px solid var(--ds-color-border-default);
}
@media (min-width: 900px) {
  .ab-telemetry {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}
.ab-tel {
  display: flex;
  flex-direction: column;
  gap:4px;
  min-width: 0;
  padding: var(--ds-space-3) var(--ds-space-4);
  border-left: 1px solid var(--ds-color-border-default);
}
.ab-tel:nth-child(odd) {
  border-left: 0;
}
@media (min-width: 900px) {
  .ab-tel {
    border-left: 1px solid var(--ds-color-border-default);
  }
  .ab-tel:first-child {
    border-left: 0;
  }
}
.ab-tel-v {
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--ds-color-text-primary);
  overflow-wrap: anywhere;
}
.ab-tel-v.is-accent {
  color: var(--ds-color-brand);
}
.ab-tel-v.is-up {
  color: var(--up);
}
.ab-tel-v.is-warn {
  color: var(--warn);
}
.ab-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
  padding: var(--ds-space-3) var(--ds-space-4);
}

/* 结果 */
.ab-note {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: var(--ds-space-3) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-default);
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-placeholder);
}
.ab-note > svg {
  flex-shrink: 0;
  margin-top: 2px;
}

/* ══ 确认弹窗 ══ */
.ab-confirm {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-3);
}
.ab-confirm-text {
  font-size: var(--text-base);
  line-height: var(--leading-body);
  color: var(--ds-color-text-description);
}
.ab-confirm-phrase {
  padding:1px 6px;
  border-radius: var(--r-xs);
  background-color: var(--down-bg);
  color: var(--down);
  font-family: var(--ds-font-mono);
  font-weight: 600;
}
.ab-confirm-input {
  text-transform: uppercase;
}
</style>
