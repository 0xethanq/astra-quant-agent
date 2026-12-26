<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { RouterLink } from 'vue-router';
import BaseDrawer from '../../../components/base/BaseDrawer.vue';
import BaseLoadingAnnounce from '../../../components/base/BaseLoadingAnnounce.vue';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { DIFF_LINE_CLASS, formatDiffValue, parseUnifiedDiff } from '../agent/agentLogic';
import {
  buildAskAgentVersionQuery,
  changedSettings,
  formatSettingValue,
  type StrategyVersion,
  type VersionDetail,
  type VersionDiffPayload,
} from './workbenchLogic';

const props = defineProps<{
  open: boolean;
  versionId: string;
  versions: StrategyVersion[];
  defaultBaseId?: string | null;
}>();

const emit = defineEmits<{ (e: 'close'): void }>();

const { api } = useApi();
const { t } = useI18n();
const root = '/api/v1/admin/strategy-workbench';

const detailLoading = ref(false);
const diffLoading = ref(false);
const detailError = ref('');
const diffError = ref('');
const detail = ref<VersionDetail | null>(null);
const selectedBaseId = ref('');
const diff = ref<VersionDiffPayload | null>(null);

const settings = computed(() => changedSettings(diff.value?.field_diffs || []));
const compareCandidates = computed(() =>
  props.versions.filter((v) => v.id !== props.versionId),
);
const baseId = computed({
  get() {
    const ids = compareCandidates.value.map((version) => version.id);
    return [selectedBaseId.value, props.defaultBaseId, detail.value?.parent_version_id]
      .find((id) => id && ids.includes(id)) || ids[0] || '';
  },
  set(value) {
    selectedBaseId.value = value;
  },
});
const loading = computed(() => detailLoading.value || diffLoading.value);
const error = computed(() => detailError.value || diffError.value);

const parsedPromptDiff = computed(() =>
  parseUnifiedDiff((diff.value?.prompt_diff || []).join('\n')),
);
const frozenPromptText = computed(() => detail.value?.prompt_override || '');

watch(
  () => props.open ? props.versionId : '',
  async (versionId, _, onCleanup) => {
    selectedBaseId.value = '';
    detail.value = null;
    detailError.value = '';
    detailLoading.value = Boolean(versionId);
    if (!versionId) return;
    let current = true;
    onCleanup(() => { current = false; });
    try {
      const result = await api<VersionDetail>(`${root}/versions/${encodeURIComponent(versionId)}`);
      if (current) detail.value = result;
    } catch (err: any) {
      if (current) detailError.value = err?.message || 'load error';
    } finally {
      if (current) detailLoading.value = false;
    }
  },
  { immediate: true },
);

watch(
  [() => detail.value?.id, baseId],
  async ([targetId, comparisonId], _, onCleanup) => {
    diff.value = null;
    diffError.value = '';
    diffLoading.value = Boolean(targetId && comparisonId);
    if (!targetId || !comparisonId) return;
    let current = true;
    onCleanup(() => { current = false; });
    try {
      const query = new URLSearchParams({ base: comparisonId, target: targetId });
      const result = await api<VersionDiffPayload>(`${root}/diff?${query}`);
      if (current) diff.value = result;
    } catch (err: any) {
      if (current) diffError.value = err?.message || 'load error';
    } finally {
      if (current) diffLoading.value = false;
    }
  },
);
</script>

