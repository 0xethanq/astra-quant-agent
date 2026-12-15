<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import { useTheme } from './composables/useTheme'
import { useI18n } from './composables/useI18n'
import { syncAnalyticsForRoute } from './utils/analytics'
import { loadEdition } from './config/edition'
import ToastHost from './components/base/ToastHost.vue'
import ConfirmHost from './components/base/ConfirmHost.vue'
import PeekDrawer from './components/dashboard/PeekDrawer.vue'
import ErrorBoundary from './components/base/ErrorBoundary.vue'
import router from './router'

const { initTheme } = useTheme()
const { initLocale } = useI18n()

function onEditionChanged() {
  syncAnalyticsForRoute(router.currentRoute.value.path)
}

onMounted(() => {
  initTheme()
  initLocale()
  window.addEventListener('astra:edition-changed', onEditionChanged)
  void loadEdition()
})

onBeforeUnmount(() => {
  window.removeEventListener('astra:edition-changed', onEditionChanged)
})
</script>

<template>
  <ErrorBoundary>
    <router-view />
  </ErrorBoundary>
  <ToastHost />
  <ConfirmHost />
  <PeekDrawer />
</template>
