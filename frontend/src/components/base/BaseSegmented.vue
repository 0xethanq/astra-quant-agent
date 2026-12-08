<script setup lang="ts" generic="T extends string | number">
/** 分段选择器：v-model + options，遵循 WAI-ARIA Tabs 键盘漫游交互 */
import { type Component } from 'vue';
import { useRovingTabs } from '../../composables/useRovingTabs';

const props = defineProps<{
  modelValue: T;
  options: { value: T; label?: string; icon?: Component; title?: string }[];
  large?: boolean;
  disabled?: boolean;
  /** tablist 的可访问组名（必填） */
  label: string;
}>();

const emit = defineEmits<{ (e: 'update:modelValue', v: T): void }>();

// 双向（↑/↓ 与 ←/→）支持横向与纵向排布的键盘切换
const { setRef, onKeydown, roving } = useRovingTabs(
  () => props.options.length,
  (i) => {
    if (!props.disabled) emit('update:modelValue', props.options[i].value);
  },
);
</script>

<template>
  <div class="seg" :class="[large && 'seg-lg', disabled && 'is-disabled']" role="tablist" :aria-label="label">
    <button
      v-for="(opt, idx) in options"
      :key="String(opt.value)"
      :ref="setRef(idx)"
      type="button"
      role="tab"
      class="seg-tab"
      :disabled="disabled"
      :aria-selected="modelValue === opt.value"
      :tabindex="roving(modelValue === opt.value)"
      :class="{ 'seg-on': modelValue === opt.value }"
      :title="opt.title"
      @click="!disabled && $emit('update:modelValue', opt.value)"
      @keydown="onKeydown($event, idx)"
    >
      <component v-if="opt.icon" :is="opt.icon" class="h-3.5 w-3.5" aria-hidden="true" />
      <span v-if="opt.label">{{ opt.label }}</span>
    </button>
  </div>
</template>
