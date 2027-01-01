<script setup lang="ts">
/** KPI 指标单元（左内边距 px-4 对齐卡片头与 .fact 的 16px 左轨） */
import { computed, ref, useId } from 'vue';

const props = withDefaults(
  defineProps<{
    label: string;
    value: string;
    delta?: string;
    deltaTone?: 'up' | 'down' | 'muted' | 'warn';
    hint?: string;
    hero?: boolean;
    bare?: boolean;
  }>(),
  { deltaTone: 'muted', hero: false, bare: false },
);

const displayParts = computed(() => {
  if (props.hero && /\s+U$/.test(props.value)) {
    return { main: props.value.replace(/\s+U$/, ''), suffix: 'U' };
  }
  return { main: props.value, suffix: '' };
});

const showHint = ref(false);
const hintId = useId();

const toneVar = {
  up: 'var(--up)',
  down: 'var(--down)',
  warn: 'var(--warn)',
  muted: 'var(--ink-2)',
} as const;
</script>

<template>
  <div
    class="group flex min-w-0 flex-col justify-center overflow-hidden select-none"
    :class="bare ? 'px-0 py-1 gap-1.5' : 'px-4 py-3 gap-1'"
    :title="hint"
  >
    <div class="stat-label flex min-w-0 items-center justify-between gap-1">
      <slot name="icon" />
      <span class="truncate text-3xs font-medium text-[var(--ink-3)]">{{ label }}</span>
      <!-- 目标说明段由 v-if 控制挂载，仅展开时输出 aria-controls 避免悬空引用 -->
      <button
        v-if="hint"
        type="button"
        class="kpi-hint shrink-0 cursor-pointer opacity-0 group-hover:opacity-60 hover:!opacity-100 focus-visible:opacity-100 group-focus-within:opacity-60"
        :aria-label="hint"
        :aria-expanded="showHint"
        :aria-controls="showHint ? hintId : undefined"
        @click.stop="showHint = !showHint"
      >
        i
      </button>
    </div>

    <div class="stat-reading flex min-w-0 flex-wrap items-baseline gap-2" :class="bare ? '' : 'justify-between'">
      <span
        class="stat-num num truncate leading-none text-[var(--ink-strong)]"
        :class="hero ? 'text-3xl sm:text-4xl font-bold tracking-[-0.035em]' : 'text-lg sm:text-xl font-semibold tracking-[-0.02em]'"
      >{{ displayParts.main }}<span v-if="displayParts.suffix" class="ml-1.5 text-sm sm:text-base font-medium tracking-normal text-[var(--ink-3)]"> {{ displayParts.suffix }}</span></span>
      <div v-if="delta || $slots.extra" class="flex flex-wrap max-w-full min-w-0 items-center gap-1.5 [overflow-wrap:anywhere]">
        <span v-if="delta" class="num font-mono text-3xs font-semibold" :style="{ color: toneVar[deltaTone] }">{{ delta }}</span>
        <slot name="extra" />
      </div>
    </div>

    <Transition name="fade">
      <p v-if="hint && showHint" :id="hintId" class="text-4xs leading-snug font-sans text-[var(--ink-2)] mt-0.5">{{ hint }}</p>
    </Transition>
  </div>
</template>

<style scoped>
.stat-num {
  font-family: var(--ds-font-display);
}
.kpi-hint {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  padding: 0;
  border-radius: var(--r-pill);
  border: 1px solid var(--line-1);
  background: var(--surface-2);
  color: var(--ink-3);
  font-family: var(--font-mono);
  font-size: var(--text-4xs);
  font-style: normal;
  font-weight: 700;
  line-height: 1;
  transition: opacity var(--dur-fast) var(--ease-out), background-color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out), color var(--dur-fast) var(--ease-out);
}
/* 通过透明伪元素扩展可点击命中区 */
.kpi-hint::after {
  content: '';
  position: absolute;
  inset: -6px;
}
.kpi-hint:hover {
  background: var(--surface-3);
  color: var(--ink-1);
  border-color: var(--line-2);
}
</style>