<template>
  <BaseDrawer
    :open="props.open"
    width="640px"
    :title="detail?.name || t('admin.strategy.workbenchDiffTitle')"
    :subtitle="detail ? `${detail.id.slice(0, 8)} · ${t(`admin.strategy.workbenchMode.${detail.mode}`)}` : ''"
    @close="emit('close')"
  >
    <div class="wdd-wrap">
      <BaseLoadingAnnounce :loading="loading" />
      <p v-if="error" role="alert" class="wdd-err">{{ error }}</p>

      <template v-if="detail">
        <section class="wdd-sec">
          <div class="wdd-meta-grid mono">
            <div><span>ID</span><strong>{{ detail.id }}</strong></div>
            <div><span>Mode</span><strong>{{ detail.mode }}</strong></div>
            <div><span>Schema</span><strong>{{ detail.schema_version || 'legacy' }}</strong></div>
            <div><span>Cadence</span><strong>{{ detail.cadence_minutes }}m</strong></div>
            <div><span>Exit</span><strong>{{ detail.exit_policy }}</strong></div>
            <div><span>Model</span><strong>{{ detail.model_binding?.model || '—' }}</strong></div>
          </div>
          <p v-if="detail.hypothesis" class="wdd-hyp">{{ detail.hypothesis }}</p>
          <div v-if="frozenPromptText" class="wdd-prompt-box">
            <span class="form-label">{{ t('admin.strategy.workbenchDiffPromptOverride') }}</span>
            <pre class="wdd-pre mono" tabindex="0">{{ frozenPromptText }}</pre>
          </div>
        </section>

        <section v-if="compareCandidates.length" class="wdd-sec">
          <label class="wdd-stack">
            <span class="form-label">{{ t('admin.strategy.workbenchDiffCompareWith') }}</span>
            <select v-model="baseId" class="field" :aria-label="t('admin.strategy.workbenchDiffCompareWith')">
              <option v-for="cand in compareCandidates" :key="cand.id" :value="cand.id">
                {{ cand.name }} · {{ cand.id.slice(0, 8) }}
              </option>
            </select>
          </label>
        </section>

        <template v-if="diff">
          <p
            v-if="!settings.length && !diff.risk_diffs.length && !diff.prompt_diff.length"
            class="wdd-empty"
          >
            {{ t('admin.strategy.workbenchDiffNoChanges') }}
          </p>

          <section v-if="settings.length" class="wdd-sec">
            <h4 class="wdd-sub">
              {{ t('admin.strategy.workbenchDiffFieldChanges', undefined, { count: settings.length }) }}
            </h4>
            <div class="wdd-table-wrap">
              <table class="table" :aria-label="t('admin.strategy.workbenchDiffTitle')">
                <thead>
                  <tr>
                    <th scope="col">Field</th>
                    <th scope="col">{{ t('admin.strategy.workbenchBefore') }}</th>
                    <th scope="col">{{ t('admin.strategy.workbenchAfter') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="fd in settings" :key="fd.field">
                    <th scope="row" class="mono">{{ fd.field }}</th>
                    <td class="mono">{{ formatSettingValue(fd.before) }}</td>
                    <td class="mono">{{ formatSettingValue(fd.after) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section v-if="diff.risk_diffs.length" class="wdd-sec">
            <h4 class="wdd-sub">
              {{ t('admin.strategy.workbenchDiffRiskChanges', undefined, { count: diff.risk_diffs.length }) }}
            </h4>
            <div class="wdd-table-wrap">
              <table class="table" :aria-label="t('admin.strategy.workbenchAccountRiskKey')">
                <thead>
                  <tr>
                    <th scope="col">{{ t('admin.strategy.workbenchAccountRiskKey') }}</th>
                    <th scope="col">{{ t('admin.strategy.workbenchBefore') }}</th>
                    <th scope="col">{{ t('admin.strategy.workbenchAfter') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="rd in diff.risk_diffs" :key="rd.key">
                    <th scope="row" class="mono">{{ rd.key }}</th>
                    <td class="mono num">{{ formatDiffValue(rd.before) }}</td>
                    <td class="mono num">{{ formatDiffValue(rd.after) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section v-if="diff.prompt_diff.length" class="wdd-sec">
            <h4 class="wdd-sub">
              {{ t('admin.strategy.workbenchDiffPromptChanges', undefined, { count: diff.prompt_diff.length }) }}
            </h4>
            <div class="diff-view" tabindex="0">
              <span
                v-for="(line, idx) in parsedPromptDiff"
                :key="idx"
                class="diff-line"
                :class="DIFF_LINE_CLASS[line.kind]"
              >{{ line.text || ' ' }}</span>
            </div>
          </section>
        </template>
      </template>
    </div>

    <template #footer>
      <RouterLink
        v-if="detail"
        :to="{ path: '/admin/agent', query: buildAskAgentVersionQuery(detail) }"
        class="btn btn-primary btn-sm"
        @click="emit('close')"
      >
        {{ t('admin.strategy.workbenchAskAgent') }}
      </RouterLink>
    </template>
  </BaseDrawer>
</template>

<style scoped>
.wdd-wrap,
.wdd-sec {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-3);
}
.wdd-meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--ds-space-2);
  font-size: var(--text-xs);
}
.wdd-meta-grid > div {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--sp-2);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
}
.wdd-meta-grid span {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.wdd-hyp,
.wdd-empty {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-secondary);
}
.wdd-err {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--down);
}
.wdd-prompt-box {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.wdd-pre {
  margin: 0;
  padding: var(--sp-3);
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  background-color: var(--surface-1);
  font-size: var(--text-xs);
  max-height: 200px;
  overflow: auto;
  white-space: pre-wrap;
}
.wdd-sub {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.wdd-table-wrap {
  overflow-x: auto;
}
.wdd-stack {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  min-width: 0;
}
</style>
