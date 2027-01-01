<script setup lang="ts">
import BaseCollapse from '../base/BaseCollapse.vue';

defineProps<{ items: { title: string; body: string }[] }>();
</script>

<template>
  <div class="text-sm [overflow-wrap:anywhere]">
    <template v-for="(item, index) in items" :key="index">
      <BaseCollapse v-if="item.title && item.body" :default-open="index === 0" chevron-first>
        <template #head>
          <span class="font-medium text-[var(--ink-strong)]">{{ item.title }}</span>
        </template>
        <p class="pb-2 leading-body text-[var(--ink-2)]">{{ item.body }}</p>
      </BaseCollapse>
      <p v-else class="py-2 leading-body">{{ item.body || item.title }}</p>
    </template>
  </div>
</template>
