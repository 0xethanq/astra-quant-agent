<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import {
  ArrowDown,
  Bookmark,
  Activity,
  ShieldCheck,
  FileText,
  Users,
  FlaskConical,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  GitFork,
  Loader2,
  Pencil,
  RefreshCw,
  RotateCcw,
  Send,
  Sparkles,
  Square,
  Undo2,
  Wrench,
  X,
} from 'lucide-vue-next';
import BaseDialog from '../../components/base/BaseDialog.vue';
import { get, post, put, patch, del, streamGet, streamPost, HttpError } from '../../api/http';
import { useAuthStore } from '../../stores/auth';
import { useConfirm } from '../../composables/useConfirm';
import { useI18n } from '../../composables/useI18n';
import { useMediaQuery } from '../../composables/useMediaQuery';
import { useModalFocus } from '../../composables/useModalFocus';
import { useTimezone } from '../../composables/useTimezone';
import { useToast } from '../../composables/useToast';
import { fmtDateTime } from '../../utils/format';
import { renderSafeMarkdown } from '../../utils/markdown';
const AgentPreferencesModal = defineAsyncComponent(() => import('./agent/AgentPreferencesModal.vue'));
import AgentProposalCard from './agent/AgentProposalCard.vue';
import AgentRichCard from './agent/AgentRichCard.vue';
const AgentSessionDrawer = defineAsyncComponent(() => import('./agent/AgentSessionDrawer.vue'));
const AgentSlashMenu = defineAsyncComponent(() => import('./agent/AgentSlashMenu.vue'));
import AgentStrategySidebar from './agent/AgentStrategySidebar.vue';
import {
  type AgentInsightsPayload,
  type AgentInspectorPayload,
  type AgentMessageItem,
  type AgentPatrolReport,
  type AgentPreferenceItem,
  type AgentProposal,
  type AgentSlashCommand,
  type StagedPromptContext,
  INSIGHT_CARD_CLASS,
  STARTER_PROMPTS,
  composeStagedMessage,
  formatUsageSummary,
  matchSlashCommands,
  parseAgentDeepLinkQuery,
} from './agent/agentLogic';

const LEFT_PANEL_KEY = 'astra_agent_left_panel_open';
const RIGHT_PANEL_KEY = 'astra_agent_right_panel_open';

function readStoredBool(key: string, fallback: boolean): boolean {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === '1' || raw === 'true') return true;
    if (raw === '0' || raw === 'false') return false;
  } catch {
    /* ignore storage error */
  }
  return fallback;
}

function writeStoredBool(key: string, value: boolean): void {
  try {
    window.localStorage.setItem(key, value ? '1' : '0');
  } catch {
    /* ignore storage error */
  }
}

const { t } = useI18n();
const { activeTz } = useTimezone();
const auth = useAuthStore();
const agentMode = ref<'analysis' | 'manage' | 'develop'>(auth.isSuperadmin ? 'manage' : 'analysis');
const tokenBudget = ref(32000);
const modeOptions = computed(() => [
  { id: 'analysis' as const, label: t('admin.agent.analyze') },
  ...(auth.isSuperadmin ? [
    { id: 'manage' as const, label: t('admin.agent.manage') },
    { id: 'develop' as const, label: t('admin.agent.develop') },
  ] : []),
]);
const uncertainSteps = ref<string[]>([]);
const route = useRoute();
const router = useRouter();
const toast = useToast();
const { ask } = useConfirm();

const loading = ref(true);
const loadError = ref('');
const summaryLoading = ref(false);
const isCompactAgent = useMediaQuery('(max-width: 1120px)');
const showSessionsPanel = ref(
  isCompactAgent.value ? false : readStoredBool(LEFT_PANEL_KEY, true),
);
const showSummaryPanel = ref(
  isCompactAgent.value
    ? false
    : readStoredBool(RIGHT_PANEL_KEY, typeof window !== 'undefined' && window.innerWidth >= 1600),
);
const sessionsPanelRef = ref<HTMLElement | null>(null);
const summaryPanelRef = ref<HTMLElement | null>(null);
const { sync: syncSessionsFocus, release: releaseSessionsFocus } = useModalFocus(
  sessionsPanelRef,
  () => { showSessionsPanel.value = false; },
);
const { sync: syncSummaryFocus, release: releaseSummaryFocus } = useModalFocus(
  summaryPanelRef,
  () => { showSummaryPanel.value = false; },
);
const togglingKey = ref('');

const agentConfig = ref<any>(null);
const stateSummary = ref<any>(null);
const insightsPayload = ref<AgentInsightsPayload | null>(null);
const inspectorPayload = ref<AgentInspectorPayload | null>(null);
const patrolReport = ref<AgentPatrolReport | null>(null);
const runningPatrol = ref(false);
const sessions = ref<any[]>([]);
const runningSessionIds = ref<string[]>([]);
const activeSessionId = ref('');
const messages = ref<AgentMessageItem[]>([]);
const proposals = ref<AgentProposal[]>([]);

const preferences = ref<AgentPreferenceItem[]>([]);
const showPrefsModal = ref(false);
const showModelSettings = ref(false);
const prefsBusy = ref(false);
const lastSavedPref = ref<AgentPreferenceItem | null>(null);

const draft = ref('');
const stagedContext = ref<StagedPromptContext | null>(null);
const composerInputRef = ref<HTMLTextAreaElement | null>(null);
const composerHighlighted = ref(false);
let highlightTimer: ReturnType<typeof setTimeout> | null = null;
const streaming = ref(false);
const liveStage = ref<'thinking' | 'tools' | 'drafting' | ''>('');
const streamAbort = ref<AbortController | null>(null);
const applyingProposalId = ref('');
const savingModel = ref(false);
const expandedReasoning = ref<Record<string, boolean>>({});
const expandedToolGroups = ref<Record<string, boolean>>({});
const expandedTools = ref<Record<string, boolean>>({});
const chatScrollRef = ref<HTMLElement | null>(null);
const userScrolledUp = ref(false);
const copiedMsgId = ref<string>('');
const slashActiveIdx = ref(0);
const editingMsgId = ref<string | number | null>(null);
const editingMsgDraft = ref('');

const slashMatches = computed(() => matchSlashCommands(draft.value));
const taskIcons = {
  diagnose: Activity,
  risk_tighten: ShieldCheck,
  prompt_review: FileText,
  council_review: Users,
  dry_run: FlaskConical,
};

const canSend = computed(() => !streaming.value && (Boolean(draft.value.trim()) || Boolean(stagedContext.value)));

const selectedModelId = computed(() => String(agentConfig.value?.model_id || 'auto'));
const selectedFallbackModelId = computed(() => String(agentConfig.value?.fallback_model_id || ''));
const selectedEffort = computed(() => String(agentConfig.value?.reasoning_effort || 'medium'));
const availableModels = computed<any[]>(() => agentConfig.value?.available_models || []);
const activeBrainLabel = computed(() => {
  const llm = stateSummary.value?.llm;
  return llm?.active_model_name || llm?.active_model_id || '—';
});
const envBadgeClass = computed(() =>
  stateSummary.value?.environment === 'live' ? 'badge-warn' : 'badge-accent',
);
const isTradingPaused = computed(() => Boolean(stateSummary.value?.trading_paused));

const proposalMap = computed(() => {
  const map: Record<string, AgentProposal> = {};
  for (const p of proposals.value) map[p.id] = p;
  return map;
});

const latestAssistantId = computed(() => {
  for (let i = messages.value.length - 1; i >= 0; i--) {
    if (messages.value[i].role === 'assistant') return String(messages.value[i].id);
  }
  return '';
});

const stageStatusLabel = computed(() => {
  if (liveStage.value === 'tools') return t('admin.agent.stageTools');
  if (liveStage.value === 'drafting') return t('admin.agent.stageDrafting');
  return t('admin.agent.stageThinking');
});

watch(showSessionsPanel, (val) => {
  if (!isCompactAgent.value) writeStoredBool(LEFT_PANEL_KEY, val);
  if (val && isCompactAgent.value) showSummaryPanel.value = false;
});
watch(showSummaryPanel, (val) => {
  if (!isCompactAgent.value) writeStoredBool(RIGHT_PANEL_KEY, val);
  if (val && isCompactAgent.value) showSessionsPanel.value = false;
});
watch([showSessionsPanel, isCompactAgent], ([open, compact]) => {
  syncSessionsFocus(Boolean(open && compact));
});
watch([showSummaryPanel, isCompactAgent], ([open, compact]) => {
  syncSummaryFocus(Boolean(open && compact));
});
watch(isCompactAgent, (compact) => {
  if (compact) {
    showSessionsPanel.value = false;
    showSummaryPanel.value = false;
  }
});
watch(slashMatches, () => { slashActiveIdx.value = 0; });

function emitProposalsChanged() {
  window.dispatchEvent(new CustomEvent('astra:agent-proposals-changed'));
}

function onStreamScroll() {
  const el = chatScrollRef.value;
  if (!el) return;
  const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
  userScrolledUp.value = dist > 120;
}

function scrollToBottom(force = false) {
  if (!force && userScrolledUp.value) return;
  nextTick(() => {
    const el = chatScrollRef.value;
    if (el) {
      el.scrollTop = el.scrollHeight;
      if (force) userScrolledUp.value = false;
    }
  });
}

function autoResizeComposer() {
  nextTick(() => {
    const el = composerInputRef.value;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  });
}

watch(draft, autoResizeComposer);

