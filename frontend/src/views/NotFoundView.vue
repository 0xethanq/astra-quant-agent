<script setup lang="ts">
/** 404 兜底页（独立无侧栏布局，避免未鉴权时误触发 AdminLayout 跳转；noindex 不收录） */
import { computed, onMounted } from 'vue';
import { useRoute } from 'vue-router';
import { Compass } from 'lucide-vue-next';
import { useI18n } from '../composables/useI18n';

const route = useRoute();
const { t } = useI18n();

/** 只展示路径本身，不把 query/hash 也糊上去（避免超长串撑破卡片） */
const shownPath = computed(() => route.path);

onMounted(() => {
  let tag = document.querySelector<HTMLMetaElement>('meta[name="robots"]');
  if (!tag) {
    tag = document.createElement('meta');
    tag.name = 'robots';
    document.head.appendChild(tag);
  }
  tag.content = 'noindex, follow';
});
</script>

<template>
  <main class="nf-wrap">
    <div class="nf-card">
      <div class="state-block nf-state">
        <span class="nf-code mono" aria-hidden="true">404</span>
        <span class="state-icon">
          <Compass :size="18" />
        </span>
        <h1 class="state-title">{{ t('common.notFound.title') }}</h1>
        <p class="state-desc">
          {{ t('common.notFound.desc', undefined, { path: shownPath }) }}
        </p>
        <div class="state-action nf-actions">
          <RouterLink class="btn btn-primary" to="/">
            {{ t('common.notFound.home') }}
          </RouterLink>
          <RouterLink class="btn btn-quiet" to="/docs">
            {{ t('common.notFound.docs') }}
          </RouterLink>
        </div>
      </div>
    </div>
  </main>
</template>

<style scoped>
.nf-wrap {
  min-height: 100dvh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--ds-space-4);
  background-color: var(--ds-color-bg-page);
}

.nf-card {
  width: 100%;
  max-width: 460px;
}

.nf-code {
  color: var(--ink-3);
  letter-spacing: .12em;
}
.nf-state .state-title { font-size: var(--text-xl); }
.nf-state .state-desc { overflow-wrap: anywhere; }
.nf-state {
  gap: var(--ds-space-3);
}

.nf-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: var(--ds-space-2);
}
</style>
