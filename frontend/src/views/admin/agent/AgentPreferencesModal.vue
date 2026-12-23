<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue';
import { BookmarkPlus, Trash2, X } from 'lucide-vue-next';
import { useI18n } from '../../../composables/useI18n';
import type { AgentPreferenceItem } from './agentLogic';

const props = defineProps<{
  preferences: AgentPreferenceItem[];
  isSuperadmin: boolean;
  busy?: boolean;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'add', payload: { content: string; category: string }): void;
  (e: 'remove', prefId: string): void;
}>();

const { t } = useI18n();
const newContent = ref('');
const newCategory = ref('general');

function submitAdd() {
  const clean = newContent.value.trim();
  if (!clean || !props.isSuperadmin || props.busy) return;
  emit('add', { content: clean, category: newCategory.value });
  newContent.value = '';
}

function onKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape') emit('close');
}

onMounted(() => window.addEventListener('keydown', onKeydown));
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown));
</script>

<template>
  <div class="apf-backdrop" role="dialog" aria-modal="true" :aria-label="t('admin.agent.prefsTitle')">
    <div class="apf-scrim" @click="emit('close')" />
    <section class="apf-panel">
      <header class="apf-head">
        <div class="apf-title-wrap">
          <h2 class="apf-title">{{ t('admin.agent.prefsTitle') }}</h2>
          <p class="apf-desc">{{ t('admin.agent.prefsDesc') }}</p>
        </div>
        <button
          type="button"
          class="btn btn-quiet btn-icon btn-sm"
          :aria-label="t('common.close')"
          @click="emit('close')"
        >
          <X :size="15" />
        </button>
      </header>

      <div v-if="props.isSuperadmin" class="apf-form">
        <select
          v-model="newCategory"
          class="field apf-select"
          :aria-label="t('admin.agent.prefsCategoryAria')"
        >
          <option value="general">{{ t('admin.agent.prefsCatGeneral') }}</option>
          <option value="style">{{ t('admin.agent.prefsCatStyle') }}</option>
          <option value="risk_focus">{{ t('admin.agent.prefsCatRisk') }}</option>
          <option value="reporting">{{ t('admin.agent.prefsCatReporting') }}</option>
        </select>
        <input
          v-model="newContent"
          type="text"
          class="field apf-input"
          :aria-label="t('admin.agent.prefsInputPlaceholder')"
          :placeholder="t('admin.agent.prefsInputPlaceholder')"
          @keydown.enter.prevent="submitAdd"
        />
        <button
          type="button"
          class="btn btn-primary btn-sm"
          :disabled="props.busy || !newContent.trim()"
          @click="submitAdd"
        >
          <BookmarkPlus :size="14" />
          <span>{{ t('admin.agent.prefsAddBtn') }}</span>
        </button>
      </div>

      <div class="apf-list scroll-area">
        <p v-if="!props.preferences.length" class="apf-empty">{{ t('admin.agent.prefsEmpty') }}</p>
        <article v-for="pref in props.preferences" :key="pref.id" class="apf-item">
          <div class="apf-item-body">
            <span class="badge mono">{{ pref.category }}</span>
            <p class="apf-item-text">{{ pref.content }}</p>
          </div>
          <button
            v-if="props.isSuperadmin"
            type="button"
            class="btn btn-quiet btn-icon btn-sm is-danger"
            :disabled="props.busy"
            :aria-label="t('admin.agent.prefsDeleteAria')"
            @click="emit('remove', pref.id)"
          >
            <Trash2 :size="13" />
          </button>
        </article>
      </div>
    </section>
  </div>
</template>

<style scoped>
.apf-backdrop {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: grid;
  place-items: center;
  padding: var(--ds-space-4);
}
.apf-scrim {
  position: absolute;
  inset: 0;
  background-color: var(--overlay-scrim, rgba(0, 0, 0, 0.5));
}
.apf-panel {
  position: relative;
  z-index: 1;
  width: 100%;
  max-width: 560px;
  max-height: 80vh;
  display: flex;
  flex-direction: column;
  border-radius: var(--r-card);
  border: 1px solid var(--ds-color-border-strong);
  background-color: var(--ds-color-bg-surface-1);
  overflow: hidden;
}
.apf-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3) var(--ds-space-4);
  border-bottom: 1px solid var(--ds-color-border-subtle);
}
.apf-title-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.apf-title {
  margin: 0;
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.apf-desc {
  margin: 0;
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.apf-form {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--ds-space-3) var(--ds-space-4);
  border-bottom: 1px solid var(--ds-color-border-subtle);
  flex-wrap: wrap;
}
.apf-select {
  width: 120px;
}
.apf-input {
  flex: 1;
  min-width: 180px;
}
.apf-list {
  flex: 1;
  min-height: 120px;
  overflow-y: auto;
  padding: var(--ds-space-3) var(--ds-space-4);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.apf-empty {
  margin: var(--ds-space-4) 0;
  text-align: center;
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
}
.apf-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  padding: var(--sp-3) var(--ds-space-3);
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-subtle);
  background-color: var(--ds-color-bg-surface-inset);
}
.apf-item-body {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  min-width: 0;
  flex: 1;
}
.apf-item-text {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-primary);
  word-break: break-word;
}
</style>