function enhanceCodeBlocks() {
  nextTick(() => {
    const container = chatScrollRef.value;
    if (!container) return;
    const pres = container.querySelectorAll('.ag-md pre');
    pres.forEach((pre) => {
      if (pre.getAttribute('data-copy-bound') === '1') return;
      pre.setAttribute('data-copy-bound', '1');
      pre.classList.add('ag-code-pre');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'ag-code-copy-btn';
      btn.textContent = t('admin.agent.copyCodeBtn');
      btn.addEventListener('click', async () => {
        const codeText = pre.querySelector('code')?.textContent || pre.textContent || '';
        try {
          await navigator.clipboard.writeText(codeText);
          btn.textContent = t('admin.agent.copiedShort');
          setTimeout(() => { btn.textContent = t('admin.agent.copyCodeBtn'); }, 1400);
        } catch {
          /* ignore clipboard errors */
        }
      });
      pre.appendChild(btn);
    });
  });
}

const markdownCache = new Map<string, { content: string; html: string }>();

function renderMessageMarkdown(msg: AgentMessageItem): string {
  const key = String(msg.id ?? '');
  const content = String(msg.content || '');
  const hit = key ? markdownCache.get(key) : undefined;
  if (hit && hit.content === content) return hit.html;
  const html = renderSafeMarkdown(content);
  if (key) {
    markdownCache.set(key, { content, html });
    if (markdownCache.size > 400) {
      const oldest = markdownCache.keys().next().value;
      if (oldest !== undefined) markdownCache.delete(oldest);
    }
  }
  return html;
}

let codeEnhanceTimer: ReturnType<typeof setTimeout> | null = null;
function scheduleEnhanceCodeBlocks() {
  if (codeEnhanceTimer) clearTimeout(codeEnhanceTimer);
  codeEnhanceTimer = setTimeout(() => {
    codeEnhanceTimer = null;
    enhanceCodeBlocks();
  }, 120);
}

watch([() => messages.value.length, streaming], ([_len, isStreaming]) => {
  if (!isStreaming) scheduleEnhanceCodeBlocks();
});

async function copyMessageContent(msg: AgentMessageItem) {
  try {
    await navigator.clipboard.writeText(String(msg.content || ''));
    copiedMsgId.value = String(msg.id);
    setTimeout(() => {
      if (copiedMsgId.value === String(msg.id)) copiedMsgId.value = '';
    }, 1500);
  } catch {
    toast.err(t('common.requestFailed'));
  }
}

async function loadStateSummary() {
  summaryLoading.value = true;
  try {
    const [sum, ins, insp, pat] = await Promise.all([
      get('/api/v1/admin/agent/state-summary'),
      get('/api/v1/admin/agent/insights').catch(() => null),
      get('/api/v1/admin/agent/inspector').catch(() => null),
      get('/api/v1/admin/agent/patrol/latest').catch(() => null),
    ]);
    stateSummary.value = sum;
    if (ins) insightsPayload.value = ins;
    if (insp) inspectorPayload.value = insp;
    if (pat && 'patrol' in pat) patrolReport.value = pat.patrol || null;
  } catch {
    /* keep existing summary on refresh failure */
  } finally {
    summaryLoading.value = false;
  }
}

async function loadPreferences() {
  try {
    const res = await get('/api/v1/admin/agent/preferences');
    preferences.value = Array.isArray(res?.preferences) ? res.preferences : [];
  } catch {
    /* ignore */
  }
}

async function addPreference(payload: { content: string; category: string }) {
  if (!auth.isSuperadmin || prefsBusy.value) return;
  prefsBusy.value = true;
  try {
    const res = await post('/api/v1/admin/agent/preferences', payload);
    if (res?.preference) preferences.value = [res.preference, ...preferences.value];
    toast.ok(t('admin.agent.prefSavedToast'));
  } catch (e: any) {
    toast.err(e?.message || 'error');
  } finally {
    prefsBusy.value = false;
  }
}

async function removePreference(prefId: string) {
  if (!auth.isSuperadmin || prefsBusy.value) return;
  prefsBusy.value = true;
  try {
    await del(`/api/v1/admin/agent/preferences/${encodeURIComponent(prefId)}`);
    preferences.value = preferences.value.filter((p) => p.id !== prefId);
    if (lastSavedPref.value?.id === prefId) lastSavedPref.value = null;
    toast.ok(t('admin.agent.prefDeletedToast'));
  } catch (e: any) {
    toast.err(e?.message || 'error');
  } finally {
    prefsBusy.value = false;
  }
}

async function refreshSessionsList() {
  try {
    const listRes = await get('/api/v1/admin/agent/sessions');
    const arr = Array.isArray(listRes?.sessions) ? listRes.sessions : [];
    sessions.value = arr;
    runningSessionIds.value = arr.filter((s: any) => s?.is_running).map((s: any) => String(s.id));
  } catch {
    /* ignore */
  }
}

async function runPatrolNow() {
  if (!auth.isSuperadmin || runningPatrol.value) return;
  runningPatrol.value = true;
  try {
    const res = await post('/api/v1/admin/agent/patrol/run', {});
    if (res && 'patrol' in res) patrolReport.value = res.patrol || null;
    toast.ok(t('common.ok'));
  } catch (err) {
    toast.err(err instanceof Error ? err.message : String(err));
  } finally {
    runningPatrol.value = false;
  }
}

function detachLocalStream() {
  if (streamAbort.value) {
    streamAbort.value.abort();
    streamAbort.value = null;
  }
  streaming.value = false;
  liveStage.value = '';
}

function handleStreamEvent(assistantIdx: number, ev: Record<string, any>) {
  if (ev.type === 'heartbeat' || ev.type === 'run_started' || ev.type === 'no_active_run') return;
  if (ev.type === 'run_finished') {
    liveStage.value = '';
    return;
  }
  const cur = messages.value[assistantIdx];
  if (!cur) return;

  if (ev.type === 'stage' && ev.stage) {
    liveStage.value = ev.stage;
  } else if (ev.type === 'model_fallback') {
    cur.model_meta = {
      ...(cur.model_meta || {}),
      fallback_from: String(ev.from_model || ''),
      fallback_to: String(ev.to_model || ''),
    };
  } else if (ev.type === 'preference_saved' && ev.preference?.id) {
    lastSavedPref.value = ev.preference as AgentPreferenceItem;
    preferences.value = [ev.preference as AgentPreferenceItem, ...preferences.value.filter((p) => p.id !== ev.preference.id)];
  } else if (ev.type === 'session_updated' && ev.session?.id) {
    sessions.value = sessions.value.map((s) => (s.id === ev.session.id ? { ...s, ...ev.session } : s));
  } else if (ev.type === 'reasoning_delta' && ev.text) {
    cur.reasoning = `${cur.reasoning || ''}${ev.text}`;
    scrollToBottom();
  } else if (ev.type === 'text_delta' && ev.text) {
    cur.content = `${cur.content || ''}${ev.text}`;
    scrollToBottom();
  } else if (ev.type === 'tool_start') {
    liveStage.value = 'tools';
    const traces = [...(cur.tool_calls || [])];
    if (!traces.some((x) => x.id === ev.id)) {
      traces.push({
        id: String(ev.id || `tc_${traces.length}`),
        name: String(ev.name || 'tool'),
        arguments: ev.arguments || {},
        status: 'running',
      });
    }
    cur.tool_calls = traces;
    expandedToolGroups.value[String(cur.id)] = true;
    scrollToBottom();
  } else if (ev.type === 'tool_result') {
    const traces = [...(cur.tool_calls || [])];
    const hit = traces.find((x) => x.id === ev.id) || traces[traces.length - 1];
    if (hit) {
      hit.status = ev.status === 'error' ? 'error' : 'ok';
      hit.summary = String(ev.summary || '');
      if (typeof ev.duration_ms === 'number') hit.duration_ms = ev.duration_ms;
      if (typeof ev.result_preview === 'string') hit.result_preview = ev.result_preview;
    }
    cur.tool_calls = traces;
    scrollToBottom();
  } else if (ev.type === 'card' && ev.card) {
    cur.cards = [...(cur.cards || []), ev.card];
    scrollToBottom();
  } else if (ev.type === 'proposal' && ev.proposal?.id) {
    const prop = ev.proposal as AgentProposal;
    proposals.value = [...proposals.value.filter((p) => p.id !== prop.id), prop];
    if (!(cur.proposal_ids || []).includes(prop.id)) {
      cur.proposal_ids = [...(cur.proposal_ids || []), prop.id];
    }
    emitProposalsChanged();
    scrollToBottom();
  } else if (ev.type === 'done') {
    if (ev.message?.id) {
      const oldId = String(cur.id);
      cur.id = ev.message.id;
      if (expandedToolGroups.value[oldId]) {
        expandedToolGroups.value[String(ev.message.id)] = expandedToolGroups.value[oldId];
      }
      if (Array.isArray(ev.message.proposal_ids)) cur.proposal_ids = ev.message.proposal_ids;
      if (Array.isArray(ev.message.followups)) cur.followups = ev.message.followups;
      if (Array.isArray(ev.message.cards)) cur.cards = ev.message.cards;
      if (ev.message.usage) cur.usage = ev.message.usage;
      if (ev.message.model_meta) cur.model_meta = ev.message.model_meta;
    }
    if (ev.proposal?.id) {
      const prop = ev.proposal as AgentProposal;
      proposals.value = [...proposals.value.filter((p) => p.id !== prop.id), prop];
      emitProposalsChanged();
    }
    if (ev.state_summary) stateSummary.value = ev.state_summary;
    void refreshSessionsList();
  } else if (ev.type === 'error') {
    const msg = String(ev.error || ev.message || 'error');
    if (!cur.content) cur.content = msg;
    toast.err(t('admin.agent.chatFailed', undefined, { msg }));
  }
}

