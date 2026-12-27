<script setup lang="ts">
import { defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useTheme } from './composables/useTheme'
import { useI18n } from './composables/useI18n'
import { useUi } from './composables/useUi'
import { syncAnalyticsForRoute } from './utils/analytics'
import { loadEdition } from './config/edition'
import ToastHost from './components/base/ToastHost.vue'
import ConfirmHost from './components/base/ConfirmHost.vue'
import ErrorBoundary from './components/base/ErrorBoundary.vue'
import router from './router'

const PeekDrawer = defineAsyncComponent(() => import('./components/dashboard/PeekDrawer.vue'))

const { initTheme } = useTheme()
const { initLocale } = useI18n()
const { peekOpen } = useUi()
const peekMounted = ref(false)

watch(peekOpen, (open) => {
  if (open) peekMounted.value = true
}, { immediate: true })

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
  <PeekDrawer v-if="peekMounted" />
</template>
