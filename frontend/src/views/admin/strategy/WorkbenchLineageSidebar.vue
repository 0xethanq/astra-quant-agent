<script setup lang="ts">
import { computed } from 'vue';
import { useI18n } from '../../../composables/useI18n';
import { useTimezone } from '../../../composables/useTimezone';
import { fmtDateTime } from '../../../utils/format';
import { buildVersionLineageTree, type StrategyVersion } from './workbenchLogic';

const props = defineProps<{
  versions: StrategyVersion[];
  selectedId: string;
  activeId: string | null;
  favoriteIds: string[];
}>();

const emit = defineEmits<{
  (e: 'select', versionId: string): void;
  (e: 'compare-parent', payload: { childId: string; parentId: string }): void;
}>();

const { t } = useI18n();
const { activeTz } = useTimezone();
const nodes = computed(() => buildVersionLineageTree(props.versions));

function modeLabel(mode: string) {
  const key = `admin.strategy.workbenchMode.${mode}`;
  const label = t(key);
  return label === key ? mode : label;
}
</script>

<template>
  <details v-if="nodes.length" class="lineage-box">
    <summary class="lineage-summary">{{ t('admin.strategy.lineageTitle') }} ({{ nodes.length }})</summary>
    <ul class="lineage-list">
      <li
        v-for="node in nodes"
        :key="node.version.id"
        class="lineage-row"
        :class="{ 'is-selected': node.version.id === selectedId }"
        :style="{ paddingInlineStart: `${0.5 + node.depth * 1.1}rem` }"
      >
        <button
          type="button"
          class="lineage-select"
          @click="emit('select', node.version.id)"
        >
          <span v-if="node.depth > 0" class="lineage-branch" aria-hidden="true">└─</span>
          <span v-if="favoriteIds.includes(node.version.id)">★ </span>
          <strong>{{ node.version.name }}</strong>
          <span class="mono lineage-id">{{ node.version.id.slice(0, 8) }}</span>
          <span class="badge">{{ modeLabel(node.version.mode) }}</span>
          <span v-if="node.version.prompt_profile_id" class="badge mono">{{ node.version.prompt_profile_id }}</span>
          <span v-if="node.version.created_at" class="lineage-id mono">{{ fmtDateTime(node.version.created_at, activeTz).slice(5, 16) }}</span>
          <span v-if="node.version.id === activeId" class="badge badge-up">{{ t('admin.strategy.workbenchActiveBadge') }}</span>
        </button>
        <button
          v-if="node.version.parent_version_id && node.parentName"
          type="button"
          class="btn btn-ghost btn-sm"
          @click="emit('compare-parent', { childId: node.version.id, parentId: node.version.parent_version_id })"
        >
          {{ t('admin.strategy.lineageCompareParent') }}
        </button>
      </li>
    </ul>
  </details>
</template>

<style scoped>
.lineage-box {
  border: 1px solid var(--ds-color-border-subtle);
  border-radius: var(--r-ctl);
  padding: .55rem .8rem;
  background: var(--surface-1);
}
.lineage-summary { cursor: pointer; font-size: .85rem; font-weight: 500; }
.lineage-list { list-style: none; margin: .5rem 0 0; padding: 0; display: grid; gap: .3rem; }
.lineage-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .4rem; padding: .25rem .4rem; border-radius: var(--r-ctl); }
.lineage-row.is-selected { background: var(--surface-2); }
.lineage-select { display: inline-flex; flex-wrap: wrap; align-items: center; gap: .35rem; background: transparent; border: 0; color: inherit; cursor: pointer; text-align: left; font-size: .85rem; padding: 0; }
.lineage-branch, .lineage-id { opacity: .65; font-size: .78rem; }
</style>
