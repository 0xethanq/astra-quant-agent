<script setup lang="ts">
import BaseDrawer from '../../../components/base/BaseDrawer.vue';
import { useI18n } from '../../../composables/useI18n';
import SuiteCatalog from './SuiteCatalog.vue';

defineProps<{ open: boolean }>();
const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'select-url', url: string): void;
}>();
const { t } = useI18n();
</script>

<template>
  <BaseDrawer
    :open="open"
    :title="t('admin.strategy.hubCatalogTitle')"
    :subtitle="t('admin.strategy.hubCatalogDesc')"
    width="640px"
    @close="emit('close')"
  >
    <SuiteCatalog v-if="open" @select-url="emit('select-url', $event); emit('close')" />
  </BaseDrawer>
</template>
