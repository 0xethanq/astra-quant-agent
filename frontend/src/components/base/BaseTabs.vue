<script setup lang="ts">
/** 选项卡导航：支持漫游 tabindex、方向键/Home/End 导航及可选 aria-controls 配对 */
import { ref, watchPostEffect } from 'vue';
import { useRovingTabs } from '../../composables/useRovingTabs';

const props = defineProps<{
  modelValue: string;
  items: { key: string; label: string; count?: number }[];
  /** tablist 的可访问组名（必填） */
  label: string;
  /** 分区 id 前缀：传入时自动绑定 aria-controls 与 tabpanel 配对 */
  baseId?: string;
}>();

const emit = defineEmits<{ (e: 'update:modelValue', v: string): void }>();

// Keep deep-linked tabs visible without scrolling the surrounding page.
const strip = ref<HTMLElement>();
watchPostEffect(() => {
  const index = props.items.findIndex(item => item.key === props.modelValue);
  const row = strip.value;
  const tab = row?.children[index] as HTMLElement | undefined;
  if (!row || !tab) return;
  const left = tab.getBoundingClientRect().left - row.getBoundingClientRect().left;
  const right = left + tab.offsetWidth - row.clientWidth;
  if (left < 0 || right > 0) row.scrollLeft += left < 0 ? left : right;
});

function select(key: string) {
  emit('update:modelValue', key);
}

// ←/→ 环绕移动、Home/End 跳首尾，聚焦时自动激活
const { setRef, onKeydown, roving } = useRovingTabs(
  () => props.items.length,
  (i) => select(props.items[i].key),
);
</script>

<template>
  <div
    class="flex items-center gap-1 overflow-x-auto overflow-y-hidden"
    ref="strip"
    role="tablist"
    :aria-label="label"
  >
    <button
      v-for="(it, idx) in items"
      :key="it.key"
      :ref="setRef(idx)"
      type="button"
      role="tab"
      class="relative shrink-0 px-3 py-2 text-sm font-medium transition-colors cursor-pointer"
      :class="
        modelValue === it.key
          ? 'text-[var(--ink-strong)]'
          : 'text-[var(--ink-2)] hover:text-[var(--ink-1)]'
      "
      :id="baseId ? `${baseId}-tab-${it.key}` : undefined"
      :aria-selected="modelValue === it.key"
      :tabindex="roving(modelValue === it.key)"
      :aria-controls="baseId ? `${baseId}-panel-${it.key}` : undefined"
      @click="select(it.key)"
      @keydown="onKeydown($event, idx)"
    >
      {{ it.label }}
      <span v-if="it.count !== undefined" class="num ml-1 text-xs" style="color: var(--ink-3)">{{ it.count }}</span>
      <span
        aria-hidden="true"
        class="tab-mark absolute inset-x-2 bottom-0 h-0.5 rounded-full"
        style="background-color: var(--accent)"
      />
    </button>
  </div>
</template>

<style scoped>
.tab-mark {
  transform: scaleX(0);
  opacity: 0;
  transition: transform var(--dur-base) var(--ease-out), opacity var(--dur-fast) var(--ease-out);
}
[aria-selected="true"] .tab-mark { transform: scaleX(1); opacity: 1; }
</style>
