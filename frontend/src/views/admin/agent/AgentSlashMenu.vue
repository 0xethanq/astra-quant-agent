<script setup lang="ts">
import { useI18n } from '../../../composables/useI18n';
import type { AgentSlashCommand } from './agentLogic';

const props = defineProps<{
  commands: AgentSlashCommand[];
  activeIndex: number;
}>();

const emit = defineEmits<{
  (e: 'select', cmd: AgentSlashCommand): void;
}>();

const { t } = useI18n();
</script>

<template>
  <div v-if="props.commands.length" class="asm-menu" role="listbox" :aria-label="t('admin.agent.slashMenuAria')">
    <button
      v-for="(cmd, idx) in props.commands"
      :key="cmd.command"
      type="button"
      role="option"
      :aria-selected="idx === props.activeIndex"
      class="asm-item"
      :class="{ 'is-active': idx === props.activeIndex }"
      @click="emit('select', cmd)"
    >
      <span class="asm-cmd mono">{{ cmd.command }}</span>
      <span class="asm-label">{{ t(cmd.labelKey) }}</span>
      <span class="asm-desc truncate">{{ t(cmd.descKey) }}</span>
    </button>
  </div>
</template>

<style scoped>
.asm-menu {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--sp-2);
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-strong);
  background-color: var(--ds-color-bg-surface-1);
  max-height: 220px;
  overflow-y: auto;
}
.asm-item {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  padding: var(--sp-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  border: 1px solid transparent;
  background: transparent;
  color: var(--ds-color-text-secondary);
  font-size: var(--text-xs);
  text-align: left;
  cursor: pointer;
}
.asm-item:hover,
.asm-item.is-active {
  background-color: var(--astra-brand-bg);
  border-color: var(--accent-line);
  color: var(--ds-color-text-primary);
}
.asm-cmd {
  font-weight: 600;
  color: var(--ds-color-brand);
  flex-shrink: 0;
}
.asm-label {
  font-weight: 500;
  flex-shrink: 0;
}
.asm-desc {
  color: var(--ds-color-text-placeholder);
  font-size: var(--text-4xs);
  flex: 1;
  min-width: 0;
}
</style>
