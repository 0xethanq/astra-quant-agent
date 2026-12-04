<script setup lang="ts">
/**
 * 跳过导航直达正文链接（WCAG 2.4.1）。
 * 使用 @click.prevent 手动聚焦目标而非原生锚点，避免触发 createWebHistory 路由跳转。
 */
import { useI18n } from '../../composables/useI18n';

const props = withDefaults(defineProps<{ target?: string }>(), { target: 'main-content' });

const { t } = useI18n();

function skip() {
  const el = document.getElementById(props.target);
  if (!el) return;
  el.focus({ preventScroll: true });
  el.scrollIntoView({ block: 'start' });
}
</script>

<template>
  <a class="skip-link" :href="`#${target}`" @click.prevent="skip">
    {{ t('common.skipToContent') }}
  </a>
</template>
