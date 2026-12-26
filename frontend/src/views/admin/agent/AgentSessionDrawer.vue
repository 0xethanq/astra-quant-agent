<script setup lang="ts">
import { computed, nextTick, ref } from 'vue';
import {
  Check,
  Download,
  MessageSquare,
  Pencil,
  Pin,
  Plus,
  Search,
  Trash2,
  X,
} from 'lucide-vue-next';
import { useI18n } from '../../../composables/useI18n';

const props = defineProps<{
  sessions: any[];
  activeSessionId: string;
  runningIds?: string[];
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'select', sessionId: string): void;
  (e: 'create'): void;
  (e: 'delete', sessionId: string): void;
  (e: 'rename', payload: { sessionId: string; title: string }): void;
  (e: 'toggle-pin', payload: { sessionId: string; pinned: boolean }): void;
  (e: 'export', sessionId: string): void;
}>();

const { t } = useI18n();
const searchQuery = ref('');
const editingId = ref('');
const editingTitle = ref('');
const editInputRef = ref<HTMLInputElement | null>(null);

const runningSet = computed(() => new Set(props.runningIds || []));

const filteredSessions = computed(() => {
  const q = searchQuery.value.trim().toLowerCase();
  const base = (props.sessions || []).filter((s) => {
    if (!q) return true;
    return String(s.title || '').toLowerCase().includes(q)
      || String(s.actor || '').toLowerCase().includes(q);
  });
  return [...base].sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)));
});

function startRename(sess: any) {
  editingId.value = String(sess.id);
  editingTitle.value = String(sess.title || '');
  nextTick(() => {
    const el = Array.isArray(editInputRef.value) ? editInputRef.value[0] : editInputRef.value;
    el?.focus();
    el?.select();
  });
}

function cancelRename() {
  editingId.value = '';
  editingTitle.value = '';
}

function commitRename(sessionId: string) {
  const clean = editingTitle.value.trim();
  if (clean) {
    emit('rename', { sessionId, title: clean });
  }
  cancelRename();
}

function isRunning(sess: any): boolean {
  return Boolean(sess?.is_running || runningSet.value.has(String(sess?.id || '')));
}
</script>

