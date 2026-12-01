<script setup lang="ts">
/**
 * 右侧滑出抽屉 —— 详情透视专用：列表上下文不丢，看完即关。
 * 规则：任何"看详情"一律 Drawer，禁止全屏跳转或嵌套弹窗。
 */
import { onBeforeUnmount, ref, watch, useId } from 'vue';
import { X } from 'lucide-vue-next';
import { useI18n } from '../../composables/useI18n';
import { useModalFocus } from '../../composables/useModalFocus';

const { t } = useI18n();
const titleId = useId();

const props = withDefaults(
  defineProps<{
    open: boolean;
    title?: string;
    subtitle?: string;
    width?: string;
    closeOnScrim?: boolean;
  }>(),
  { closeOnScrim: true, width: '580px' },
);

const emit = defineEmits<{ (e: 'close'): void }>();

const panel = ref<HTMLElement | null>(null);

/* 批 42：与 BaseDialog / TrajectoryPanel 共用同一份焦点管理（见 useModalFocus 头注）。 */
const { sync: syncModalFocus, release: releaseModalFocus } = useModalFocus(panel, () => emit('close'));

watch(() => props.open, syncModalFocus);

onBeforeUnmount(releaseModalFocus);
</script>

<template>
  <Teleport to="body">
    <Transition name="fade">
      <div v-if="open" class="fixed inset-0" style="z-index: var(--z-drawer)">
        <div class="absolute inset-0 backdrop-blur-[6px]" style="background-color: var(--overlay-scrim)" @mousedown="closeOnScrim && emit('close')" />
        <Transition name="drawer" appear>
          <aside
            v-if="open"
            ref="panel"
            tabindex="-1"
            role="dialog"
            aria-modal="true"
            :aria-labelledby="title || $slots.title ? titleId : undefined"
            class="absolute inset-y-0 right-0 flex flex-col outline-none"
            :style="{
              width: `min(${width}, 96vw)`,
              backgroundColor: 'var(--ds-color-bg-overlay)',
              backgroundImage: 'var(--grad-surface)',
              backdropFilter: 'blur(28px) saturate(180%)',
              WebkitBackdropFilter: 'blur(28px) saturate(180%)',
              borderLeft: '1px solid var(--line-2)',
              boxShadow: 'var(--shadow-dialog)',
            }"
          >
            <header
              class="flex items-start justify-between gap-4 px-5 py-4 shrink-0"
              style="border-bottom: 1px solid var(--line-1)"
            >
              <div class="min-w-0">
                <h3 :id="titleId" class="truncate text-md font-semibold" style="color: var(--ink-strong)">
                  <slot name="title">{{ title }}</slot>
                </h3>
                <p v-if="subtitle || $slots.subtitle" class="mt-0.5 truncate text-xs" style="color: var(--ink-2)">
                  <slot name="subtitle">{{ subtitle }}</slot>
                </p>
              </div>
              <div class="flex items-center gap-1 shrink-0">
                <slot name="actions" />
                <button type="button" class="btn btn-quiet btn-icon" :title="t('common.close')" :aria-label="t('common.close')" @click="emit('close')"><X /></button>
              </div>
            </header>
            <div class="scroll-y flex-1 px-5 py-4">
              <slot />
            </div>
            <footer
              v-if="$slots.footer"
              class="flex items-center justify-end gap-2 px-5 py-3.5 shrink-0"
              style="border-top: 1px solid var(--line-1)"
            >
              <slot name="footer" />
            </footer>
          </aside>
        </Transition>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.drawer-enter-active,
.drawer-leave-active {
  transition: transform var(--dur-slow) var(--ease-out), opacity var(--dur-slow) var(--ease-out);
}
.drawer-enter-from,
.drawer-leave-to {
  transform: translateX(28px);
  opacity: 0.4;
}
</style>
