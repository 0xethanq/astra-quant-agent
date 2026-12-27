<script setup lang="ts">
import DecisionLab from './insights/DecisionLab.vue'
import { defineAsyncComponent, provide } from 'vue';
import { useLlmConfig } from '../../composables/useLlmConfig';
import { LLM_KEY } from './llm/injection';
import ProviderListView from './llm/ProviderListView.vue';
const ProviderDetailView = defineAsyncComponent(() => import('./llm/ProviderDetailView.vue'));
const RemoteFetchDialog = defineAsyncComponent(() => import('./llm/RemoteFetchDialog.vue'));
const ModelEditDialog = defineAsyncComponent(() => import('./llm/ModelEditDialog.vue'));

const llm = useLlmConfig();
provide(LLM_KEY, llm);

const { currentView, selectedProvider } = llm;
</script>

<template>
  <div class="llm-stage">
    <DecisionLab v-if="currentView === 'list'" />
    <ProviderListView v-if="currentView === 'list'" />
    <ProviderDetailView v-else-if="currentView === 'detail' && selectedProvider" />

    <RemoteFetchDialog />
    <ModelEditDialog />
  </div>
</template>

<style scoped>
.llm-stage {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
  width: 100%;
  min-width: 0;
  overflow-x: hidden;
  font-size: var(--text-base);
}
</style>
