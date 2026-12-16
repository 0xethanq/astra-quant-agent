<script setup lang="ts">
import { nextTick, ref } from 'vue';
import { useRoute } from 'vue-router';
import { Link2 } from 'lucide-vue-next';
import { useToast } from '../../composables/useToast';
import { useI18n } from '../../composables/useI18n';

const props = defineProps<{ path?: string; query?: Record<string, string>; anchor?: string }>();
const route = useRoute();
const toast = useToast();
const { t } = useI18n();
const fallback = ref('');
const field = ref<HTMLInputElement>();

async function share() {
  const url = new URL(props.path || route.path, window.location.origin);
  for (const [key, value] of Object.entries(props.query || {})) {
    if (value) url.searchParams.set(key, value);
  }
  url.hash = props.anchor || '';
  try {
    await navigator.clipboard.writeText(url.href);
    fallback.value = '';
    toast.ok(t('dash.firstRun.public.copied'));
  } catch {
    fallback.value = url.href;
    await nextTick();
    field.value?.focus();
    field.value?.select();
    toast.info(t('dash.firstRun.public.manual'));
  }
}
</script>

<template>
  <div class="flex flex-wrap items-center gap-2">
    <button type="button" class="btn btn-quiet btn-sm" @click="share">
      <Link2 :size="14" aria-hidden="true" />{{ t('dash.firstRun.public.share') }}
    </button>
    <input v-if="fallback" ref="field" class="w-full min-w-0" readonly :value="fallback"
      :aria-label="t('dash.firstRun.public.share')" @focus="field?.select()" />
  </div>
</template>
