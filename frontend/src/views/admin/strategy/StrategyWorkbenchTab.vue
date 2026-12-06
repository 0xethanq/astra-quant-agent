<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useApi } from '../../../composables/useApi';
import { useConfirm } from '../../../composables/useConfirm';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';

type Mode = 'quant' | 'llm' | 'hybrid';
type Version = {
  id: string;
  name: string;
  mode: Mode;
  cadence_minutes: number;
  exit_policy: 'chandelier' | 'managed';
  entry_policy?: 'original' | 'trend_guard_v1';
  model_binding?: { model: string };
};
type Replay = {
  id: string;
  status: 'running' | 'completed' | 'failed' | 'interrupted';
  steps: number;
  error?: string;
  request: { version_ids: string[]; start: string; end: string };
  report?: {
    limitations: string[];
    symbols: string[];
    arms: {
      version_id: string;
      name: string;
      model: string | null;
      metrics: { total_trades: number; total_return_pct: number; max_drawdown_pct: number; fees_usdt: number };
      decisions: Record<string, number>;
    }[];
  };
};
type Workbench = {
  versions: Version[];
  active_version: string | null;
  previous_version: string | null;
  account_scope: string;
  account_mode: string;
  replays: Replay[];
};

const props = defineProps<{ isSuperadmin: boolean }>();
const { api } = useApi();
const { ask } = useConfirm();
const { t } = useI18n();
const toast = useToast();
const root = '/api/v1/admin/strategy-workbench';
const modes: Mode[] = ['quant', 'llm', 'hybrid'];
const state = ref<Workbench>();
const job = ref<Replay>();
const busy = ref(false);
const name = ref('');
const mode = ref<Mode>('quant');
const cadence = ref(0);
const exitPolicy = ref<Version['exit_policy'] | ''>('');
const trendGuard = ref(false);
const settings = ref('');
const selected = ref('');
const compare = ref('');
const symbols = ref('');
const today = new Date();
const start = ref(new Date(today.getTime() - 86_400_000).toISOString().slice(0, 10));
const end = ref(today.toISOString().slice(0, 10));
const active = computed(() => state.value?.versions.find((version) => version.id === state.value?.active_version));
const chosen = computed(() => state.value?.versions.find((version) => version.id === selected.value));
const comparisons = computed(() => state.value?.versions.filter((version) => version.id !== selected.value) || []);
const usesBuiltInRules = computed(() => mode.value !== 'llm' && !settings.value.trim());
const showsGuardCount = computed(() => job.value?.report?.arms.some((arm) => arm.decisions.entry_guard_blocked !== undefined));
let poll: ReturnType<typeof setTimeout> | undefined;
let mounted = true;

async function load() {
  state.value = await api(root) as Workbench;
  if (!selected.value) selected.value = state.value.active_version || state.value.versions[0]?.id || '';
}

async function perform(action: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  try {
    await action();
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    busy.value = false;
  }
}

function saveVersion() {
  return perform(async () => {
    const extra = mode.value === 'llm'
      ? { prompt_instruction: settings.value.trim() || null }
      : { rules: settings.value.trim() ? JSON.parse(settings.value) : null };
    const version = await api(`${root}/versions`, {
      method: 'POST',
      body: JSON.stringify({
        name: name.value.trim(), mode: mode.value, cadence_minutes: cadence.value || null,
        exit_policy: exitPolicy.value || null, ...extra,
        entry_policy: usesBuiltInRules.value && trendGuard.value ? 'trend_guard_v1' : 'original',
      }),
    }) as Version;
    selected.value = version.id;
    name.value = '';
    settings.value = '';
    await load();
    toast.ok(t('admin.strategy.workbenchSaved'));
  });
}

async function activate(versionId: string | null) {
  if (!props.isSuperadmin || !state.value) return;
  const expected = state.value.active_version;
  const accountScope = state.value.account_scope;
  const version = state.value.versions.find((entry) => entry.id === versionId);
  if (!await ask({
    title: t('admin.strategy.workbenchPublish'),
    desc: t('admin.strategy.workbenchConfirm', undefined, {
      name: version?.name || t('admin.strategy.workbenchLegacy'),
      mode: state.value.account_mode.toUpperCase(),
    }),
    okText: t('admin.strategy.workbenchPublish'),
  })) return;
  await perform(async () => {
    await api(`${root}/activation`, {
      method: 'POST',
      body: JSON.stringify({ expected_version: expected, version_id: versionId, account_scope: accountScope }),
    });
    await load();
    toast.ok(t('admin.strategy.savedToast'));
  });
}