<template>
  <aside class="ag-sess-rail" :aria-label="t('admin.agent.historyDrawerAria')">
    <header class="ag-sess-head">
      <span class="ag-sess-title">{{ t('admin.agent.sessionsTitle') }}</span>
      <div class="ag-sess-actions">
        <button
          type="button"
          class="btn btn-primary btn-sm"
          @click="emit('create')"
        >
          <Plus :size="13" />
          <span>{{ t('admin.agent.newSession') }}</span>
        </button>
        <button
          type="button"
          class="btn btn-quiet btn-icon btn-sm"
          :aria-label="t('admin.agent.closeHistoryDrawer')"
          :title="t('admin.agent.closeHistoryDrawer')"
          @click="emit('close')"
        >
          <X :size="14" />
        </button>
      </div>
    </header>

    <div class="ag-sess-search-wrap">
      <Search :size="13" class="ag-sess-search-icon" />
      <input
        v-model="searchQuery"
        type="search"
        class="ag-sess-search"
        :aria-label="t('admin.agent.sessionSearchPlaceholder')"
        :placeholder="t('admin.agent.sessionSearchPlaceholder')"
      />
    </div>

    <div class="ag-sess-list scroll-area">
      <p v-if="!filteredSessions.length" class="ag-sess-empty">
        {{ searchQuery.trim() ? t('admin.agent.sessionSearchEmpty') : t('admin.agent.sessionsEmpty') }}
      </p>

      <div
        v-for="sess in filteredSessions"
        :key="sess.id"
        class="ag-sess-row"
        :class="{ 'is-active': sess.id === props.activeSessionId, 'is-pinned': sess.pinned }"
      >
        <template v-if="editingId === sess.id">
          <input
            ref="editInputRef"
            v-model="editingTitle"
            type="text"
            maxlength="80"
            class="field ag-sess-edit-input"
            :aria-label="t('admin.agent.renameSessionAria')"
            @keydown.enter.prevent="commitRename(sess.id)"
            @keydown.escape.prevent="cancelRename"
          />
          <button
            type="button"
            class="btn btn-quiet btn-icon btn-sm"
            :aria-label="t('common.save')"
            @click="commitRename(sess.id)"
          >
            <Check :size="13" />
          </button>
          <button
            type="button"
            class="btn btn-quiet btn-icon btn-sm"
            :aria-label="t('common.cancel')"
            @click="cancelRename"
          >
            <X :size="13" />
          </button>
        </template>

        <template v-else>
          <button
            type="button"
            class="ag-sess-select"
            @click="emit('select', sess.id)"
          >
            <span v-if="isRunning(sess)" class="ag-sess-pulse" :title="t('admin.agent.sessionRunningBadge')" />
            <Pin v-else-if="sess.pinned" :size="12" class="ag-sess-pin-icon shrink-0" />
            <MessageSquare v-else :size="13" class="shrink-0" />
            <span class="truncate">{{ sess.title || t('admin.agent.sessionDefaultTitle') }}</span>
            <span
              v-if="Number(sess.pending_proposals_count || 0) > 0"
              class="ag-sess-pending mono num"
              :title="t('admin.agent.sessionPendingProposals')"
            >
              {{ sess.pending_proposals_count }}
            </span>
          </button>

          <div class="ag-sess-row-ops">
            <button
              type="button"
              class="btn btn-quiet btn-icon btn-sm"
              :aria-label="sess.pinned ? t('admin.agent.unpinSessionAria') : t('admin.agent.pinSessionAria')"
              :title="sess.pinned ? t('admin.agent.unpinSessionAria') : t('admin.agent.pinSessionAria')"
              @click.stop="emit('toggle-pin', { sessionId: sess.id, pinned: !sess.pinned })"
            >
              <Pin :size="12" :class="{ 'ag-sess-pin-icon': sess.pinned }" />
            </button>
            <button
              type="button"
              class="btn btn-quiet btn-icon btn-sm"
              :aria-label="t('admin.agent.renameSessionAria')"
              :title="t('admin.agent.renameSessionAria')"
              @click.stop="startRename(sess)"
            >
              <Pencil :size="12" />
            </button>
            <button
              type="button"
              class="btn btn-quiet btn-icon btn-sm"
              :aria-label="t('admin.agent.exportSessionAria')"
              :title="t('admin.agent.exportSessionAria')"
              @click.stop="emit('export', sess.id)"
            >
              <Download :size="12" />
            </button>
            <button
              type="button"
              class="btn btn-quiet btn-icon btn-sm is-danger"
              :aria-label="t('admin.agent.deleteSessionAria')"
              :title="t('admin.agent.deleteSessionTitle')"
              @click.stop="emit('delete', sess.id)"
            >
              <Trash2 :size="12" />
            </button>
          </div>
        </template>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.ag-sess-rail {
  width: 264px;
  flex: 0 0 264px;
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background-color: var(--ds-color-bg-surface-1);
  border-right: 1px solid var(--ds-color-border-subtle);
  overflow: hidden;
}
.ag-sess-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  padding: var(--sp-3) var(--ds-space-3);
  min-height: 44px;
  border-bottom: 1px solid var(--ds-color-border-subtle);
  flex-shrink: 0;
}
.ag-sess-title {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ag-sess-actions {
  display: flex;
  align-items: center;
  gap: var(--sp-1);
}
.ag-sess-search-wrap {
  position: relative;
  display: flex;
  align-items: center;
  padding: var(--sp-3) var(--ds-space-3);
  border-bottom: 1px solid var(--ds-color-border-subtle);
  flex-shrink: 0;
}
.ag-sess-search-icon {
  position: absolute;
  left: 20px;
  color: var(--ds-color-text-placeholder);
  pointer-events: none;
}
.ag-sess-search {
  width: 100%;
  height: 30px;
  padding: 0 var(--sp-3) 0 32px;
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-inset);
  color: var(--ds-color-text-primary);
  font-size: var(--text-xs);
  outline: none;
}
.ag-sess-search:focus {
  border-color: var(--ds-color-brand);
}
.ag-sess-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--sp-3);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.ag-sess-empty {
  padding: var(--ds-space-4);
  margin: 0;
  font-size: var(--text-xs);
  line-height: 1.55;
  color: var(--ds-color-text-description);
  text-align: center;
}
.ag-sess-row {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  padding: var(--sp-1) var(--sp-2);
  border-radius: var(--r-ctl);
  border: 1px solid transparent;
  transition: background-color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out);
}
.ag-sess-row:hover {
  background-color: var(--ds-color-bg-surface-inset);
}
.ag-sess-row.is-active {
  background-color: var(--astra-brand-bg);
  border-color: var(--accent-line);
}
.ag-sess-select {
  width: 100%;
  min-width: 0;
  min-height: 30px;
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-1) var(--sp-2);
  font-size: var(--text-xs);
  color: var(--ds-color-text-primary);
  text-align: left;
  background: transparent;
  border: 0;
  cursor: pointer;
}
.ag-sess-row-ops {
  display: none;
  align-items: center;
  justify-content: flex-end;
  gap: var(--sp-1);
  padding-bottom: var(--sp-1);
}
.ag-sess-row:hover .ag-sess-row-ops,
.ag-sess-row.is-active .ag-sess-row-ops,
.ag-sess-row:focus-within .ag-sess-row-ops {
  display: flex;
}
.ag-sess-edit-input {
  width: 100%;
  height: 28px;
  font-size: var(--text-xs);
}
.ag-sess-pin-icon {
  color: var(--ds-color-brand);
}
.ag-sess-pulse {
  width: 8px;
  height: 8px;
  border-radius: var(--r-pill);
  background-color: var(--ds-color-brand);
  flex-shrink: 0;
  animation: ag-pulse 1.4s ease-in-out infinite;
}
@keyframes ag-pulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.4; transform: scale(0.8); }
}
.ag-sess-pending {
  margin-left: auto;
  min-width: 18px;
  height: 18px;
  padding: 0 var(--sp-2);
  border-radius: var(--r-pill);
  background-color: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-4xs);
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
@media (max-width: 1120px) {
  .ag-sess-rail {
    width: 100%;
    flex: 1;
    height: 100%;
    border-right: 1px solid var(--ds-color-border-default);
  }
  .ag-sess-head {
    padding-top: max(var(--sp-3), env(safe-area-inset-top));
  }
  .ag-sess-list {
    padding-bottom: max(var(--ds-space-4), env(safe-area-inset-bottom));
  }
}
</style>
