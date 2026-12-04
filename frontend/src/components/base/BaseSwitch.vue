<script setup lang="ts">
/** 开关控件（v-model 布尔；label / title 统一映射到 aria-label 与 title） */
import { computed } from 'vue';

const props = defineProps<{ modelValue: boolean; disabled?: boolean; label?: string; title?: string }>();
const emit = defineEmits<{ (e: 'update:modelValue', v: boolean): void }>();

const effectiveLabel = computed(() => props.label || props.title || undefined);

function toggle() {
  if (props.disabled) return;
  emit('update:modelValue', !props.modelValue);
}
</script>

<template>
  <button
    type="button"
    role="switch"
    class="switch"
    :aria-checked="modelValue"
    :aria-label="effectiveLabel"
    :title="effectiveLabel"
    :disabled="disabled"
    @click="toggle"
  />
</template>