async function reconnectActiveRun(sessionId: string) {
  const placeholder: AgentMessageItem = {
    id: `local_reconn_${Date.now()}`,
    role: 'assistant',
    content: '',
    reasoning: '',
    tool_calls: [],
    proposal_ids: [],
    cards: [],
    followups: [],
  };
  messages.value = [...messages.value, placeholder];
  const assistantIdx = messages.value.length - 1;
  const controller = new AbortController();
  streamAbort.value = controller;
  streaming.value = true;
  liveStage.value = 'thinking';
  try {
    await streamGet(
      `/api/v1/admin/agent/sessions/${encodeURIComponent(sessionId)}/run/stream?after=0`,
      (ev) => handleStreamEvent(assistantIdx, ev),
      controller.signal,
    );
  } catch (e: any) {
    if (e?.name !== 'AbortError') {
      toast.err(t('admin.agent.chatFailed', undefined, { msg: e.message || 'error' }));
    }
  } finally {
    if (streamAbort.value === controller) {
      streaming.value = false;
      liveStage.value = '';
      streamAbort.value = null;
    }
    void refreshSessionsList();
    if (activeSessionId.value === sessionId) {
      const detail = await get(`/api/v1/admin/agent/sessions/${encodeURIComponent(sessionId)}`).catch(() => null);
      if (detail?.messages) messages.value = detail.messages;
      if (detail?.proposals) proposals.value = detail.proposals;
      scrollToBottom();
    }
  }
}

async function openSession(sessionId: string) {
  if (!sessionId) return;
  detachLocalStream();
  activeSessionId.value = sessionId;
  if (isCompactAgent.value) {
    showSessionsPanel.value = false;
  }
  const detail = await get(`/api/v1/admin/agent/sessions/${encodeURIComponent(sessionId)}`);
  if (activeSessionId.value !== sessionId) return;
  uncertainSteps.value = detail?.active_run ? [] : (detail?.steps || [])
    .filter((step: { state: string }) => step.state === 'running')
    .map((step: { operation: string }) => step.operation);
  messages.value = Array.isArray(detail?.messages) ? detail.messages : [];
  proposals.value = Array.isArray(detail?.proposals) ? detail.proposals : [];
  scrollToBottom(true);
  if (detail?.active_run?.status === 'running') {
    void reconnectActiveRun(sessionId);
  }
}

async function createSession() {
  detachLocalStream();
  const res = await post('/api/v1/admin/agent/sessions', {
    model_id: selectedModelId.value,
  });
  const sess = res?.session;
  if (sess?.id) {
    sessions.value = [sess, ...sessions.value.filter((x) => x.id !== sess.id)];
    activeSessionId.value = sess.id;
    uncertainSteps.value = [];
    messages.value = [];
    proposals.value = [];
    userScrolledUp.value = false;
    if (isCompactAgent.value) {
      showSessionsPanel.value = false;
    }
  }
}

async function renameSession(payload: { sessionId: string; title: string }) {
  try {
    const res = await patch(`/api/v1/admin/agent/sessions/${encodeURIComponent(payload.sessionId)}`, {
      title: payload.title,
    });
    if (res?.session) {
      sessions.value = sessions.value.map((s) => (s.id === res.session.id ? { ...s, ...res.session } : s));
    }
  } catch (e: any) {
    toast.err(e?.message || 'error');
  }
}

async function togglePinSession(payload: { sessionId: string; pinned: boolean }) {
  try {
    const res = await patch(`/api/v1/admin/agent/sessions/${encodeURIComponent(payload.sessionId)}`, {
      pinned: payload.pinned,
    });
    if (res?.session) {
      sessions.value = sessions.value.map((s) => (s.id === res.session.id ? { ...s, ...res.session } : s));
    }
  } catch (e: any) {
    toast.err(e?.message || 'error');
  }
}

