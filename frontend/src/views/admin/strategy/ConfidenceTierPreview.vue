<script setup lang="ts">
import { useI18n } from '../../../composables/useI18n';

defineProps<{
  tiers: {
    tier: 'low' | 'mid' | 'high';
    confidence_range: [number, number];
    leverage_range: [number, number];
    risk_scale_r: number;
    max_hold_hours: number;
    chop_hold_hours: number;
    execution_bias: string;
  }[];
}>();

const { t } = useI18n();
const labelKeys = {
  low: 'admin.strategy.tierLow',
  mid: 'admin.strategy.tierMid',
  high: 'admin.strategy.tierHigh',
} as const;
</script>

<template>
  <section v-if="tiers.length" class="tier-preview" :aria-label="t('admin.strategy.tierHeading')">
    <p class="tier-heading">{{ t('admin.strategy.tierHeading') }}</p>
    <ul class="tier-list">
      <li v-for="tier in tiers" :key="tier.tier">
        <strong>{{ t(labelKeys[tier.tier]) }}</strong>
        <span>{{ tier.confidence_range[0] }}% ≤ {{ t('admin.strategy.tierScore') }} {{ tier.tier === 'high' ? '≤' : '<' }} {{ tier.confidence_range[1] }}%</span>
        <span>{{ [...new Set(tier.leverage_range)].join('–') }}× · {{ Number(tier.risk_scale_r.toFixed(3)) }}R</span>
        <span v-if="tier.max_hold_hours">
          {{ tier.max_hold_hours }}h · {{ t('admin.strategy.tierRange') }} {{ tier.chop_hold_hours }}h
        </span>
        <span v-else>{{ t('admin.strategy.tierTimeStopOff') }}</span>
        <code>{{ tier.execution_bias }}</code>
      </li>
    </ul>
    <p class="tier-note">
      {{ t('admin.strategy.tierNote') }}
    </p>
  </section>
</template>

<style scoped>
.tier-preview { margin-block: 12px; }
.tier-heading { margin: 0 0 8px; font-weight: 600; }
.tier-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(132px, 1fr)); gap: 8px; padding: 0; margin: 0; list-style: none; }
.tier-list li { display: grid; gap: 4px; padding: 8px; border: 1px solid currentColor; border-radius: var(--r-ctl); }
.tier-list span, .tier-list code, .tier-note { font-size: 0.78rem; }
.tier-note { margin: 6px 0 0; opacity: 0.8; }
</style>
