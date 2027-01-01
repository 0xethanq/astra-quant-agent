<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue';
import {
  Check,
  Download,
  Ellipsis,
  History,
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
const actionsPanelId = useId();
const actionsId = ref('');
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
  actionsId.value = '';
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

function dismissAction() {
  if (editingId.value) cancelRename();
  else if (actionsId.value) actionsId.value = '';
  else return false;
  return true;
}

defineExpose({ dismissAction });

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
      <h2 class="ag-sess-title">
        <History :size="17" aria-hidden="true" />
        {{ t('admin.agent.sessionsTitle') }}
      </h2>
      <div class="ag-sess-actions">
        <button
          type="button"
          v-if="sessions.length"
          class="btn btn-ghost"
          @click="emit('create')"
        >
          <Plus :size="13" />
          <span>{{ t('admin.agent.newSession') }}</span>
        </button>
        <button
          type="button"
          class="btn btn-quiet btn-icon"
          :aria-label="t('admin.agent.closeHistoryDrawer')"
          :title="t('admin.agent.closeHistoryDrawer')"
          @click="emit('close')"
        >
          <X :size="14" />
        </button>
      </div>
    </header>

    <div v-if="sessions.length" class="ag-sess-search-wrap">
      <Search :size="13" class="ag-sess-search-icon" />
      <input
        v-model="searchQuery"
        @input="actionsId = ''"
        type="search"
        class="ag-sess-search"
        :aria-label="t('admin.agent.sessionSearchPlaceholder')"
        :placeholder="t('admin.agent.sessionSearchPlaceholder')"
      />
    </div>

    <div class="ag-sess-list scroll-area">
      <div v-if="!sessions.length" class="ag-sess-empty">
        <img src="../../../assets/fay-inspect.svg" alt="" width="76" height="76" />
        <p>{{ t('admin.agent.sessionsEmpty') }}</p>
        <button type="button" class="btn btn-primary" @click="emit('create')">
          <Plus :size="14" /> {{ t('admin.agent.newSession') }}
        </button>
      </div>
      <p v-else-if="!filteredSessions.length" class="ag-sess-empty" role="status">
        {{ t('admin.agent.sessionSearchEmpty') }}
      </p>

      <div
        v-for="sess in filteredSessions"
        :key="sess.id"
        class="ag-sess-row"
        :class="{ 'is-active': sess.id === props.activeSessionId }"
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
          />
          <button
            type="button"
            class="btn btn-quiet btn-icon"
            :aria-label="t('common.save')"
            @click="commitRename(sess.id)"
          >
            <Check :size="13" />
          </button>
          <button
            type="button"
            class="btn btn-quiet btn-icon"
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
            :aria-current="sess.id === props.activeSessionId ? 'true' : undefined"
            :title="sess.title || t('admin.agent.sessionDefaultTitle')"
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

          <button
            type="button"
            class="btn btn-quiet btn-icon"
            :aria-label="t('common.more') + ' · ' + (sess.title || t('admin.agent.sessionDefaultTitle'))"
            :aria-expanded="actionsId === sess.id"
            :aria-controls="actionsId === sess.id ? actionsPanelId : undefined"
            @click="actionsId = actionsId === sess.id ? '' : sess.id"
          >
            <Ellipsis :size="16" />
          </button>
          <div v-if="actionsId === sess.id" :id="actionsPanelId" class="ag-sess-row-ops">
            <button
              type="button"
              class="btn btn-quiet btn-icon"
              :aria-label="sess.pinned ? t('admin.agent.unpinSessionAria') : t('admin.agent.pinSessionAria')"
              :title="sess.pinned ? t('admin.agent.unpinSessionAria') : t('admin.agent.pinSessionAria')"
              @click.stop="emit('toggle-pin', { sessionId: sess.id, pinned: !sess.pinned })"
            >
              <Pin :size="12" :class="{ 'ag-sess-pin-icon': sess.pinned }" />
            </button>
            <button
              type="button"
              class="btn btn-quiet btn-icon"
              :aria-label="t('admin.agent.renameSessionAria')"
              :title="t('admin.agent.renameSessionAria')"
              @click.stop="startRename(sess)"
            >
              <Pencil :size="12" />
            </button>
            <button
              type="button"
              class="btn btn-quiet btn-icon"
              :aria-label="t('admin.agent.exportSessionAria')"
              :title="t('admin.agent.exportSessionAria')"
              @click.stop="emit('export', sess.id)"
            >
              <Download :size="12" />
            </button>
            <button
              type="button"
              class="btn btn-quiet btn-icon is-danger"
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
  display: flex;
  flex-direction: column;
  width: 100%;
  min-width: 0;
  background-color: var(--ds-color-bg-surface-1);
}
.ag-sess-head, .ag-sess-title, .ag-sess-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.ag-sess-head {
  justify-content: space-between;
  flex-shrink: 0;
  padding: var(--ds-space-4) var(--ds-space-3) var(--ds-space-3) var(--ds-space-4);
}
.ag-sess-title {
  font-size: var(--text-md);
  color: var(--ink-strong);
}
.ag-sess-title svg { color: var(--ink-2); }
.ag-sess-search-wrap {
  position: relative;
  display: flex;
  align-items: center;
  margin: 0 var(--ds-space-3) var(--ds-space-1);
  flex-shrink: 0;
}
.ag-sess-search-icon {
  position: absolute;
  left: var(--ds-space-3);
  color: var(--ink-3);
  pointer-events: none;
}
.ag-sess-search {
  width: 100%;
  height: var(--h-lg);
  padding: 0 var(--ds-space-3) 0 var(--ds-space-6);
  border-radius: var(--r-ctl);
  border: 1px solid var(--line-1);
  background: var(--surface-input);
  color: var(--ink-strong);
  font-size: var(--text-sm);
}
.ag-sess-list {
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--ds-space-2) var(--ds-space-3) max(var(--ds-space-3), env(safe-area-inset-bottom));
}
.ag-sess-empty {
  display: grid;
  justify-items: center;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3) 0 var(--ds-space-5);
  font-size: var(--text-sm);
  color: var(--ink-2);
}
.ag-sess-empty img { border-radius: 50%; }
.ag-sess-empty button { border-radius: var(--r-pill); }
.ag-sess-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-1);
  padding: var(--sp-2);
  border-radius: var(--r-ctl);
  border: 1px solid transparent;
  transition: background-color var(--dur-fast) var(--ease-out);
}
.ag-sess-row:hover {
  background-color: var(--ds-color-bg-hover);
}
.ag-sess-row.is-active {
  background-color: var(--ds-color-bg-selected);
  border-color: var(--line-2);
}
.ag-sess-select,
.ag-sess-edit-input {
  flex: 1;
  min-width: 0;
  font-size: var(--text-sm);
}
.ag-sess-select {
  min-height: var(--h-md);
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  padding: 0 var(--ds-space-2);
  text-align: left;
  color: var(--ink-1);
  cursor: pointer;
}
.ag-sess-select[aria-current] { color: var(--ink-strong); font-weight: 600; }
.ag-sess-select > svg { color: var(--ink-2); }
.ag-sess-row-ops {
  width: 100%;
  display: flex;
  justify-content: flex-end;
  gap: var(--ds-space-2);
}
.ag-sess-select > .ag-sess-pin-icon,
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
@media (max-width: 639px) {
  .ag-sess-head { padding-top: var(--ds-space-3); }
  .ag-sess-search, .ag-sess-edit-input { font-size: var(--text-md); }
  .ag-sess-select, .ag-sess-rail .btn { min-height: var(--h-lg); }
  .ag-sess-rail .btn-icon { min-width: var(--h-lg); }
}
</style>