async function exportSessionMarkdown(sessionId: string) {
  try {
    const resp = await fetch(`/api/v1/admin/agent/sessions/${encodeURIComponent(sessionId)}/export`, {
      headers: auth.token ? { 'X-Astra-Session': auth.token } : {},
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${sessionId}.md`;
    a.click();
    URL.revokeObjectURL(url);
    toast.ok(t('admin.agent.exportDoneToast'));
  } catch (e: any) {
    toast.err(e?.message || 'error');
  }
}

async function deleteSession(sessionId: string) {
  const ok = await ask({
    title: t('admin.agent.deleteSessionConfirmTitle'),
    desc: t('admin.agent.deleteSessionConfirmDesc'),
    danger: true,
    okText: t('common.remove'),
  });
  if (!ok) return;
  try {
    await del(`/api/v1/admin/agent/sessions/${encodeURIComponent(sessionId)}`);
    sessions.value = sessions.value.filter((s) => s.id !== sessionId);
    toast.ok(t('admin.agent.sessionDeleted'));
    emitProposalsChanged();
    if (activeSessionId.value === sessionId) {
      if (sessions.value.length) await openSession(sessions.value[0].id);
      else await createSession();
    }
  } catch (e: any) {
    toast.err(t('admin.agent.loadFailed', undefined, { msg: e.message }));
  }
}

async function updateAgentConfigPatch(body: Record<string, any>) {
  if (!auth.isSuperadmin || savingModel.value) return;
  savingModel.value = true;
  try {
    agentConfig.value = await put('/api/v1/admin/agent/config', body);
    toast.ok(t('admin.agent.modelSaved'));
  } catch (e: any) {
    toast.err(t('admin.agent.chatFailed', undefined, { msg: e.message }));
  } finally {
    savingModel.value = false;
  }
}

async function handleQuickToggle(payload: {
  target: string;
  enabled: boolean;
  itemId?: string;
  label: string;
}) {
  if (!auth.isSuperadmin) return;
  const key = payload.itemId ? `${payload.target}:${payload.itemId}` : payload.target;
  togglingKey.value = key;
  try {
    await post('/api/v1/admin/control-plane/quick-toggle', {
      target: payload.target,
      enabled: payload.enabled,
      item_id: payload.itemId,
      auto_snapshot: true,
    });
    await loadStateSummary();
    if (payload.target === 'trading_paused') {
      window.dispatchEvent(
        new CustomEvent('astra:control-plane-changed', {
          detail: { trading_paused: payload.enabled },
        }),
      );
    }
    toast.ok(t('admin.agent.toggleSaved', undefined, { label: payload.label }));
  } catch (e: any) {
    toast.err(t('admin.agent.toggleFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    togglingKey.value = '';
  }
}

async function bootstrap() {
  loading.value = true;
  loadError.value = '';
  try {
    const [cfg, sum, listRes, ins, insp, pat] = await Promise.all([
      get('/api/v1/admin/agent/config'),
      get('/api/v1/admin/agent/state-summary'),
      get('/api/v1/admin/agent/sessions'),
      get('/api/v1/admin/agent/insights').catch(() => null),
      get('/api/v1/admin/agent/inspector').catch(() => null),
      get('/api/v1/admin/agent/patrol/latest').catch(() => null),
    ]);
    agentConfig.value = cfg;
    stateSummary.value = sum;
    insightsPayload.value = ins;
    inspectorPayload.value = insp;
    if (pat && 'patrol' in pat) patrolReport.value = pat.patrol || null;
    const arr = Array.isArray(listRes?.sessions) ? listRes.sessions : [];
    sessions.value = arr;
    runningSessionIds.value = arr.filter((s: any) => s?.is_running).map((s: any) => String(s.id));
    void loadPreferences();
    if (sessions.value.length) await openSession(sessions.value[0].id);
    else await createSession();
    consumeDeepLinkFromRoute();
  } catch (e: any) {
    loadError.value = e.message || 'error';
    toast.err(t('admin.agent.loadFailed', undefined, { msg: loadError.value }));
  } finally {
    loading.value = false;
  }
}

async function stopGeneration() {
  const sid = activeSessionId.value;
  if (streamAbort.value) {
    streamAbort.value.abort();
    streamAbort.value = null;
  }
  if (sid) {
    try {
      await post(`/api/v1/admin/agent/sessions/${encodeURIComponent(sid)}/stop`, {});
      const detail = await get(`/api/v1/admin/agent/sessions/${encodeURIComponent(sid)}`);
      if (Array.isArray(detail?.messages)) messages.value = detail.messages;
      if (Array.isArray(detail?.proposals)) proposals.value = detail.proposals;
    } catch {
      /* keep local partial */
    }
  }
  streaming.value = false;
  liveStage.value = '';
  void refreshSessionsList();
}

function stagePrompt(payload: StagedPromptContext) {
  stagedContext.value = {
    label: String(payload.label || '').trim(),
    prompt: String(payload.prompt || '').trim(),
  };
  if (isCompactAgent.value) {
    showSummaryPanel.value = false;
  }
  composerHighlighted.value = true;
  if (highlightTimer) clearTimeout(highlightTimer);
  highlightTimer = setTimeout(() => { composerHighlighted.value = false; }, 900);
  nextTick(() => {
    composerInputRef.value?.focus();
    composerInputRef.value?.scrollIntoView({ block: 'nearest' });
  });
}

function clearStagedContext() {
  stagedContext.value = null;
  nextTick(() => composerInputRef.value?.focus());
}

function consumeDeepLinkFromRoute() {
  if (route.name !== 'admin-agent') return;
  const ctx = parseAgentDeepLinkQuery(route.query as Record<string, unknown>, {
    defaultLabel: t('admin.agent.deepLinkDefaultLabel'),
    cycleLabel: (id) => t('admin.agent.deepLinkCycleLabel', undefined, { id: id.slice(0, 12) }),
    cyclePrompt: (id) => t('admin.agent.deepLinkCyclePrompt', undefined, { id }),
    positionLabel: (uid) => t('admin.agent.deepLinkPositionLabel', undefined, { uid: uid.slice(0, 12) }),
    positionPrompt: (uid) => t('admin.agent.deepLinkPositionPrompt', undefined, { uid }),
    versionLabel: (id) => t('admin.agent.deepLinkVersionLabel', undefined, { id: id.slice(0, 10) }),
    versionPrompt: (id) => t('admin.agent.deepLinkVersionPrompt', undefined, { id }),
  });
  if (!ctx) return;
  stagePrompt(ctx);
  void router.replace({ path: '/admin/agent' });
}

watch(() => route.fullPath, consumeDeepLinkFromRoute);

function selectSlashCommand(cmd: AgentSlashCommand) {
  draft.value = '';
  void sendMessage(t(cmd.promptKey));
}

async function sendMessage(overrideText?: string) {
  const text = overrideText !== undefined
    ? String(overrideText).trim()
    : composeStagedMessage(stagedContext.value, draft.value, {
        refPrefix: t('admin.agent.stagedRefPrefix'),
        notePrefix: t('admin.agent.stagedNotePrefix'),
      });
  if (!text || streaming.value) return;

  if (!activeSessionId.value) await createSession();
  const sid = activeSessionId.value;
  if (!sid) return;

  if (overrideText === undefined) {
    draft.value = '';
    stagedContext.value = null;
  }

  const userMsg: AgentMessageItem = {
    id: `local_u_${Date.now()}`,
    role: 'user',
    content: text,
  };
  const assistantMsg: AgentMessageItem = {
    id: `local_a_${Date.now()}`,
    role: 'assistant',
    content: '',
    reasoning: '',
    tool_calls: [],
    proposal_ids: [],
    cards: [],
    followups: [],
  };
  messages.value = [...messages.value, userMsg, assistantMsg];
  const assistantIdx = messages.value.length - 1;
  scrollToBottom(true);

  const controller = new AbortController();
  streamAbort.value = controller;
  streaming.value = true;
  liveStage.value = 'thinking';
  if (!runningSessionIds.value.includes(sid)) {
    runningSessionIds.value = [...runningSessionIds.value, sid];
  }

  try {
    await streamPost(
      `/api/v1/admin/agent/sessions/${encodeURIComponent(sid)}/chat`,
      {
        message: text,
        mode: auth.isSuperadmin ? agentMode.value : 'analysis',
        token_budget: tokenBudget.value,
        model_id: selectedModelId.value,
        reasoning_effort: selectedEffort.value,
      },
      (ev) => handleStreamEvent(assistantIdx, ev),
      controller.signal,
    );
  } catch (e: any) {
    if (e?.name === 'AbortError') {
      const cur = messages.value[assistantIdx];
      if (cur && !cur.content) cur.content = t('admin.agent.stoppedNote');
    } else {
      toast.err(t('admin.agent.chatFailed', undefined, { msg: e.message || 'error' }));
    }
  } finally {
    if (streamAbort.value === controller) {
      streaming.value = false;
      liveStage.value = '';
      streamAbort.value = null;
    }
    runningSessionIds.value = runningSessionIds.value.filter((x) => x !== sid);
    scrollToBottom();
  }
}

async function truncateAndRerun(fromMessageId: string | number, promptText: string) {
  const sid = activeSessionId.value;
  if (!sid || streaming.value) return;
  const numericId = Number(fromMessageId);
  if (!Number.isFinite(numericId) || numericId <= 0) return;

  try {
    const res = await post(
      `/api/v1/admin/agent/sessions/${encodeURIComponent(sid)}/messages/${numericId}/truncate`,
      {},
    );
    messages.value = Array.isArray(res?.messages) ? res.messages : [];
    proposals.value = Array.isArray(res?.proposals) ? res.proposals : [];
    emitProposalsChanged();
    await sendMessage(promptText);
  } catch (e: any) {
    if (e instanceof HttpError && e.status === 409) {
      const shouldFork = await ask({
        title: t('admin.agent.forkProtectTitle'),
        desc: t('admin.agent.forkProtectDesc'),
        okText: t('admin.agent.forkProtectConfirm'),
      });
      if (!shouldFork) return;
      const forked = await post(`/api/v1/admin/agent/sessions/${encodeURIComponent(sid)}/fork`, {
        upto_message_id: numericId,
      });
      if (forked?.session?.id) {
        sessions.value = [forked.session, ...sessions.value];
        activeSessionId.value = forked.session.id;
        messages.value = Array.isArray(forked.messages) ? forked.messages : [];
        proposals.value = [];
        toast.ok(t('admin.agent.forkCreatedToast'));
        await sendMessage(promptText);
      }
      return;
    }
    toast.err(e?.message || 'error');
  }
}

async function regenerateFromAssistant(msgIdx: number) {
  if (streaming.value) return;
  const userIdx = msgIdx - 1;
  if (userIdx < 0 || messages.value[userIdx]?.role !== 'user') return;
  const userMsg = messages.value[userIdx];
  await truncateAndRerun(userMsg.id, userMsg.content);
}

function startEditMessage(msg: AgentMessageItem) {
  editingMsgId.value = msg.id;
  editingMsgDraft.value = String(msg.content || '');
}

async function submitEditMessage(msg: AgentMessageItem) {
  const nextText = editingMsgDraft.value.trim();
  if (!nextText) return;
  editingMsgId.value = null;
  await truncateAndRerun(msg.id, nextText);
}

async function handleProposalApply(payload: {
  proposalId: string;
  selectedItemIds: string[];
  confirmations: Record<string, string>;
  itemOverrides?: Record<string, Record<string, any>>;
}) {
  applyingProposalId.value = payload.proposalId;
  try {
    const res = await post(`/api/v1/admin/agent/proposals/${encodeURIComponent(payload.proposalId)}/apply`, {
      selected_item_ids: payload.selectedItemIds,
      confirmations: payload.confirmations,
      item_overrides: payload.itemOverrides || {},
    });
    if (res?.proposal?.id) {
      proposals.value = proposals.value.map((p) => (p.id === res.proposal.id ? res.proposal : p));
    }
    if (res?.receipt_message?.id) {
      messages.value = [...messages.value, res.receipt_message];
      scrollToBottom(true);
    }
    if (res?.state_summary) stateSummary.value = res.state_summary;
    emitProposalsChanged();
    void loadStateSummary();
    void refreshSessionsList();
    if (res?.ok) {
      toast.ok(t('admin.agent.proposalAppliedToast'));
    } else {
      const errItem = (res?.results || []).find((r: any) => !r.ok);
      toast.err(t('admin.agent.proposalApplyFailed', undefined, { msg: errItem?.error || 'partial error' }));
    }
  } catch (e: any) {
    toast.err(t('admin.agent.proposalApplyFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    applyingProposalId.value = '';
  }
}

async function handleProposalReconcile({ proposalId }: { proposalId: string }) {
  const sid = activeSessionId.value;
  if (!sid || !auth.isSuperadmin || applyingProposalId.value || streaming.value) return;
  const url = `/api/v1/admin/agent/proposals/${encodeURIComponent(proposalId)}/reconcile`;
  applyingProposalId.value = proposalId;
  try {
    const result = await post(url, { resolution: 'inspect' });
    if (activeSessionId.value !== sid) return;
    if (result?.status === 'review_required') {
      const archive = await ask({
        title: t('admin.agent.reviewPending'),
        desc: t(result.observation === 'matched' ? 'admin.agent.matchedHint' : 'admin.agent.unknownHint'),
        danger: true,
        okText: t('admin.agent.archiveUnknown'),
      });
      if (!archive || activeSessionId.value !== sid) return;
      await post(url, { resolution: 'archive_unknown' });
    }
    if (activeSessionId.value === sid && !streaming.value) await openSession(sid);
    emitProposalsChanged();
    void refreshSessionsList();
    toast.ok(t('admin.agent.reconciled'));
  } catch (e: any) {
    toast.err(e.message || t('admin.agent.reviewPending'));
  } finally {
    applyingProposalId.value = '';
  }
}

async function handleProposalRollback(payload: { proposalId: string }) {
  const ok = await ask({
    title: t('admin.agent.proposalRollbackConfirmTitle'),
    desc: t('admin.agent.proposalRollbackConfirmDesc'),
    danger: true,
    okText: t('admin.agent.proposalRollback'),
  });
  if (!ok) return;
  applyingProposalId.value = payload.proposalId;
  try {
    const res = await post(`/api/v1/admin/agent/proposals/${encodeURIComponent(payload.proposalId)}/rollback`, {});
    if (res?.proposal?.id) {
      proposals.value = proposals.value.map((p) => (p.id === res.proposal.id ? res.proposal : p));
    }
    if (res?.receipt_message?.id) {
      messages.value = [...messages.value, res.receipt_message];
      scrollToBottom(true);
    }
    if (res?.state_summary) stateSummary.value = res.state_summary;
    emitProposalsChanged();
    void loadStateSummary();
    toast.ok(t('admin.agent.proposalRolledBackToast'));
  } catch (e: any) {
    toast.err(t('admin.agent.proposalRollbackFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    applyingProposalId.value = '';
  }
}

async function handleProposalReject(payload: { proposalId: string }) {
  applyingProposalId.value = payload.proposalId;
  try {
    const res = await post(`/api/v1/admin/agent/proposals/${encodeURIComponent(payload.proposalId)}/reject`, {
      reason: '',
    });
    if (res?.proposal?.id) {
      proposals.value = proposals.value.map((p) => (p.id === res.proposal.id ? res.proposal : p));
    }
    if (res?.receipt_message?.id) {
      messages.value = [...messages.value, res.receipt_message];
      scrollToBottom(true);
    }
    emitProposalsChanged();
    void refreshSessionsList();
    toast.ok(t('admin.agent.proposalRejectedToast'));
  } catch (e: any) {
    toast.err(t('admin.agent.proposalRejectFailed', undefined, { msg: e.message || 'error' }));
  } finally {
    applyingProposalId.value = '';
  }
}

function toggleReasoning(msgId: string | number) {
  const k = String(msgId);
  expandedReasoning.value[k] = !expandedReasoning.value[k];
}

function toggleToolGroup(msgId: string | number) {
  const k = String(msgId);
  expandedToolGroups.value[k] = !expandedToolGroups.value[k];
}

function toggleToolDetail(toolId: string) {
  expandedTools.value[toolId] = !expandedTools.value[toolId];
}

function toolGroupLabel(calls: any[]): string {
  const total = calls.length;
  const done = calls.filter((c) => c.status === 'ok' || c.status === 'error').length;
  if (done < total) {
    return t('admin.agent.toolsRunningSummaryLabel', undefined, { done, total });
  }
  return t('admin.agent.toolsSummaryLabel', undefined, { count: total });
}

function onComposerKeydown(ev: KeyboardEvent) {
  if (slashMatches.value.length && !ev.isComposing) {
    if (ev.key === 'ArrowDown') {
      ev.preventDefault();
      slashActiveIdx.value = (slashActiveIdx.value + 1) % slashMatches.value.length;
      return;
    }
    if (ev.key === 'ArrowUp') {
      ev.preventDefault();
      slashActiveIdx.value = (slashActiveIdx.value - 1 + slashMatches.value.length) % slashMatches.value.length;
      return;
    }
    if (ev.key === 'Enter' && !ev.shiftKey) {
      ev.preventDefault();
      selectSlashCommand(slashMatches.value[slashActiveIdx.value]);
      return;
    }
    if (ev.key === 'Escape') {
      draft.value = '';
      return;
    }
  }
  if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
    ev.preventDefault();
    void sendMessage();
  }
}

onMounted(bootstrap);
onBeforeUnmount(() => {
  releaseSessionsFocus();
  releaseSummaryFocus();
  detachLocalStream();
  if (highlightTimer) clearTimeout(highlightTimer);
  if (codeEnhanceTimer) clearTimeout(codeEnhanceTimer);
});
</script>

<template>
  <div class="ag-page">
    <Teleport defer to="#agent-toolbar">
      <div class="ag-topbar" role="group" :aria-label="t('admin.agent.runtimeStripAria')">
        <h1 class="text-sm truncate">{{ t('admin.agent.title') }}</h1>
        <span class="badge mono shrink-0" :class="envBadgeClass">
          {{ String(stateSummary?.environment || '—').toUpperCase() }}
        </span>
      </div>
    </Teleport>

    <BaseDialog :open="showModelSettings" :title="t('admin.agent.modelLabel')" size="sm" @close="showModelSettings = false">
      <div class="grid gap-4">
        <label class="grid gap-1 text-xs">
          <span>{{ t('admin.agent.modelAria') }}</span>
          <select
            :value="selectedModelId"
            :disabled="!auth.isSuperadmin || savingModel"
            :aria-label="t('admin.agent.modelAria')"
            class="field w-full"
            @change="updateAgentConfigPatch({ model_id: ($event.target as HTMLSelectElement).value })"
          >
            <option value="auto">
              {{ t('admin.agent.modelAutoShort', undefined, { model: activeBrainLabel }) }}
            </option>
            <option v-for="m in availableModels" :key="m.id" :value="m.id">
              {{ m.name }} ({{ m.provider_name || m.api_format }})
            </option>
          </select>
        </label>
        <label v-if="auth.isSuperadmin" class="grid gap-1 text-xs">
          <span>{{ t('admin.agent.fallbackModelAria') }}</span>
          <select
            :value="selectedFallbackModelId"
            :disabled="savingModel"
            :aria-label="t('admin.agent.fallbackModelAria')"
            class="field w-full"
            @change="updateAgentConfigPatch({ fallback_model_id: ($event.target as HTMLSelectElement).value })"
          >
            <option value="">{{ t('admin.agent.fallbackNone') }}</option>
            <option v-for="m in availableModels" :key="m.id" :value="m.id">
              {{ t('admin.agent.fallbackPrefix') }}: {{ m.name }}
            </option>
          </select>
        </label>
        <label class="grid gap-1 text-xs">
          <span>{{ t('admin.agent.effortAria') }}</span>
          <select
            :value="selectedEffort"
            :disabled="!auth.isSuperadmin || savingModel"
            :aria-label="t('admin.agent.effortAria')"
            class="field w-full"
            @change="updateAgentConfigPatch({ reasoning_effort: ($event.target as HTMLSelectElement).value })"
          >
            <option value="none">{{ t('admin.agent.effortNone') }}</option>
            <option value="low">{{ t('admin.agent.effortLow') }}</option>
            <option value="medium">{{ t('admin.agent.effortMedium') }}</option>
            <option value="high">{{ t('admin.agent.effortHigh') }}</option>
          </select>
        </label>
      </div>
    </BaseDialog>

    <div class="ag-workspace">
      <div
        v-if="showSessionsPanel"
        class="ag-left-slot"
        :class="{ 'is-overlay': isCompactAgent }"
      >
        <div
          v-if="isCompactAgent"
          class="ag-drawer-scrim"
          @click="showSessionsPanel = false"
        />
        <div
          id="ag-sessions-panel"
          ref="sessionsPanelRef"
          tabindex="-1"
          :role="isCompactAgent ? 'dialog' : undefined"
          :aria-modal="isCompactAgent ? 'true' : undefined"
          :aria-label="isCompactAgent ? t('admin.agent.historyDrawerAria') : undefined"
          class="ag-drawer-surface ag-drawer-surface--left"
        >
          <AgentSessionDrawer
            :sessions="sessions"
            :activeSessionId="activeSessionId"
            :runningIds="runningSessionIds"
            @close="showSessionsPanel = false"
            @select="openSession"
            @create="createSession"
            @delete="deleteSession"
            @rename="renameSession"
            @toggle-pin="togglePinSession"
            @export="exportSessionMarkdown"
          />
        </div>
      </div>

      <section class="ag-main-stage">
        <p v-if="!auth.isSuperadmin" role="status" class="ag-readonly-banner">
          {{ t('admin.agent.readonlyNotice') }}
        </p>

        <div v-if="lastSavedPref" role="status" class="ag-pref-toast">
          <Bookmark :size="13" />
          <span class="truncate">{{ t('admin.agent.prefAutoSaved', undefined, { text: lastSavedPref.content }) }}</span>
          <button
            type="button"
            class="btn btn-quiet btn-sm"
            @click="removePreference(lastSavedPref.id)"
          >
            <Undo2 :size="12" />
            <span>{{ t('admin.agent.undoBtn') }}</span>
          </button>
          <button
            type="button"
            class="btn btn-quiet btn-icon btn-sm"
            :aria-label="t('common.close')"
            @click="lastSavedPref = null"
          >
            <X :size="12" />
          </button>
        </div>

        <div ref="chatScrollRef" class="ag-stream scroll-area" @scroll.passive="onStreamScroll">
          <div class="ag-stream-inner">
            <div v-if="!messages.length && !loading" class="ag-empty">
              <img src="/favicon.svg" alt="" class="size-10 mb-2" />
              <h2 class="ag-empty-title">{{ t('admin.agent.emptyWelcomeTitle') }}</h2>
              <p class="ag-empty-desc">{{ t('admin.agent.emptyWelcomeDesc') }}</p>

              <div v-if="(insightsPayload?.insights || []).length" class="ag-insights-panel" :aria-label="t('admin.agent.insightsTitle')">
                <div class="ag-insights-head">
                  <span class="ag-insights-title">{{ t('admin.agent.insightsTitle') }}</span>
                  <span class="ag-insights-hint">{{ t('admin.agent.insightsClickToAsk') }}</span>
                </div>
                <div class="ag-insights-grid">
                  <button
                    v-for="ins in insightsPayload?.insights"
                    :key="ins.id"
                    type="button"
                    class="insight-card"
                    :class="INSIGHT_CARD_CLASS[ins.severity] || 'insight-card--info'"
                    @click="stagePrompt({ label: ins.title, prompt: ins.suggested_prompt })"
                  >
                    <div class="ag-insight-top">
                      <span class="ag-insight-name">{{ ins.title }}</span>
                      <span v-if="ins.metric" class="badge mono">{{ ins.metric }}</span>
                    </div>
                    <span class="ag-insight-desc">{{ ins.detail }}</span>
                  </button>
                </div>
              </div>

              <p class="ag-empty-desc mt-4">{{ t('nav.workspace.prepare') }}</p>
              <div class="ag-starters" role="group" :aria-label="t('admin.agent.startersLabel')">
                <button
                  v-for="sp in STARTER_PROMPTS"
                  :key="sp.id"
                  type="button"
                  class="ag-starter-btn"
                  @click="stagePrompt({ label: t(`nav.workspace.${sp.id}`), prompt: t(sp.key) })"
                >
                  <strong class="flex items-center gap-2 text-[var(--ink-strong)]">
                    <component :is="taskIcons[sp.id]" :size="16" class="text-[var(--ds-color-brand)] shrink-0" aria-hidden="true" />
                    {{ t(`nav.workspace.${sp.id}`) }}
                  </strong>
                  <span>{{ t(sp.key) }}</span>
                  <ArrowUpRight :size="15" aria-hidden="true" />
                </button>
              </div>
            </div>

            <article
              v-for="(msg, mIdx) in messages"
              :key="msg.id"
              class="ag-msg"
              :class="msg.role === 'user' ? 'is-user' : 'is-assistant'"
            >
              <header v-if="msg.role === 'assistant'" class="ag-msg-head">
                <span class="ag-msg-role">{{ t('admin.agent.roleAssistant') }}</span>
                <span v-if="msg.model_meta?.fallback_to" class="badge badge-warn mono">
                  {{ t('admin.agent.fallbackBadge', undefined, { to: msg.model_meta.fallback_to }) }}
                </span>
                <span v-if="msg.model_meta?.stopped" class="badge mono">
                  {{ t('admin.agent.stoppedBadge') }}
                </span>
                <span v-if="msg.created_at" class="ag-msg-time mono num">{{ fmtDateTime(msg.created_at, activeTz) }}</span>
                <span v-if="msg.model_meta?.mode" class="badge mono">{{ modeOptions.find(opt => opt.id === msg.model_meta?.mode)?.label }}</span>
                <span v-if="msg.model_meta?.budget_used" class="ag-msg-time mono num" :title="t('admin.agent.budgetHint')">
                  ≈ {{ msg.model_meta.budget_used }} / {{ msg.model_meta.token_budget }}
                </span>
                <span v-if="msg.model_meta?.duration_ms" class="ag-msg-time mono num">{{ Math.round(msg.model_meta.duration_ms / 100) / 10 }}s</span>
                <span v-if="formatUsageSummary(msg.usage)" class="ag-msg-time mono num">{{ formatUsageSummary(msg.usage) }}</span>
              </header>

              <div v-if="msg.reasoning" class="ag-reasoning-wrap">
                <button
                  type="button"
                  class="btn btn-quiet btn-sm"
                  :aria-expanded="!!expandedReasoning[String(msg.id)]"
                  :aria-controls="expandedReasoning[String(msg.id)] ? `ag-reason-${msg.id}` : undefined"
                  @click="toggleReasoning(msg.id)"
                >
                  <ChevronDown v-if="expandedReasoning[String(msg.id)]" :size="13" />
                  <ChevronRight v-else :size="13" />
                  <span>{{ t('admin.agent.reasoningTitle') }}</span>
                </button>
                <pre
                  v-if="expandedReasoning[String(msg.id)]"
                  :id="`ag-reason-${msg.id}`"
                  tabindex="0"
                  class="ag-reasoning-box mono"
                >{{ msg.reasoning }}</pre>
              </div>

              <div v-if="(msg.tool_calls || []).length" class="ag-tools-group" :aria-label="t('admin.agent.toolsTitle')">
                <button
                  type="button"
                  class="ag-tools-summary"
                  :aria-expanded="!!expandedToolGroups[String(msg.id)]"
                  :aria-controls="expandedToolGroups[String(msg.id)] ? `ag-tools-${msg.id}` : undefined"
                  @click="toggleToolGroup(msg.id)"
                >
                  <Wrench :size="13" class="shrink-0" />
                  <span>{{ toolGroupLabel(msg.tool_calls || []) }}</span>
                  <ChevronDown v-if="expandedToolGroups[String(msg.id)]" :size="13" class="shrink-0" />
                  <ChevronRight v-else :size="13" class="shrink-0" />
                </button>

                <div v-if="expandedToolGroups[String(msg.id)]" :id="`ag-tools-${msg.id}`" class="ag-traces">
                  <div v-for="tc in msg.tool_calls" :key="tc.id" class="ag-trace-wrap">
                    <div class="ag-trace-row">
                      <span class="mono ag-trace-name">{{ tc.name }}</span>
                      <span
                        class="badge mono"
                        :class="tc.status === 'error' ? 'badge-down' : tc.status === 'ok' ? 'badge-up' : 'badge-accent'"
                      >
                        {{ tc.status === 'error' ? t('admin.agent.toolError') : tc.status === 'ok' ? t('admin.agent.toolDone') : t('admin.agent.toolRunning') }}
                      </span>
                      <span v-if="typeof tc.duration_ms === 'number'" class="ag-trace-ms mono num">
                        {{ t('admin.agent.toolDurationMs', undefined, { ms: tc.duration_ms }) }}
                      </span>
                      <span v-if="tc.summary" class="ag-trace-summary truncate">{{ tc.summary }}</span>
                      <button
                        v-if="tc.result_preview || (tc.arguments && Object.keys(tc.arguments).length)"
                        type="button"
                        class="btn btn-quiet btn-sm ag-trace-toggle"
                        :aria-expanded="!!expandedTools[tc.id]"
                        :aria-controls="expandedTools[tc.id] ? `ag-tool-det-${tc.id}` : undefined"
                        @click="toggleToolDetail(tc.id)"
                      >
                        <span>{{ expandedTools[tc.id] ? t('admin.agent.toolCollapseDetails') : t('admin.agent.toolExpandDetails') }}</span>
                      </button>
                    </div>
                    <div v-if="expandedTools[tc.id]" :id="`ag-tool-det-${tc.id}`" class="ag-trace-detail mono">
                      <div v-if="tc.arguments && Object.keys(tc.arguments).length">
                        <strong>{{ t('admin.agent.toolArgsLabel') }}:</strong> {{ JSON.stringify(tc.arguments) }}
                      </div>
                      <div v-if="tc.result_preview">
                        <strong>{{ t('admin.agent.toolResultPreviewLabel') }}:</strong> {{ tc.result_preview }}
                      </div>
                    </div>
                  </div>
                </div>
              </div>

              <div v-if="(msg.cards || []).length" class="ag-cards-stack">
                <AgentRichCard v-for="(card, ci) in msg.cards" :key="ci" :card="card" :executor-key="auth.isSuperadmin ? agentConfig?.executor_public_key : undefined" @stage="stagePrompt" />
              </div>

              <template v-if="msg.role === 'user' && editingMsgId === msg.id">
                <textarea
                  v-model="editingMsgDraft"
                  rows="3"
                  class="field ag-edit-msg-input"
                  :aria-label="t('admin.agent.editMsgBtn')"
                />
                <div class="ag-msg-ops">
                  <button type="button" class="btn btn-primary btn-sm" @click="submitEditMessage(msg)">
                    <Check :size="12" />
                    <span>{{ t('admin.agent.rerunBtn') }}</span>
                  </button>
                  <button type="button" class="btn btn-ghost btn-sm" @click="editingMsgId = null">
                    {{ t('common.cancel') }}
                  </button>
                </div>
              </template>
              <template v-else>
                <!-- lint-allow-v-html: sanitized by renderSafeMarkdown -->
                <div
                  v-if="msg.content && msg.role === 'assistant'"
                  class="ag-md"
                  v-html="renderMessageMarkdown(msg)"
                />
                <div v-else-if="msg.content" class="ag-msg-text">{{ msg.content }}</div>
              </template>

              <div v-for="pid in (msg.proposal_ids || [])" :key="pid" class="ag-msg-proposal">
                <AgentProposalCard
                  v-if="proposalMap[pid]"
                  :proposal="proposalMap[pid]"
                  :busy="applyingProposalId === pid"
                  @apply="handleProposalApply"
                  @reject="handleProposalReject"
                  @rollback="handleProposalRollback"
                  @reconcile="handleProposalReconcile"
                  @verify="sendMessage($event.prompt)"
                />
              </div>

              <div v-if="!streaming && msg.content && editingMsgId !== msg.id" class="ag-msg-ops">
                <button
                  type="button"
                  class="btn btn-quiet btn-sm"
                  :aria-label="t('admin.agent.copyMsgBtn')"
                  @click="copyMessageContent(msg)"
                >
                  <Check v-if="copiedMsgId === String(msg.id)" :size="12" />
                  <Copy v-else :size="12" />
                  <span>{{ copiedMsgId === String(msg.id) ? t('admin.agent.copiedShort') : t('admin.agent.copyMsgBtn') }}</span>
                </button>
                <button
                  v-if="msg.role === 'user' && typeof msg.id === 'number'"
                  type="button"
                  class="btn btn-quiet btn-sm"
                  @click="startEditMessage(msg)"
                >
                  <Pencil :size="12" />
                  <span>{{ t('admin.agent.editMsgBtn') }}</span>
                </button>
                <button
                  type="button"
                  v-if="msg.role === 'assistant' && mIdx > 0 && messages[mIdx - 1]?.role === 'user'"
                  class="btn btn-quiet btn-sm"
                  @click="regenerateFromAssistant(mIdx)"
                >
                  <RotateCcw :size="12" />
                  <span>{{ t('admin.agent.regenerateBtn') }}</span>
                </button>
                <button
                  v-if="msg.role === 'assistant' && msg.model_meta?.kind === 'proposal_receipt'"
                  type="button"
                  class="btn btn-quiet btn-sm"
                  @click="sendMessage(msg.followups?.[0] || t('admin.agent.proposalVerifyPrompt', undefined, { title: msg.model_meta?.proposal_id || '' }))"
                >
                  <GitFork :size="12" />
                  <span>{{ t('admin.agent.proposalVerifyEffectBtn') }}</span>
                </button>
              </div>

              <div
                v-if="!streaming && msg.role === 'assistant' && String(msg.id) === latestAssistantId && (msg.followups || []).length"
                class="ag-followups"
              >
                <button
                  v-for="(fu, fi) in msg.followups"
                  :key="fi"
                  type="button"
                  class="ag-followup-chip"
                  @click="sendMessage(fu)"
                >
                  <Sparkles :size="11" />
                  <span>{{ fu }}</span>
                </button>
              </div>
            </article>

            <div v-if="streaming" class="ag-stage-pill" role="status">
              <Loader2 :size="13" class="animate-spin shrink-0" />
              <span>{{ stageStatusLabel }}</span>
            </div>
          </div>
        </div>

        <button
          v-if="userScrolledUp"
          type="button"
          class="ag-scroll-bottom-btn"
          :aria-label="t('admin.agent.scrollToBottom')"
          @click="scrollToBottom(true)"
        >
          <ArrowDown :size="14" />
          <span>{{ t('admin.agent.scrollToBottom') }}</span>
        </button>

        <div class="ag-composer-deck">
          <AgentSlashMenu
            v-if="slashMatches.length && !streaming"
            :commands="slashMatches"
            :activeIndex="slashActiveIdx"
            class="ag-slash-wrap"
            @select="selectSlashCommand"
          />
          <footer
            class="ag-composer"
            :class="{ 'is-staged': Boolean(stagedContext), 'is-highlighted': composerHighlighted }"
          >
            <div v-if="stagedContext" class="ag-staged-bar">
              <div class="ag-staged-top">
                <span class="badge badge-accent ag-staged-badge">
                  <Sparkles :size="12" />
                  <span>{{ t('admin.agent.stagedContextLabel') }}: {{ stagedContext.label }}</span>
                </span>
                <button
                  type="button"
                  class="btn btn-quiet btn-icon btn-sm"
                  :aria-label="t('admin.agent.stagedContextClearAria')"
                  :title="t('admin.agent.stagedContextClearAria')"
                  @click="clearStagedContext"
                >
                  <X :size="14" />
                </button>
              </div>
              <p class="ag-staged-preview">{{ stagedContext.prompt }}</p>
              <p class="ag-staged-hint">{{ t('admin.agent.stagedContextHint') }}</p>
            </div>

            <div v-if="uncertainSteps.length" role="alert" class="text-xs text-[var(--warn)]">
              {{ t('admin.agent.uncertainSteps') }} · {{ uncertainSteps.join(', ') }}
            </div>
            <div class="flex flex-wrap items-center justify-between gap-2 pb-2">
              <div role="group" class="flex gap-1" :aria-label="t('admin.agent.modeLabel')">
                <button v-for="opt in modeOptions" :key="opt.id" type="button"
                  class="btn btn-sm" :class="agentMode === opt.id ? 'btn-primary' : 'btn-quiet'"
                  :aria-pressed="agentMode === opt.id" :disabled="streaming" @click="agentMode = opt.id">
                  {{ opt.label }}
                </button>
              </div>
              <select v-model.number="tokenBudget" class="field text-xs !w-auto" :disabled="streaming"
                :title="t('admin.agent.budgetHint')" :aria-label="t('admin.agent.budget')">
                <option v-for="n in [8000, 16000, 32000, 64000, 120000]" :key="n" :value="n">{{ n/1000 }}k tokens</option>
              </select>
            </div>
            <p v-if="agentMode === 'develop'" class="text-xs pb-2">{{ t('admin.agent.developerHint') }}</p>
            <textarea
              ref="composerInputRef"
              v-model="draft"
              rows="2"
              autocomplete="off"
              spellcheck="false"
              class="field ag-input"
              :aria-label="t('admin.agent.inputLabel')"
              :placeholder="stagedContext ? t('admin.agent.stagedPlaceholder') : t('admin.agent.inputPlaceholderSlash')"
              :disabled="streaming"
              @keydown="onComposerKeydown"
            />
            <div class="ag-composer-actions">
              <button type="button" class="btn btn-quiet btn-sm min-w-0"
                :title="t('admin.agent.modelLabel')" @click="showModelSettings = true">
                <span class="truncate">{{ t('admin.agent.modelLabel') }}</span>
                <ChevronDown :size="14" />
              </button>
              <button type="button" class="btn btn-quiet btn-icon shrink-0" :aria-label="t('admin.agent.prefsBtn')"
                :title="t('admin.agent.prefsBtn')" @click="showPrefsModal = true">
                <Bookmark :size="15" />
              </button>
              <button type="button" class="btn btn-quiet btn-sm"
                :aria-expanded="showSessionsPanel"
                :aria-controls="showSessionsPanel ? 'ag-sessions-panel' : undefined"
                @click="showSessionsPanel = !showSessionsPanel">
                {{ t('admin.agent.sidebarSessionsToggle') }}
              </button>
              <button type="button" class="btn btn-quiet btn-sm"
                :aria-expanded="showSummaryPanel"
                :aria-controls="showSummaryPanel ? 'ag-summary-panel' : undefined"
                @click="showSummaryPanel = !showSummaryPanel">
                {{ t('admin.agent.sidebarSummaryToggle') }}
              </button>
              <span class="flex-1" aria-hidden="true" />
              <button
                v-if="streaming"
                type="button"
                class="btn btn-ghost is-danger"
                @click="stopGeneration"
              >
                <Square :size="14" />
                <span>{{ t('admin.agent.stop') }}</span>
              </button>
              <button
                v-else
                type="button"
                class="btn btn-primary"
                :disabled="!canSend"
                @click="sendMessage()"
              >
                <RefreshCw v-if="loading" :size="14" class="animate-spin shrink-0" />
                <Send v-else :size="14" />
                <span>{{ t('admin.agent.send') }}</span>
              </button>
            </div>
          </footer>
        </div>
      </section>

      <div
        v-if="showSummaryPanel"
        class="ag-right-slot"
        :class="{ 'is-overlay': isCompactAgent }"
      >
        <div
          v-if="isCompactAgent"
          class="ag-drawer-scrim"
          @click="showSummaryPanel = false"
        />
        <div
          id="ag-summary-panel"
          ref="summaryPanelRef"
          tabindex="-1"
          :role="isCompactAgent ? 'dialog' : undefined"
          :aria-modal="isCompactAgent ? 'true' : undefined"
          :aria-label="isCompactAgent ? t('admin.agent.summaryTitle') : undefined"
          class="ag-drawer-surface ag-drawer-surface--right"
        >
          <AgentStrategySidebar
            :summary="stateSummary"
            :inspector="inspectorPayload"
            :patrol="patrolReport"
            :runningPatrol="runningPatrol"
            :loading="summaryLoading"
            :tradingPaused="isTradingPaused"
            :togglingKey="togglingKey"
            :isSuperadmin="auth.isSuperadmin"
            :closable="isCompactAgent"
            @refresh="loadStateSummary"
            @run-patrol="runPatrolNow"
            @stage="stagePrompt"
            @toggle="handleQuickToggle"
            @close="showSummaryPanel = false"
          />
        </div>
      </div>
    </div>

    <AgentPreferencesModal
      v-if="showPrefsModal"
      :preferences="preferences"
      :isSuperadmin="auth.isSuperadmin"
      :busy="prefsBusy"
      @close="showPrefsModal = false"
      @add="addPreference"
      @remove="removePreference"
    />
  </div>
</template>

<style scoped>
.ag-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background-color: var(--ds-color-bg-page);
}
.ag-topbar {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
@media (max-width: 639px) {
  .ag-topbar { gap: var(--sp-1); }
}
.ag-workspace {
  flex: 1;
  min-height: 0;
  display: flex;
  overflow: hidden;
  position: relative;
}
.ag-left-slot,
.ag-right-slot {
  display: flex;
  min-height: 0;
  flex-shrink: 0;
}
.ag-drawer-surface {
  display: flex;
  min-height: 0;
  height: 100%;
  outline: none;
}
.ag-left-slot.is-overlay,
.ag-right-slot.is-overlay {
  position: fixed;
  inset: 0;
  z-index: var(--z-drawer);
  display: flex;
}
.ag-right-slot.is-overlay {
  justify-content: flex-end;
}
.ag-drawer-scrim {
  position: absolute;
  inset: 0;
  background-color: var(--overlay-scrim);
  backdrop-filter: blur(2px);
}
.ag-left-slot.is-overlay .ag-drawer-surface,
.ag-right-slot.is-overlay .ag-drawer-surface {
  position: relative;
  z-index: 1;
  max-width: 92vw;
  box-shadow: var(--shadow-dialog);
}
.ag-left-slot.is-overlay .ag-drawer-surface {
  width: min(320px, 86vw);
}
.ag-right-slot.is-overlay .ag-drawer-surface {
  width: min(400px, 92vw);
}
@media (prefers-reduced-motion: no-preference) {
  .ag-drawer-scrim { animation: astra-fade-in var(--dur-base) var(--ease-out); }
  .ag-left-slot.is-overlay .ag-drawer-surface--left { animation: ag-drawer-in-left var(--dur-slow) var(--ease-out); }
  .ag-right-slot.is-overlay .ag-drawer-surface--right { animation: ag-drawer-in-right var(--dur-slow) var(--ease-out); }
}
@keyframes ag-drawer-in-left {
  from { transform: translateX(-100%); }
  to { transform: translateX(0); }
}
@keyframes ag-drawer-in-right {
  from { transform: translateX(100%); }
  to { transform: translateX(0); }
}
.ag-main-stage {
  position: relative;
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.ag-readonly-banner,
.ag-pref-toast {
  margin: var(--ds-space-2) var(--ds-space-4) 0;
  padding: var(--sp-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  font-size: var(--text-xs);
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
}
.ag-readonly-banner {
  border: 1px solid var(--warn-line);
  background-color: var(--warn-bg);
  color: var(--warn);
}
.ag-pref-toast {
  border: 1px solid var(--accent-line);
  background-color: var(--astra-brand-bg);
  color: var(--ds-color-text-primary);
}
.ag-stream {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--ds-space-4) var(--ds-space-4) var(--ds-space-3);
}
.ag-stream-inner {
  max-width: 760px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.ag-empty {
  width: min(100%, 760px);
  margin: var(--ds-space-6) auto;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--ds-space-2);
}
.ag-empty-title {
  margin: 0;
  letter-spacing: var(--track-display);
  font-size: clamp(22px, 2vw, 30px);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ag-empty-desc {
  margin: 0;
  max-width: 64ch;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-description);
}
.ag-insights-panel {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
  text-align: left;
  margin-top: var(--ds-space-2);
}
.ag-insights-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.ag-insights-title {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ag-insights-hint {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
}
.ag-insights-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: var(--ds-space-2);
}
.ag-insight-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.ag-insight-name {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ag-insight-desc {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
  line-height: 1.45;
}
.ag-starters {
  width: 100%;
  display: grid;
  gap: var(--ds-space-1);
}
.ag-starter-btn {
  border-radius: var(--r-card);
  background: var(--surface-2);
  width: 100%;
  display: grid;
  grid-template-columns: minmax(132px, 25%) 1fr auto;
  align-items: center;
  gap: var(--ds-space-3);
  padding: var(--ds-space-4);
  line-height: var(--leading-dense);
  font-size: var(--text-xs);
  color: var(--ink-2);
  text-align: left;
  cursor: pointer;
  transition: background-color var(--dur-fast) var(--ease-out);
}
.ag-starter-btn > svg {
  transition: transform var(--dur-base) var(--ease-out), color var(--dur-fast) var(--ease-out);
}

.ag-starter-btn:hover { background: var(--surface-3); }
.ag-starter-btn:hover > svg { color: var(--ds-color-brand); }
@media (hover: hover) and (prefers-reduced-motion: no-preference) {
  .ag-starter-btn:hover > svg { transform: translate(2px, -2px); }
}
@media (max-width: 639px) {
  .ag-empty { margin-top: 0; }
  .ag-stream { padding: var(--ds-space-3); }
  .ag-starter-btn { padding: var(--ds-space-3); grid-template-columns: 1fr auto; gap: var(--ds-space-1); }
  .ag-starter-btn > span { grid-row: 2; padding-left: var(--ds-space-5); }
  .ag-starter-btn > svg { grid-area: 1 / 2; }
}
.ag-msg {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
}
.ag-msg.is-user {
  align-self: flex-end;
  max-width: 82%;
  padding: var(--ds-space-3) var(--ds-space-4);
  border-radius: var(--r-card);
  border: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-2);
}
.ag-msg.is-assistant {
  padding: var(--ds-space-2) 0;
}
.ag-msg-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
}
.ag-msg-role {
  font-size: var(--text-4xs);
  font-weight: 600;
  color: var(--ds-color-text-description);
}
.ag-msg-time {
  font-size: var(--text-4xs);
  color: var(--ds-color-text-placeholder);
}
.ag-reasoning-wrap {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--ds-space-1);
}
.ag-reasoning-box {
  width: 100%;
  margin: 0;
  padding: var(--ds-space-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-subtle);
  background-color: var(--ds-color-bg-surface-1);
  color: var(--ds-color-text-description);
  font-size: var(--text-4xs);
  white-space: pre-wrap;
  max-height: 220px;
  overflow: auto;
}
.ag-tools-group {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
}
.ag-tools-summary {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: var(--sp-3);
  padding: var(--sp-1) var(--sp-5);
  min-height: 28px;
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-subtle);
  background-color: var(--ds-color-bg-surface-1);
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.ag-tools-summary:hover {
  border-color: var(--ds-color-border-strong);
  color: var(--ds-color-text-primary);
}
.ag-traces {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding-left: var(--ds-space-3);
  border-left: 2px solid var(--ds-color-border-subtle);
}
.ag-trace-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ag-trace-row {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  padding: var(--sp-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  background-color: var(--ds-color-bg-surface-1);
  font-size: var(--text-4xs);
}
.ag-trace-name {
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.ag-trace-ms {
  color: var(--ds-color-text-placeholder);
  flex-shrink: 0;
}
.ag-trace-summary {
  color: var(--ds-color-text-description);
  flex: 1;
  min-width: 0;
}
.ag-trace-toggle {
  flex-shrink: 0;
}
.ag-trace-detail {
  padding: var(--ds-space-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  background-color: var(--ds-color-bg-surface-1);
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-1);
  word-break: break-all;
}
.ag-cards-stack {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
}
.ag-msg-text {
  font-size: var(--text-base);
  line-height: var(--leading-body);
  overflow-wrap: anywhere;
  color: var(--ds-color-text-primary);
  white-space: pre-wrap;
}
.ag-edit-msg-input {
  width: 100%;
  min-width: 240px;
  font-size: var(--text-sm);
}
.ag-msg-ops {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ag-followups {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
  margin-top: var(--sp-1);
}
.ag-followup-chip {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-1) var(--sp-3);
  border-radius: var(--r-pill);
  border: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-1);
  color: var(--ds-color-text-secondary);
  font-size: var(--text-4xs);
  cursor: pointer;
}
.ag-followup-chip:hover {
  border-color: var(--accent-line);
  color: var(--ds-color-text-primary);
}
.ag-stage-pill {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-1) var(--sp-3);
  border-radius: var(--r-pill);
  border: 1px solid var(--accent-line);
  background-color: var(--astra-brand-bg);
  color: var(--ds-color-brand);
  font-size: var(--text-4xs);
  font-weight: 500;
}
.ag-scroll-bottom-btn {
  position: absolute;
  bottom: 132px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 10;
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-1) var(--sp-4);
  border-radius: var(--r-pill);
  border: 1px solid var(--ds-color-border-strong);
  background-color: var(--ds-color-bg-surface-1);
  color: var(--ds-color-text-primary);
  font-size: var(--text-4xs);
  cursor: pointer;
}
.ag-md {
  font-size: var(--text-base);
  line-height: var(--leading-body);
  color: var(--ds-color-text-primary);
}
.ag-md :deep(h1),
.ag-md :deep(h2) {
  font-size: var(--text-lg);
  font-weight: 600;
  margin: var(--ds-space-3) 0 var(--ds-space-1);
  color: var(--ds-color-text-primary);
}
.ag-md :deep(h3),
.ag-md :deep(h4) {
  font-size: var(--text-md);
  font-weight: 600;
  margin: var(--ds-space-2) 0 var(--sp-2);
  color: var(--ds-color-text-primary);
}
.ag-md :deep(p) {
  margin: 0 0 var(--ds-space-2);
}
.ag-md :deep(p:last-child) {
  margin-bottom: 0;
}
.ag-md :deep(ul),
.ag-md :deep(ol) {
  margin: 0 0 var(--ds-space-2);
  padding-left: var(--ds-space-4);
}
.ag-md :deep(code) {
  font-family: var(--font-mono);
  font-size: var(--text-xs);
  background-color: var(--ds-color-bg-surface-inset);
  padding: var(--sp-1) var(--sp-2);
  border-radius: var(--r-ctl);
}
.ag-md :deep(pre) {
  position: relative;
  padding: var(--ds-space-3);
  border-radius: var(--r-ctl);
  background-color: var(--ds-color-bg-surface-inset);
  overflow-x: auto;
  font-size: var(--text-xs);
}
.ag-md :deep(.ag-code-copy-btn) {
  position: absolute;
  top: 6px;
  right: 6px;
  padding: 2px 8px;
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-1);
  color: var(--ds-color-text-secondary);
  font-size: var(--text-4xs);
  cursor: pointer;
}
.ag-md :deep(table) {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--text-xs);
  margin: var(--ds-space-2) 0;
}
.ag-md :deep(th),
.ag-md :deep(td) {
  border: 1px solid var(--ds-color-border-subtle);
  padding: var(--sp-3) var(--ds-space-3);
  text-align: left;
}
.ag-msg-proposal {
  margin-top: var(--ds-space-2);
}
.ag-composer-deck {
  padding: 0 var(--ds-space-4) var(--ds-space-3);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.ag-slash-wrap {
  max-width: 760px;
  width: 100%;
  margin: 0 auto;
}
.ag-composer {
  max-width: 760px;
  width: 100%;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  padding: var(--ds-space-2) var(--ds-space-3);
  border: 1px solid var(--ds-color-border-default);
  border-radius: var(--r-card);
  background-color: var(--ds-color-bg-surface-1);
  transition: border-color var(--dur-base) var(--ease-out);
}
.ag-composer.is-staged {
  border-color: var(--accent-line);
}
.ag-composer:focus-within,
.ag-composer.is-highlighted {
  border-color: var(--ds-color-brand);
}
.ag-staged-bar {
  animation: astra-enter var(--dur-base) var(--ease-out);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  padding: var(--ds-space-2) var(--ds-space-3);
  border-radius: var(--r-ctl);
  background-color: var(--astra-brand-bg);
}
.ag-staged-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
}
.ag-staged-badge {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-1);
}
.ag-staged-preview {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--ds-color-text-primary);
  line-height: 1.5;
}
.ag-staged-hint {
  margin: 0;
  font-size: var(--text-4xs);
  color: var(--ds-color-text-description);
}
.ag-input {
  width: 100%;
  height: auto;
  padding: 0;
  resize: none;
  min-height: 44px;
  max-height: 180px;
  border: 0;
  background: transparent;
  color: var(--ds-color-text-primary);
  font-size: var(--text-base);
  line-height: 1.55;
  outline: none;
}
.ag-input:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.ag-input::placeholder {
  color: var(--ds-color-text-placeholder);
}
.ag-composer-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--ds-space-1);
  padding-top: var(--sp-2);
}
.ag-composer-actions button[aria-expanded="true"] {
  color: var(--ink-strong);
  background: var(--surface-2);
}
@media (max-width: 1120px) {
  .ag-msg.is-user {
    max-width: 96%;
  }
}
@media (max-width: 767px) {
  .ag-input {
    font-size: var(--text-md);
  }
}
@media (max-width: 639px) {
  .ag-composer-deck { padding: 0 var(--ds-space-3) max(var(--ds-space-3), env(safe-area-inset-bottom)); }
  .ag-composer-actions {
    gap: var(--sp-2);
  }
  .ag-composer-actions .btn {
    min-height: var(--h-md);
    padding-inline: var(--sp-4);
  }
  .ag-composer-actions .btn-icon {
    min-width: var(--h-md);
    padding-inline: 0;
  }
  .ag-scroll-bottom-btn {
    bottom: 148px;
  }
}
</style>
