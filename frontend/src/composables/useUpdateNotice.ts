import { ref, onMounted } from 'vue';
import { useApi } from './useApi';

export interface UpdateNoticeStatus {
  edition: string;
  current_version: string;
  latest_version: string | null;
  check_ok: boolean;
  update_available: boolean;
  checked_at: number | null;
  last_success_at: number | null;
}

const updateAvailable = ref(false);
const latestVersion = ref('');
let nextCheck = 0;
let loading = false;

export function setUpdateNotice(status: UpdateNoticeStatus) {
  latestVersion.value = status.latest_version || '';
  updateAvailable.value = Boolean(status.check_ok && status.update_available && latestVersion.value);
  nextCheck = Date.now() + (status.check_ok ? 300_000 : 30_000);
}

export function useUpdateNotice() {
  const { api } = useApi();

  onMounted(async () => {
    if (loading || Date.now() < nextCheck) return;
    try {
      loading = true;
      setUpdateNotice(await api<UpdateNoticeStatus>('/api/v1/system/update-status'));
    } catch {
      updateAvailable.value = false;
      nextCheck = Date.now() + 30_000;
    } finally {
      loading = false;
    }
  });

  return { updateAvailable, latestVersion };
}
