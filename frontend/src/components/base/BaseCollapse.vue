<script setup lang="ts">
/** 折叠区：标题行 + chevron，外层保留 v-show 保障 aria-controls 合法，内容首次展开才挂载 */
import { ref, useId, watch } from 'vue';
import { ChevronDown } from 'lucide-vue-next';

const props = withDefaults(
  defineProps<{ defaultOpen?: boolean; chevronFirst?: boolean }>(),
  { defaultOpen: false },
);

const open = ref(props.defaultOpen);
const hasOpened = ref(props.defaultOpen);
const contentId = useId();

watch(open, (val) => {
  if (val) hasOpened.value = true;
});
</script>

<template>
  <div class="border-t border-[var(--line-1)] first:border-t-0">
    <button type="button"
      class="flex w-full items-center gap-2 rounded-xs px-1 -mx-1 py-2.5 text-left transition-colors hover:bg-[var(--surface-2)]/60 cursor-pointer"
      :aria-expanded="open"
      :aria-controls="contentId"
      @click="open = !open"
    >
      <ChevronDown
        v-if="!chevronFirst"
        class="h-3.5 w-3.5 shrink-0 transition-transform duration-150"
        :class="open ? '' : '-rotate-90'"
        style="color: var(--ink-3)"
      />
      <span class="min-w-0 flex-1"><slot name="head" /></span>
      <ChevronDown
        v-if="chevronFirst"
        class="h-3.5 w-3.5 shrink-0 transition-transform duration-150"
        :class="open ? '' : '-rotate-90'"
        style="color: var(--ink-3)"
      />
    </button>
    <Transition name="fold">
      <div :id="contentId" v-show="open" class="grid" :inert="!open">
        <div class="min-w-0"><div v-if="hasOpened" class="pt-2 pb-1"><slot /></div></div>
      </div>
    </Transition>
  </div>
</template>
