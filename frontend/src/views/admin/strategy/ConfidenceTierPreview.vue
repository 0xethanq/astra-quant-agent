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

const { isEn } = useI18n();
const labels = {
  low: ['试探', 'Probe'],
  mid: ['常规', 'Standard'],
  high: ['主攻', 'High'],
};
</script>

<template>
  <section v-if="tiers.length" class="tier-preview" :aria-label="isEn ? 'Confidence tiers' : '置信度分档'">
    <p class="tier-heading">{{ isEn ? 'Confidence tiers' : '置信度分档' }}</p>
    <ul class="tier-list">
      <li v-for="tier in tiers" :key="tier.tier">
        <strong>{{ labels[tier.tier][isEn ? 1 : 0] }}</strong>
        <span>{{ tier.confidence_range[0] }}% ≤ {{ isEn ? 'score' : '分数' }} {{ tier.tier === 'high' ? '≤' : '<' }} {{ tier.confidence_range[1] }}%</span>
        <span>{{ [...new Set(tier.leverage_range)].join('–') }}× · {{ Number(tier.risk_scale_r.toFixed(3)) }}R</span>
        <span v-if="tier.max_hold_hours">
          {{ tier.max_hold_hours }}h · {{ isEn ? 'Range' : '震荡' }} {{ tier.chop_hold_hours }}h
        </span>
        <span v-else>{{ isEn ? 'Time stop off' : '超时退出已关闭' }}</span>
        <code>{{ tier.execution_bias }}</code>
      </li>
    </ul>
    <p class="tier-note">
      {{ isEn ? 'Instrument and portfolio limits may reduce leverage and risk. Hours are evaluated only when a position stalls.' : '实际杠杆与风险受标的和组合上限约束。持仓无推进时才检查超时。' }}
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
