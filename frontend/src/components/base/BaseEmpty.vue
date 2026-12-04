<script setup lang="ts">
/** 空状态占位组件（复用 .state-block 骨架，支持 text / desc / icon 与 #action 插槽） */
import { Inbox } from 'lucide-vue-next';
import type { Component } from 'vue';

withDefaults(defineProps<{ text: string; desc?: string; icon?: Component }>(), {});
</script>

<template>
  <div class="state-block">
    <span class="state-icon">
      <component :is="icon || Inbox" :size="17" />
    </span>
    <p class="state-title">{{ text }}</p>
    <p v-if="desc" class="state-desc">{{ desc }}</p>
    <div v-if="$slots.action" class="state-action">
      <slot name="action" />
    </div>
  </div>
</template>

<style scoped>
.state-action {
  margin-top: var(--ds-space-1);
}
</style>
