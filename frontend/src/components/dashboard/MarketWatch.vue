<script setup lang="ts">
import { computed, ref } from 'vue';
import { ArrowDown, ArrowUp, ChartNoAxesCombined, ChevronsUpDown } from 'lucide-vue-next';
import { useDashboardStore } from '../../stores/dashboard';
import { useI18n } from '../../composables/useI18n';
import { dirClass, fmtPct, fmtPrice } from '../../utils/format';
import { symOf } from '../../utils/instId';
import CryptoLogo from './CryptoLogo.vue';

defineProps<{ symbol: string }>();
defineEmits<{ (event: 'pick', id: string): void }>();
const { t } = useI18n();
const store = useDashboardStore();
const order = ref<'default' | 'desc' | 'asc'>('default');
const rows = computed(() => {
  const items = store.factors.map(f => ({
    id: f.instId, symbol: symOf(f.instId), price: f.price,
    change: f.chg24h == null || !Number.isFinite(Number(f.chg24h)) ? null : Number(f.chg24h),
  }));
  if (order.value === 'default') return items;
  return items.sort((a, b) => {
    if (a.change === null) return b.change === null ? 0 : 1;
    if (b.change === null) return -1;
    return order.value === 'desc' ? b.change - a.change : a.change - b.change;
  });
});
</script>

<template>
  <section v-if="rows.length" class="dsh-card">
    <header class="flex items-center justify-between gap-2 px-4 pt-4 pb-3">
      <h2 class="flex items-center gap-2 text-sm font-semibold">
        <ChartNoAxesCombined :size="17" class="text-[var(--brand)]" aria-hidden="true" />
        {{ t('nav.workspace.markets') }}
      </h2>
      <span class="text-[var(--ink-3)] font-mono text-3xs">USDT</span>
    </header>
    <div class="quotes text-[var(--ink-3)] text-3xs pb-2">
      <span>{{ t('nav.workspace.asset') }}</span>
      <span>{{ t('dash.matrix.matrix.col.price') }}</span>
      <button type="button" class="inline-flex items-center gap-1 justify-end cursor-pointer hover:text-[var(--ink-strong)]"
        :aria-label="t('nav.workspace.sortChange')"
        @click="order = order === 'default' ? 'desc' : order === 'desc' ? 'asc' : 'default'">
        24h <component :is="order === 'default' ? ChevronsUpDown : order === 'desc' ? ArrowDown : ArrowUp" :size="13" aria-hidden="true" />
      </button>
    </div>
    <div class="scroll-area overflow-y-auto max-h-72">
      <button v-for="item in rows" :key="item.id" type="button" class="quotes quote"
        :aria-pressed="item.symbol === symbol" @click="$emit('pick', item.id)">
        <span class="inline-flex items-center gap-2 min-w-0">
          <CryptoLogo :symbol="item.symbol" :size="22" />
          <strong class="truncate" :title="item.symbol">{{ item.symbol }}</strong>
        </span>
        <span class="num font-mono">{{ fmtPrice(item.price) }}</span>
        <span class="quote-change num" :class="dirClass(item.change)">{{ fmtPct(item.change) }}</span>
      </button>
    </div>
  </section>
</template>

<style scoped>
.quotes {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto 76px;
  align-items: center;
  gap: var(--ds-space-2);
  padding-inline: 16px;
  text-align: right;
}
.quotes > :first-child { text-align: left; }
.quote {
  width: 100%;
  min-height: 44px;
  transition: background-color var(--dur-fast) var(--ease-out), box-shadow var(--dur-fast) var(--ease-out);
  border-top: 1px solid var(--ds-color-border-subtle);
  cursor: pointer;
}
.quote-change {
  padding-block: var(--sp-2);
  border-radius: var(--r-ctl);
  text-align: center;
  font-weight: 600;
}
.quote-change.up { background: var(--up-bg); }
.quote-change.down { background: var(--down-bg); }
.quote:hover { background: var(--ds-color-bg-hover); }
.quote[aria-pressed="true"] {
  background: var(--ds-color-bg-selected);
  box-shadow: inset 2px 0 var(--ink-2);
}
</style>
