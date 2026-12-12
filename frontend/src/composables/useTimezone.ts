/** Reactive viewer & server-business timezone composable wrapping format.ts. */
import { computed, ref } from 'vue';
import {
  COMMON_TIMEZONES,
  getDisplayTimeZoneMode,
  getServerBusinessTimeZone,
  getSystemTimeZone,
  getTzBadgeLabel,
  getTzOffsetLabel,
  resolveActiveTimeZone,
  setDisplayTimeZone,
  subscribeDisplayTimeZone,
  type TimeZoneMode,
} from '../utils/format';

const tzMode = ref<TimeZoneMode>(getDisplayTimeZoneMode());
const serverBusinessTz = ref<string>(getServerBusinessTimeZone());
const activeTz = ref<string>(resolveActiveTimeZone());

function syncFromStore() {
  tzMode.value = getDisplayTimeZoneMode();
  serverBusinessTz.value = getServerBusinessTimeZone();
  activeTz.value = resolveActiveTimeZone();
}

subscribeDisplayTimeZone(syncFromStore);

export function useTimezone() {
  const tzOffset = computed(() => getTzOffsetLabel(new Date(), activeTz.value));
  const tzBadge = computed(() => getTzBadgeLabel(new Date(), activeTz.value));
  const localSystemTz = computed(() => getSystemTimeZone());

  function setTzMode(mode: TimeZoneMode) {
    setDisplayTimeZone(mode);
    syncFromStore();
  }

  return {
    tzMode,
    activeTz,
    serverBusinessTz,
    localSystemTz,
    tzOffset,
    tzBadge,
    setTzMode,
    COMMON_TIMEZONES,
  };
}
