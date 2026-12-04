<script setup lang="ts">
/** 骨架屏加载状态的无障碍读屏播报（使用 .sr-only 脱离文档流；DataGate 页面自带播报时勿重复挂载） */
import { useI18n } from '../../composables/useI18n';

const { t } = useI18n();
</script>

<template>
  <span class="sr-only" role="status">{{ t('common.loading') }}</span>
</template>
