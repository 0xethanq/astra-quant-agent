<script setup lang="ts">
/** 空状态占位组件（复用 .state-block 骨架，支持 text / desc / icon 与 #action 插槽） */
import { Inbox } from 'lucide-vue-next';
import type { Component } from 'vue';

withDefaults(defineProps<{ text: string; desc?: string; icon?: Component }>(), {});
</script>

<template>
  <div class="state-block">
    <span class="state-icon" :class="{ 'empty-orbit': !icon }" aria-hidden="true">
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
.state-block .empty-orbit {
  position: relative;
  width: 40px;
  height: 40px;
  border-radius: var(--r-pill);
  color: var(--brand);
  background: var(--brand-bg);
}
.empty-orbit::before {
  content: '';
  position: absolute;
  inset: var(--sp-4) -10px;
  transform: rotate(-25deg);
  border: 1px solid var(--astra-brand-line);
  border-radius: 50%;
}
.empty-orbit::after {
  content: '';
  position: absolute;
  top: var(--sp-1);
  right: 0;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ds-color-spark);
}
.state-action {
  margin-top: var(--ds-space-1);
}
</style>
