<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { AlertTriangle, ArrowRight } from 'lucide-vue-next';
import BaseDialog from '../../../components/base/BaseDialog.vue';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import HandoffCounts from './HandoffCounts.vue';
import type { StrategyReview, StrategyVersion, VersionDiffPayload } from './workbenchLogic';

const props = defineProps<{
  open: boolean;
  accountScope: string;
  accountMode: string;
  currentPrimary: StrategyVersion | null;
  target: StrategyVersion | null;
  canMoveOldToShadow: boolean;
  busy: boolean;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'confirm', payload: { versionId: string; reviewId: string; movePreviousToShadow: boolean }): void;
}>();

const { api } = useApi();
const { t } = useI18n();

const movePreviousToShadow = ref(false);
const diffSummary = ref<VersionDiffPayload['summary'] | null>(null);
const handoffPreview = ref<StrategyReview['handoff_preview'] | null>(null);
const loadingMeta = ref(false);
const reviewId = ref('');

const isLive = computed(() => String(props.accountMode || '').toLowerCase() === 'live');

watch(
  [() => props.open, () => props.target?.id, () => props.currentPrimary?.id, () => props.accountScope],
  async ([isOpen, targetId, baseId], _, onCleanup) => {
    let stale = false;
    onCleanup(() => { stale = true; });
    movePreviousToShadow.value = false;
    diffSummary.value = null;
    handoffPreview.value = null;
    reviewId.value = '';
    if (!isOpen || !targetId) return;
    loadingMeta.value = true;
    try {
      const [diffRes, revRes] = await Promise.all([
        baseId && baseId !== targetId
          ? api<VersionDiffPayload>(
              `/api/v1/admin/strategy-workbench/diff?base=${encodeURIComponent(baseId)}&target=${encodeURIComponent(targetId)}`,
            ).catch(() => null)
          : Promise.resolve(null),
        api<StrategyReview>(
          `/api/v1/admin/strategy-workbench/review?candidate=${encodeURIComponent(targetId)}`,
        ).catch(() => null),
      ]);
      if (stale) return;
      diffSummary.value = diffRes?.summary || null;
      if (revRes?.account_scope === props.accountScope && (revRes.baseline?.id ?? null) === (baseId ?? null)) {
        handoffPreview.value = revRes.handoff_preview || null;
        if (revRes.candidate.id === targetId && revRes.verdict?.status !== 'reject') reviewId.value = revRes.review_id;
      }
    } finally {
      if (!stale) loadingMeta.value = false;
    }
  },
  { immediate: true },
);

function submitConfirm() {
  if (!props.target || props.busy || !reviewId.value) return;
  emit('confirm', {
    versionId: props.target.id,
    reviewId: reviewId.value,
    movePreviousToShadow: Boolean(props.canMoveOldToShadow && movePreviousToShadow.value),
  });
}
</script>

<template>
  <BaseDialog
    :open="open"
    :title="t('admin.strategy.switchModalTitle')"
    size="md"
    @close="emit('close')"
  >
    <div v-if="target" class="sw-body">
      <div class="sw-pair">
        <div class="sw-tile">
          <span class="sw-label">{{ t('admin.strategy.switchModalFrom') }}</span>
          <strong>{{ currentPrimary?.name || t('admin.strategy.activeBannerDefault') }}</strong>
          <span v-if="currentPrimary" class="sw-muted mono">
            {{ currentPrimary.id.slice(0, 8) }} · {{ t('admin.strategy.workbenchCadence', undefined, { minutes: currentPrimary.cadence_minutes }) }}
          </span>
        </div>
        <ArrowRight :size="16" class="sw-arrow shrink-0" aria-hidden="true" />
        <div class="sw-tile sw-tile-target">
          <span class="sw-label">{{ t('admin.strategy.switchModalTo') }}</span>
          <strong>{{ target.name }}</strong>
          <span class="sw-muted mono">
            {{ target.id.slice(0, 8) }} · {{ t('admin.strategy.workbenchCadence', undefined, { minutes: target.cadence_minutes }) }}
          </span>
        </div>
      </div>

      <p class="sw-notice" :class="isLive ? 'is-live' : 'is-demo'" role="status">
        <AlertTriangle v-if="isLive" :size="14" class="shrink-0" aria-hidden="true" />
        <span>{{ t(isLive ? 'admin.strategy.switchModalLiveWarn' : 'admin.strategy.switchModalDemoNote') }}</span>
      </p>

      <p v-if="!loadingMeta && !reviewId" role="alert">{{ t('admin.strategy.reviewError') }}</p>
      <div v-if="diffSummary" class="sw-meta mono">
        {{ t('admin.strategy.switchModalDiffSummary', undefined, {
          fields: diffSummary.field_changes,
          risks: diffSummary.risk_changes,
          lines: diffSummary.prompt_diff_lines,
        }) }}
      </div>

      <div v-if="handoffPreview" class="sw-handoff">
        <div class="sw-handoff-head">
          <strong>{{ t('admin.strategy.handoffPreviewTitle') }}</strong>
          <HandoffCounts :preview="handoffPreview" />
        </div>
        <p class="sw-muted">{{ handoffPreview.behavior_summary }}</p>
      </div>
      <p v-else-if="loadingMeta" class="sw-muted">{{ t('common.loading') }}</p>

      <label v-if="canMoveOldToShadow && currentPrimary" class="sw-check">
        <input v-model="movePreviousToShadow" type="checkbox" class="sw-check-box" :disabled="busy" />
        <span>{{ t('admin.strategy.switchModalMoveOldLabel', undefined, { name: currentPrimary.name }) }}</span>
      </label>

      <div class="sw-actions">
        <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="emit('close')">
          {{ t('admin.strategy.switchModalCancelBtn') }}
        </button>
        <button type="button" class="btn btn-primary btn-sm" :disabled="busy || !reviewId" @click="submitConfirm">
          {{ t('admin.strategy.switchModalConfirmBtn') }}
        </button>
      </div>
    </div>
  </BaseDialog>
</template>

<style scoped>
.sw-body {
  display: grid;
  gap: var(--ds-space-3);
}
.sw-pair {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: var(--ds-space-2);
}
.sw-tile {
  display: grid;
  gap: var(--sp-1);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-2);
  min-width: 0;
}
.sw-tile-target {
  border-color: var(--ds-color-border-input-focus);
}
.sw-label,
.sw-muted,
.sw-meta {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sw-arrow {
  color: var(--ds-color-text-description);
}
.sw-notice {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-2);
  margin: 0;
  padding: var(--sp-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  font-size: var(--text-xs);
}
.sw-notice.is-live {
  border: 1px solid var(--warn-line);
  background: var(--warn-bg);
  color: var(--warn);
}
.sw-notice.is-demo {
  border: 1px solid var(--ds-color-border-subtle);
  background: var(--surface-2);
  color: var(--ds-color-text-secondary);
}
.sw-handoff {
  display: grid;
  gap: var(--sp-1);
  padding: var(--sp-2) var(--ds-space-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
}
.sw-handoff-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
}
.sw-check {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
  cursor: pointer;
}
.sw-check-box:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.sw-actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--sp-2);
}
@media (max-width: 640px) {
  .sw-pair {
    grid-template-columns: 1fr;
  }
  .sw-arrow {
    justify-self: center;
    transform: rotate(90deg);
  }
}
</style>
