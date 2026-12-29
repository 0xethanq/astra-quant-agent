<script setup lang="ts">
import { useI18n } from '../../../composables/useI18n';
import type { PlaybookScorecardRow, SuitePolicy } from './workbenchLogic';

const suite = defineModel<SuitePolicy>({ required: true });
defineProps<{ playbooks: PlaybookScorecardRow[]; ai: boolean }>();
const { t } = useI18n();
const features = ['adx_4h', 'vol_ratio_4h', 'rsi_4h', 'atr_4h_pct', 'ema_spread_4h_pct',
  'ret_3d_pct', 'ret_14d_pct', 'btc_ret_14d_pct', 'bb_width_4h_pct', 'close_4h',
  'ema21_4h', 'ema55_4h', 'donchian_high_60_4h', 'donchian_low_60_4h'];
const sides = ['long', 'short'] as const;
</script>

<template>
  <details class="suite">
    <summary>{{ t('admin.strategy.suiteSettings') }}</summary>
    <p>{{ t('admin.strategy.suiteHint') }}</p>
    <div class="fields">
      <label>{{ t('admin.strategy.suiteRouting') }}
        <select :aria-label="t('admin.strategy.suiteRouting')" v-model="suite.routing" class="field">
          <option value="auto">{{ t('admin.strategy.suiteAuto') }}</option>
          <option value="maker_only">{{ t('admin.strategy.suiteMaker') }}</option>
        </select>
      </label>
      <label>{{ t('admin.strategy.suiteSpread') }}
        <input v-model.number="suite.max_spread_bps" class="field" type="number" inputmode="decimal" min="1" max="500" />
      </label>
      <label>{{ t('admin.strategy.suiteDrift') }}
        <input v-model.number="suite.max_drift_bps" class="field" type="number" inputmode="decimal" min="1" max="500" />
      </label>
      <label>{{ t('admin.strategy.suiteScore') }}
        <input v-model.number="suite.min_score" class="field" type="number" inputmode="decimal" min="1" max="100" required />
      </label>
    </div>
    <label v-if="ai">{{ t('admin.strategy.suitePosition') }}
      <textarea v-model="suite.position_instruction" class="field" maxlength="600" rows="2" />
    </label>
    <div v-for="side in sides" :key="side">
      <button class="btn btn-sm btn-ghost" type="button" :disabled="suite[side].length >= 12"
        @click="suite[side].push({ feature: 'adx_4h', op: '>=', value: 20, weight: 1 })">
        {{ t(side === 'long' ? 'admin.strategy.suiteLong' : 'admin.strategy.suiteShort') }}
      </button>
      <div v-for="(row, index) in suite[side]" :key="index" class="fields condition">
        <label>{{ t('admin.strategy.suiteFeature') }}
          <select :aria-label="t('admin.strategy.suiteFeature')" v-model="row.feature" class="field"><option v-for="f in features" :key="f">{{ f }}</option></select>
        </label>
        <label>{{ t('admin.strategy.suiteOperator') }}
          <select :aria-label="t('admin.strategy.suiteOperator')" v-model="row.op" class="field"><option v-for="op in ['>=','>','<=','<']" :key="op">{{ op }}</option></select>
        </label>
        <label>{{ t('admin.strategy.suiteThreshold') }}<input v-model.number="row.value" class="field" type="number" inputmode="decimal" step="any" required /></label>
        <label>{{ t('admin.strategy.suiteWeight') }}<input v-model.number="row.weight" class="field" type="number" inputmode="decimal" min="1" max="100" required /></label>
        <button class="btn btn-sm btn-ghost" type="button" :aria-label="t('admin.strategy.suiteRemove')" @click="suite[side].splice(index, 1)">×</button>
      </div>
    </div>
    <details v-if="playbooks.length">
      <summary>{{ t('admin.strategy.suiteWeights') }}</summary>
      <div class="fields">
        <label v-for="pb in playbooks" :key="pb.playbook">
          {{ pb.label }} · {{ pb.state }}
          <input v-model.number="suite.weights[pb.playbook]" class="field" type="number" inputmode="decimal" min="0" max="1.5" step="0.01" :placeholder="String(pb.configured_weight)" />
        </label>
      </div>
    </details>
  </details>
</template>

<style scoped>
.suite { grid-column: 1 / -1; min-width: 0; }
summary { cursor: pointer; font-weight: 600; padding: 8px 0; }
p { opacity: .75; margin: 0 0 12px; }
.fields { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,175px),1fr)); gap: 12px; margin-bottom: 12px; }
label { display: grid; gap: 4px; min-width: 0; font-size: var(--text-xs); }
.field { width: 100%; min-width: 0; }
.condition { grid-template-columns: 2fr 1fr 1fr 1fr auto; align-items: end; }
@media(max-width:640px) { .condition { grid-template-columns: 1fr 1fr; } }
</style>