async function inspect(jobId: string) {
  clearTimeout(poll);
  job.value = await api(`${root}/replays/${jobId}`) as Replay;
  if (mounted && job.value.status === 'running') {
    poll = setTimeout(() => void perform(() => inspect(jobId)), 3000);
  }
}

function startReplay() {
  return perform(async () => {
    const result = await api(`${root}/replays`, {
      method: 'POST',
      body: JSON.stringify({
        version_ids: [selected.value, compare.value].filter(Boolean),
        symbols: symbols.value.split(/[,\s]+/).filter(Boolean),
        start: start.value,
        end: end.value,
      }),
    }) as Replay;
    await load();
    await inspect(result.id);
  });
}

onMounted(() => void perform(load));
onUnmounted(() => {
  mounted = false;
  clearTimeout(poll);
});
</script>

<template>
  <div class="workbench">
    <section v-if="state" class="card workshop-panel">
      <div>
        <h2>{{ t('admin.strategy.workbenchActive') }} · {{ state.account_mode.toUpperCase() }}</h2>
        <p v-if="active">
          {{ active.name }} · {{ t(`admin.strategy.workbenchMode.${active.mode}`) }} ·
          {{ t('admin.strategy.workbenchCadence', undefined, { minutes: active.cadence_minutes }) }} ·
          {{ t(`admin.strategy.workbenchExit.${active.exit_policy}`) }}
          <span v-if="active.entry_policy === 'trend_guard_v1'"> · {{ t('admin.strategy.workbenchTrendGuard') }}</span>
          <span v-if="active.model_binding?.model"> · {{ active.model_binding.model }}</span>
        </p>
        <p v-else>{{ t('admin.strategy.workbenchLegacy') }}</p>
      </div>
      <label class="workshop-field">
        {{ t('admin.strategy.workbenchVersion') }}
        <select v-model="selected" class="field" :aria-label="t('admin.strategy.workbenchVersion')">
          <option value="">{{ t('admin.strategy.workbenchSelect') }}</option>
          <option v-for="version in state.versions" :key="version.id" :value="version.id">
            {{ version.name }} · {{ t(`admin.strategy.workbenchMode.${version.mode}`) }} · {{ version.id.slice(0, 8) }}
            {{ version.entry_policy === 'trend_guard_v1' ? ` · ${t('admin.strategy.workbenchTrendGuard')}` : '' }}
          </option>
        </select>
      </label>
      <div v-if="isSuperadmin" class="workshop-actions">
        <button type="button" class="btn btn-primary" :disabled="busy || !chosen || chosen.id === state.active_version" @click="activate(selected)">
          {{ t('admin.strategy.workbenchPublish') }}
        </button>
        <button v-if="state.active_version || state.previous_version" type="button" class="btn btn-ghost" :disabled="busy"
          @click="activate(state.previous_version)">
          {{ t('admin.strategy.workbenchRollback') }}
        </button>
      </div>
    </section>

    <section v-if="isSuperadmin" class="card workshop-panel">
      <h2>{{ t('admin.strategy.workbenchNew') }}</h2>
      <form class="workshop-fields" @submit.prevent="saveVersion">
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchName') }}
          <input v-model="name" class="field" maxlength="80" required />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchType') }}
          <select v-model="mode" class="field" :aria-label="t('admin.strategy.workbenchType')" @change="settings = ''; cadence = 0; exitPolicy = ''">
            <option v-for="value in modes" :key="value" :value="value">{{ t(`admin.strategy.workbenchMode.${value}`) }}</option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchExitPolicy') }}
          <select v-model="exitPolicy" class="field" :aria-label="t('admin.strategy.workbenchExitPolicy')">
            <option value="">{{ t('admin.strategy.workbenchDefault') }}</option>
            <option value="chandelier">{{ t('admin.strategy.workbenchExit.chandelier') }}</option>
            <option value="managed">{{ t('admin.strategy.workbenchExit.managed') }}</option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchSchedule') }}
          <select v-model.number="cadence" class="field" :aria-label="t('admin.strategy.workbenchSchedule')">
            <option :value="0">{{ t('admin.strategy.workbenchDefault') }}</option>
            <option v-for="minutes in [15, 30, 60, 120, 240]" :key="minutes" :value="minutes">
              {{ t('admin.strategy.workbenchCadence', undefined, { minutes }) }}
            </option>
          </select>
        </label>
        <label class="workshop-field workshop-wide">
          {{ t(mode === 'llm' ? 'admin.strategy.workbenchPrompt' : 'admin.strategy.workbenchRules') }}
          <textarea v-model="settings" class="field mono" rows="3"
            :placeholder="mode === 'llm' ? undefined : '{&quot;long&quot;:[{&quot;feature&quot;:&quot;ema21_4h&quot;,&quot;op&quot;:&quot;&gt;&quot;,&quot;value&quot;:&quot;ema55_4h&quot;}]}'" />
        </label>
        <label v-if="usesBuiltInRules" class="workshop-wide">
          <input v-model="trendGuard" type="checkbox" />
          {{ t('admin.strategy.workbenchTrendGuard') }}
        </label>
        <div class="workshop-actions workshop-wide">
          <button type="submit" class="btn btn-primary" :disabled="busy || !name.trim()">
            {{ t('admin.strategy.workbenchSave') }}
          </button>
        </div>
      </form>
    </section>

    <section class="card workshop-panel">
      <h2>{{ t('admin.strategy.workbenchBacktest') }}</h2>
      <form v-if="isSuperadmin" class="workshop-fields" @submit.prevent="startReplay">
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchCompare') }}
          <select v-model="compare" class="field" :aria-label="t('admin.strategy.workbenchCompare')">
            <option value="">{{ t('admin.strategy.workbenchSingle') }}</option>
            <option v-for="version in comparisons" :key="version.id" :value="version.id">
              {{ version.name }} · {{ version.id.slice(0, 8) }}
            </option>
          </select>
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchSymbols') }}
          <input v-model="symbols" class="field mono" placeholder="BTC, ETH" />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchStart') }}
          <input v-model="start" class="field" type="date" required />
        </label>
        <label class="workshop-field">
          {{ t('admin.strategy.workbenchEnd') }}
          <input v-model="end" class="field" type="date" required />
        </label>
        <div class="workshop-actions workshop-wide">
          <button type="submit" class="btn btn-primary" :disabled="busy || !chosen || compare === selected || start >= end">
            {{ t('admin.strategy.workbenchRun') }}
          </button>
        </div>
      </form>
      <div class="workshop-actions">
        <button v-for="run in state?.replays || []" :key="run.id" type="button" class="btn btn-ghost"
          :disabled="busy" @click="perform(() => inspect(run.id))">
          {{ run.request.start }} · {{ run.id.slice(0, 6) }} · {{ t(`admin.strategy.workbenchStatus.${run.status}`) }}
        </button>
      </div>
      <p v-if="job" role="status">
        {{ t(`admin.strategy.workbenchStatus.${job.status}`) }} · {{ job.id.slice(0, 8) }}
        <span v-if="job.status === 'running'"> · {{ t('admin.strategy.workbenchSteps', undefined, { count: job.steps }) }}</span>
      </p>
      <p v-if="job?.error" role="alert">{{ job.error }}</p>
      <template v-if="job?.report">
        <p>{{ job.report.symbols.join(', ') }}</p>
        <div class="workshop-table">
          <table class="data-table" :aria-label="t('admin.strategy.workbenchBacktest')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.workbenchVersion') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchNet') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchDrawdown') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchTrades') }}</th>
                <th scope="col">{{ t('admin.strategy.workbenchFees') }}</th>
                <th v-if="showsGuardCount" scope="col">
                  {{ t('admin.strategy.workbenchGuardBlocked') }}
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="arm in job.report.arms" :key="arm.version_id">
                <th scope="row">{{ arm.name }}<span v-if="arm.model"> · {{ arm.model }}</span></th>
                <td>{{ arm.metrics.total_return_pct }}%</td>
                <td>{{ arm.metrics.max_drawdown_pct }}%</td>
                <td>{{ arm.metrics.total_trades }}</td>
                <td>{{ arm.metrics.fees_usdt }} USDT</td>
                <td v-if="showsGuardCount">
                  {{ arm.decisions.entry_guard_blocked ?? '—' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p>{{ t('admin.strategy.workbenchLimits') }}</p>
      </template>
    </section>
  </div>
</template>

<style scoped>
.workbench, .workshop-panel, .workshop-field {
  display: grid;
  gap: var(--ds-space-3);
}
.workshop-panel {
  padding: var(--ds-space-4);
}
.workshop-fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
  gap: var(--ds-space-4);
}
.workshop-wide {
  grid-column: 1 / -1;
}
.workshop-actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
}
.workshop-table {
  overflow-x: auto;
}
</style>
