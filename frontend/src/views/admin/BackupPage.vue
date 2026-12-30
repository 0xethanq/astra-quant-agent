<script setup lang="ts">
/** 数据灾备与系统运维宿主页（含备份归档及策略快照/系统配置/版本更新嵌入式页签） */
import { fmtDateTime } from '../../utils/format';
import { useToast } from '../../composables/useToast'
import { useConfirm } from '../../composables/useConfirm'
import { useInsights } from './insights/useInsights'
const { call: drillApi, error: drillError, loading: drilling, label } = useInsights()
const drillResult = ref<any>()
async function rehearse(name: string) {
  drillResult.value = null
  const result = await drillApi('drill', {name})
  if (result) drillResult.value = {name,...result}
}
const toast = useToast()
const { ask } = useConfirm()
import { ref, computed, defineAsyncComponent, watch } from 'vue'
import PageHeader from '../../components/admin/PageHeader.vue'
import BaseTabs from '../../components/base/BaseTabs.vue'
const RiskIncidents = defineAsyncComponent(() => import('./RiskIncidents.vue'))
const HealthCenter = defineAsyncComponent(() => import('./HealthCenter.vue'))
const FaultDrillPanel = defineAsyncComponent(() => import('./FaultDrillPanel.vue'))
const PolicySnapshotPage = defineAsyncComponent(() => import('./PolicySnapshotPage.vue'))
const AboutPage = defineAsyncComponent(() => import('./AboutPage.vue'))
const AdminSysPage = defineAsyncComponent(() => import('./AdminSysPage.vue'))

import BaseSwitch from '../../components/base/BaseSwitch.vue'
import BaseEmpty from '../../components/base/BaseEmpty.vue'
import { useI18n } from '../../composables/useI18n'
import { useTimezone } from '../../composables/useTimezone'
import { useRoute, useRouter } from 'vue-router'
const { t } = useI18n()
const { activeTz } = useTimezone()

type BkTab = 'incidents' | 'health' | 'backup' | 'policy' | 'adminsys' | 'version';
const SYSTEM_TAB_PATHS: Record<BkTab, string> = {
  backup: '/admin/system',
  health: '/admin/system/health',
  incidents: '/admin/system/incidents',
  policy: '/admin/system/policy',
  adminsys: '/admin/system/accounts',
  version: '/admin/system/version',
};
function resolveBkTab(raw: unknown): BkTab {
  const v = Array.isArray(raw) ? raw[0] : raw;
  const s = String(v || '').toLowerCase();
  if (s === 'incidents') return 'incidents';
  if (s === 'health') return 'health';
  if (s === 'policy') return 'policy';
  if (s === 'adminsys' || s === 'accounts') return 'adminsys';
  if (s === 'version' || s === 'about') return 'version';
  return 'backup';
}
const route = useRoute();
const router = useRouter();
const activeTab = ref<BkTab>(resolveBkTab(route.meta?.tab ?? route.query.tab));
function stripTabQuery() {
  const query = { ...route.query };
  delete query.tab;
  return query;
}
watch(
  [() => route.meta?.tab, () => route.query.tab],
  ([metaTab, queryTab]) => {
    if (queryTab !== undefined) {
      const next = resolveBkTab(queryTab);
      activeTab.value = next;
      void router.replace({ path: SYSTEM_TAB_PATHS[next], query: stripTabQuery() });
      return;
    }
    activeTab.value = resolveBkTab(metaTab);
  },
  { immediate: true },
);
watch(activeTab, (next) => {
  const targetPath = SYSTEM_TAB_PATHS[next];
  if (route.path !== targetPath || route.query.tab !== undefined) {
    void router.replace({ path: targetPath, query: stripTabQuery() });
  }
});
const tabs = computed(() => [
  { key: 'backup', label: t('admin.backup.tabBackup') },
  { key: 'health', label: t('admin.health.title') },
  { key: 'incidents', label: t('admin.incidents.title') },
  { key: 'policy', label: t('admin.policySnapshot.title') },
  { key: 'adminsys', label: t('admin.adminsys.title') },
  { key: 'version', label: t('admin.about.title') },
]);
import { useApi } from '../../composables/useApi'
import { useAuthStore } from '../../stores/auth'
import { HardDrive, RefreshCw, PlugZap, Save, PlayCircle, Archive, Download,
  Upload, RotateCcw, AlertTriangle, Loader2, MapPin, Clock, CalendarClock, History, Trash2 } from 'lucide-vue-next'
import BaseLoadingAnnounce from '../../components/base/BaseLoadingAnnounce.vue';

const { api } = useApi()
const auth = useAuthStore()

const loading = ref(true)
const loadError = ref('')
const busy = ref<'test' | 'save' | 'run' | 'restore' | 'upload' | 'delete' | ''>('')
const downloadingArchive = ref<string>('')

const simple = ref<any>(null)

/** 灾备执行时间：按 started_at/finished_at/created_at 顺序取，格式统一 */
function fmtBackupTime(latest: any): string {
  const raw = latest?.finished_at || latest?.started_at || latest?.created_at || latest?.time
  if (!raw) return '--'
  return fmtDateTime(raw, activeTz.value)
}
/** 最近一次备份的状态文案（查表本地化，未登记枚举原样回退） */
function statusLabelOf(s?: string): string {
  if (!s) return t('admin.backup.statusSuccess')
  const key = `admin.backup.status${s.charAt(0).toUpperCase()}${s.slice(1)}`
  return t(key, s)
}
const targetTypes = ref<any[]>([])
const status = ref<any>(null)
const uploadFileInput = ref<HTMLInputElement | null>(null)

const enabled = ref(false)
const scheduleTime = ref('02:00')
const destination = ref('local')
const retention = ref(3)
const endpoint = ref('')
const bucket = ref('')
const credentials = ref<Record<string, string>>({})

const remoteDest = computed(() => ['s3', 'oss', 'webdav', 'baidu_oauth'].includes(destination.value))
const needsBucket = computed(() => destination.value === 's3' || destination.value === 'oss')
const credentialFields = computed(() => {
  if (['s3', 'oss'].includes(destination.value)) return ['access_key_id', 'secret_access_key']
  if (['webdav', 'aliyundrive', 'quark'].includes(destination.value)) return ['username', 'password']
  if (destination.value === 'baidu_oauth') return ['app_key', 'app_secret', 'refresh_token']
  return []
})

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const [s, t, st] = await Promise.all([
      api('/api/v1/admin/backups/simple'),
      api('/api/v1/admin/backup-target-types'),
      api('/api/v1/admin/backups'),
    ])
    simple.value = s
    targetTypes.value = t.target_types || []
    status.value = st
    enabled.value = s.enabled
    destination.value = s.destination
    scheduleTime.value = s.schedule_time || '02:00'
    retention.value = s.retention || 3
    endpoint.value = s.target?.endpoint || ''
    bucket.value = s.target?.bucket || ''
  } catch (e: any) {
    loadError.value = e.message
    toast.err(t('admin.backup.loadFailed', undefined, { msg: e.message }))
  } finally {
    loading.value = false
  }
}

function payload() {
  return {
    enabled: enabled.value,
    schedule_time: scheduleTime.value,
    destination: destination.value,
    retention: Number(retention.value) || 3,
    endpoint: endpoint.value.trim(),
    bucket: bucket.value.trim(),
    credentials: credentials.value,
  }
}

async function testConnection() {
  busy.value = 'test'
  try {
    const res = await api('/api/v1/admin/backups/simple/test', { method: 'POST', body: JSON.stringify(payload()) })
    toast.ok(`${res.detail}`)
  } catch (e: any) {
    toast.err(t('admin.backup.testFailed', undefined, { msg: e.message }))
  } finally {
    busy.value = ''
  }
}

async function save() {
  busy.value = 'save'
  try {
    await api('/api/v1/admin/backups/simple', { method: 'PUT', body: JSON.stringify(payload()) })
    toast.ok(t('admin.backup.configSaved', undefined, { time: scheduleTime.value }))
    await load()
  } catch (e: any) {
    toast.err(t('admin.backup.saveFailed', undefined, { msg: e.message }))
  } finally {
    busy.value = ''
  }
}

async function runNow() {
  const _ok = await ask({
    title: t('admin.backup.runNowTitle'),
    desc: t('admin.backup.runNowDesc'),
    danger: true,
    confirmPhrase: 'BACKUP ASTRA',
    okText: t('common.execute'),
  })
  if (!_ok) return
  busy.value = 'run'
  try {
    const res = await api('/api/v1/admin/backups/run', { method: 'POST', body: JSON.stringify({ confirmation: 'BACKUP ASTRA' }) })
    toast.ok(t('admin.backup.runOk', undefined, { n: (res.output || '').length }))
    await load()
  } catch (e: any) {
    toast.err(t('admin.backup.runFailed', undefined, { msg: e.message }))
  } finally {
    busy.value = ''
  }
}

async function downloadArchive(archiveName: string) {
  const clean = archiveName.split('/').pop() || archiveName
  downloadingArchive.value = clean
  toast.ok(t('admin.backup.connecting', undefined, { file: clean }))

  const token = auth.token || ''
  const directUrl = `/api/v1/admin/backups/download/${encodeURIComponent(clean)}`
  const ac = typeof AbortController !== 'undefined' ? new AbortController() : null
  const timer = ac ? setTimeout(() => ac.abort(), 120000) : null

  try {
    const resp = await fetch(directUrl, {
      signal: ac?.signal,
      headers: {
        ...(token ? { 'X-Astra-Session': token } : {})
      }
    })

    if (resp.status === 401 && auth.token) {
      auth.logout()
      throw new Error(t('common.sessionExpired'))
    }
    if (!resp.ok) {
      let errMsg = `HTTP ${resp.status}`
      try {
        const errJson = await resp.json()
        errMsg = errJson.detail || errMsg
      } catch {}
      throw new Error(errMsg)
    }

    const blob = await resp.blob()
    const blobUrl = window.URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = blobUrl
    a.download = clean
    document.body.appendChild(a)
    a.click()
    setTimeout(() => {
      a.remove()
      window.URL.revokeObjectURL(blobUrl)
    }, 2000)

    toast.ok(t('admin.backup.downloadTriggered', undefined, { file: clean }))
  } catch (e: any) {
    toast.err(t('admin.backup.downloadFailed', undefined, { msg: e.message }))
  } finally {
    if (timer) clearTimeout(timer)
    downloadingArchive.value = ''
  }
}

function triggerUpload() {
  if (uploadFileInput.value) {
    uploadFileInput.value.click()
  }
}

async function onFileSelected(e: Event) {
  const target = e.target as HTMLInputElement
  const file = target.files?.[0]
  if (!file) return
  busy.value = 'upload'
  const ac = typeof AbortController !== 'undefined' ? new AbortController() : null
  const timer = ac ? setTimeout(() => ac.abort(), 180000) : null
  try {
    const formData = new FormData()
    formData.append('file', file)
    const resp = await fetch('/api/v1/admin/backups/upload', {
      method: 'POST',
      signal: ac?.signal,
      headers: {
        ...(auth.token ? { 'X-Astra-Session': auth.token } : {})
      },
      body: formData
    })
    if (resp.status === 401 && auth.token) {
      auth.logout()
      throw new Error(t('common.sessionExpired'))
    }
    let res: any = {}
    try {
      res = await resp.json()
    } catch {
      res = {}
    }
    if (!resp.ok) {
      throw new Error(res.detail || t('admin.backup.uploadHttp', undefined, { status: resp.status }))
    }
    toast.ok(t('admin.backup.uploadOk', undefined, { file: file.name }))
    await load()
  } catch (err: any) {
    toast.err(t('admin.backup.uploadFailed', undefined, { msg: err.message }))
  } finally {
    if (timer) clearTimeout(timer)
    busy.value = ''
    if (target) target.value = ''
  }
}

async function restoreArchive(archiveName: string) {
  const clean = archiveName.split('/').pop() || archiveName
  const _ok = await ask({
    title: t('admin.backup.restoreConfirmTitle'),
    desc: t('admin.backup.restoreConfirmDesc', undefined, { file: clean }),
    danger: true,
    confirmPhrase: 'RESTORE ASTRA',
    okText: t('common.overwriteRestore'),
  })
  if (!_ok) return
  busy.value = 'restore'
  try {
    const res = await api('/api/v1/admin/backups/restore', {
      method: 'POST',
      body: JSON.stringify({
        archive_name: clean,
        confirmation: 'RESTORE ASTRA'
      })
    })
    toast.ok(t('admin.backup.restoreOk', undefined, { file: clean, n: res.restored_count }))
    await load()
  } catch (e: any) {
    toast.err(t('admin.backup.restoreFailed', undefined, { msg: e.message }))
  } finally {
    busy.value = ''
  }
}

async function deleteArchive(archiveName: string) {
  const clean = archiveName.split('/').pop() || archiveName
  const ok = await ask({
    title: t('admin.backup.deleteConfirmTitle'),
    desc: t('admin.backup.deleteConfirmDesc', undefined, { file: clean }),
    danger: true,
    okText: t('admin.backup.confirmDelete'),
  })
  if (!ok) return
  busy.value = 'delete'
  try {
    await api(`/api/v1/admin/backups/${encodeURIComponent(clean)}`, {
      method: 'DELETE',
    })
    toast.ok(t('admin.backup.deleteOk', undefined, { file: clean }))
    await load()
  } catch (e: any) {
    toast.err(t('admin.backup.deleteFailed', undefined, { msg: e.message }))
  } finally {
    busy.value = ''
  }
}

function fmtBytes(n: number) {
  if (!n) return '--'
  return n > 1048576 ? (n / 1048576).toFixed(1) + ' MB' : Math.round(n / 1024) + ' KB'
}
function fmtTime(ts: number) {
  return fmtDateTime(ts * 1000, activeTz.value)
}

const archives = computed<any[]>(() => (status.value?.local_archives || []).slice(0, 10))

/** 保存位置的展示名（旧版 select 里的 option 文案）
 *  存**完整键路径**并直接 `t(k)`，不使用拼接式键名（拼接键无法被 i18n 静态校验识别）。 */
const DEST_LABEL_KEY: Record<string, string> = {
  local: 'admin.backup.destLocal',
  s3: 'admin.backup.destS3',
  oss: 'admin.backup.destOss',
  webdav: 'admin.backup.destWebdav',
  baidu_oauth: 'admin.backup.destBaidu',
}
function destLabel(d: string): string {
  const k = DEST_LABEL_KEY[d]
  return k ? t(k) : d
}

/** 灾备状态带（4 项事实） */
const bandFacts = computed(() => {
  const s = simple.value
  if (!s) return []
  return [
    {
      icon: HardDrive,
      label: t('admin.backup.bandEnabled'),
      value: enabled.value ? t('admin.backup.enabledOn') : t('admin.backup.enabledOff'),
      foot: s.legacy_bypy ? t('admin.backup.legacyTag') : '',
      tone: enabled.value ? 'is-up' : 'is-off',
    },
    {
      icon: MapPin,
      label: t('admin.backup.bandLocation'),
      value: destLabel(destination.value),
      foot: s.configured ? t('admin.backup.targetConfigured') : t('admin.backup.targetNotConfigured'),
      tone: s.configured ? 'is-up' : 'is-warn',
    },
    {
      icon: CalendarClock,
      label: t('admin.backup.bandSchedule'),
      value: scheduleTime.value || '--',
      foot: `${t('admin.backup.secRetention')} ${retention.value}${destination.value === 'local' ? t('admin.backup.retentionLocal') : ''}`,
      tone: '',
    },
    {
      icon: History,
      label: t('admin.backup.bandLatest'),
      value: s.latest ? fmtBackupTime(s.latest) : t('admin.backup.noLatest'),
      foot: s.latest?.status || '',
      tone: s.latest?.status === 'failed' ? 'is-down' : (s.latest ? 'is-up' : 'is-off'),
    },
  ]
})

watch(activeTab, tab => {
  if (tab === 'backup' && !simple.value) void load()
}, { immediate: true })
</script>

<template>
  <div class="bk">
    <PageHeader :title="t('nav.admin.system')">
      <template v-if="activeTab === 'backup'" #actions>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="loading" @click="load">
          <Loader2 v-if="loading && simple" :size="14" class="animate-spin shrink-0" />
          <RefreshCw v-else :size="14" />
          <span>{{ t('common.refresh') }}</span>
        </button>
      </template>
    </PageHeader>

    <BaseTabs v-model="activeTab" :items="tabs" :label="t('admin.backup.tabsLabel')" baseId="bk" />

    <div v-if="activeTab === 'backup'" id="bk-panel-backup" role="tabpanel" aria-labelledby="bk-tab-backup" tabindex="0" class="bk-panel">

    <div v-if="loadError && !simple" role="alert" class="state-block is-error">
      <span class="state-icon"><AlertTriangle :size="17" /></span>
      <p class="state-title">{{ t('common.loadFailed') }}</p>
      <p class="state-desc">{{ loadError }}</p>
      <button type="button" class="btn btn-ghost btn-sm mt-1" :disabled="loading" @click="load">
        <Loader2 v-if="loading" :size="14" class="animate-spin shrink-0" />
        <RefreshCw v-else :size="14" />
        <span>{{ t('common.retry') }}</span>
      </button>
    </div>

    <template v-else>
      <!-- ══ 灾备状态带 ══ -->
      <section class="card band">
        <template v-if="loading && !simple">
          <BaseLoadingAnnounce />
          <div v-for="i in 4" :key="i" class="fact">
            <div class="skeleton skeleton-text" style="width: 48%" />
            <div class="skeleton skeleton-text skeleton-value" style="width: 62%" />
            <div class="skeleton skeleton-text" style="width: 36%" />
          </div>
        </template>
        <template v-else>
          <div v-for="f in bandFacts" :key="f.label" class="fact">
            <span class="fact-label"><component :is="f.icon" :size="12" />{{ f.label }}</span>
            <span class="fact-value" :class="f.tone">{{ f.value }}</span>
            <span class="fact-foot truncate" :title="f.foot">{{ f.foot }}</span>
          </div>
        </template>
      </section>

      <template v-if="simple">
        <!-- ══ 灾备配置 ══ -->
        <section class="card">
          <header class="card-head">
            <div>
              <h2 class="card-title"><HardDrive :size="14" />{{ t('admin.backup.configTitle') }}</h2>
              <p class="card-sub">{{ t('admin.backup.autoBackup') }}</p>
            </div>
            <div class="bk-switch">
              <span class="bk-switch-text" :class="enabled ? 'is-on' : ''">
                {{ enabled ? t('admin.backup.enabledOn') : t('admin.backup.enabledOff') }}
              </span>
              <BaseSwitch v-model="enabled" :disabled="!auth.isSuperadmin" :label="t('admin.backup.configTitle')" />
            </div>
          </header>

          <div v-if="simple.legacy_bypy" class="bk-legacy">
            <AlertTriangle :size="13" />
            <span>{{ simple.migration_note }}</span>
          </div>

          <div class="bk-fields">
            <label class="field-stack">
              <span class="form-label">{{ t('admin.backup.secContent') }}</span>
              <select disabled class="field bk-readonly" :aria-label="t('admin.backup.secContent')">
                <option>{{ t('admin.backup.scopeValue') }}</option>
              </select>
            </label>

            <label class="field-stack">
              <span class="form-label">{{ t('admin.backup.secLocation') }}</span>
              <select v-model="destination" :disabled="!auth.isSuperadmin" class="field" :aria-label="t('admin.backup.secLocation')">
                <optgroup :label="t('admin.backup.destGroupGlobal')">
                  <option value="local">{{ t('admin.backup.destLocal') }}</option>
                  <option value="s3">{{ t('admin.backup.destS3') }}</option>
                  <option value="webdav">{{ t('admin.backup.destWebdav') }}</option>
                </optgroup>
                <optgroup :label="t('admin.backup.destGroupRegional')">
                  <option value="oss">{{ t('admin.backup.destOss') }}</option>
                  <option value="baidu_oauth">{{ t('admin.backup.destBaidu') }}</option>
                </optgroup>
              </select>
            </label>

            <label class="field-stack">
              <span class="form-label">{{ t('admin.backup.secSchedule') }}</span>
              <input v-model="scheduleTime" type="time" :disabled="!auth.isSuperadmin" class="field num" />
            </label>

            <label class="field-stack">
              <span class="form-label">
                {{ t('admin.backup.secRetention') }}{{ destination === 'local' ? t('admin.backup.retentionLocal') : '' }}
              </span>
              <input v-model="retention" type="number" inputmode="numeric" min="1" max="365" :disabled="!auth.isSuperadmin" class="field num" />
            </label>
          </div>

          <!-- 远端凭据 -->
          <div v-if="remoteDest" class="bk-creds">
            <div class="bk-creds-head">
              <span class="label-caps">{{ t('admin.backup.connInfo') }}</span>
            </div>
            <div class="bk-creds-grid">
              <label v-if="destination !== 'baidu_oauth'" class="field-stack">
                <span class="form-label">Endpoint</span>
                <input
                  v-model="endpoint"
                  :disabled="!auth.isSuperadmin"
                  placeholder="https://s3.us-west-004.backblazeb2.com"
                  class="field mono"
                />
              </label>
              <label v-if="needsBucket" class="field-stack">
                <span class="form-label">Bucket</span>
                <input v-model="bucket" :disabled="!auth.isSuperadmin" class="field mono" />
              </label>
              <label v-for="f in credentialFields" :key="f" class="field-stack">
                <span class="form-label mono">{{ f }}</span>
                <input
                  v-model="credentials[f]"
                  type="password"
                  :disabled="!auth.isSuperadmin"
                  :placeholder="simple.configured ? t('admin.backup.keepExisting') : ''"
                  class="field"
                />
              </label>
            </div>
          </div>

          <footer class="bk-foot">
            <template v-if="auth.isSuperadmin">
              <button type="button" class="btn btn-ghost btn-sm" :disabled="busy !== ''" @click="testConnection">
                <Loader2 v-if="busy === 'test'" :size="13" class="animate-spin shrink-0" />
                <PlugZap v-else :size="13" />
                <span>{{ busy === 'test' ? t('admin.backup.testing') : t('admin.backup.testConnection') }}</span>
              </button>
              <button type="button" class="btn btn-primary btn-sm" :disabled="busy !== ''" @click="save">
                <Loader2 v-if="busy === 'save'" :size="13" class="animate-spin shrink-0" />
                <Save v-else :size="13" />
                <span>{{ busy === 'save' ? t('admin.backup.saving') : t('admin.backup.saveBackup') }}</span>
              </button>
              <button type="button" class="btn btn-danger btn-sm" :disabled="busy !== ''" @click="runNow">
                <Loader2 v-if="busy === 'run'" :size="13" class="animate-spin shrink-0" />
                <PlayCircle v-else :size="13" />
                <span>{{ busy === 'run' ? t('admin.backup.running') : t('admin.backup.backupNow') }}</span>
              </button>

              <!-- Hidden file input for upload -->
              <input ref="uploadFileInput" type="file" accept=".tar.gz,.tgz" class="hidden" @change="onFileSelected" />
              <button type="button" class="btn btn-ghost btn-sm" :disabled="busy !== ''" @click="triggerUpload">
                <Loader2 v-if="busy === 'upload'" :size="13" class="animate-spin shrink-0" />
                <Upload v-else :size="13" />
                <span>{{ busy === 'upload' ? t('admin.backup.uploading') : t('admin.backup.uploadPackage') }}</span>
              </button>
            </template>
            <span v-else class="bk-readonly-note">{{ t('admin.backup.readonly') }}</span>
          </footer>
        </section>

        <div class="bk-grid">
          <!-- ══ 最近一次 ══ -->
          <section class="card">
            <header class="card-head">
              <h2 class="card-title"><Clock :size="14" />{{ t('admin.backup.latestRun') }}</h2>
            </header>

            <BaseEmpty v-if="!simple.latest" :text="t('admin.backup.noLatest')" />

            <div v-else class="bk-kv">
              <div class="kv-row">
                <span class="bk-kv-k">{{ t('admin.backup.time') }}</span>
                <span class="bk-kv-v mono num">{{ fmtBackupTime(simple.latest) }}</span>
              </div>
              <div class="kv-row">
                <span class="bk-kv-k">{{ t('admin.backup.status') }}</span>
                <span class="badge" :class="simple.latest.status === 'failed' ? 'badge-down' : 'badge-up'" :title="simple.latest.status">
                  {{ statusLabelOf(simple.latest.status) }}
                </span>
              </div>
            </div>

            <p v-if="status?.schedule" class="bk-schedule">
              <CalendarClock :size="12" />
              <span>{{ status.schedule }}</span>
            </p>
          </section>

          <!-- ══ 归档清单 ══ -->
          <section class="card">
            <header class="card-head">
              <h2 class="card-title"><Archive :size="14" />{{ t('admin.backup.archiveList') }}</h2>
              <span class="badge mono">{{ archives.length }}</span>
            </header>

            <p v-if="drillError" role="alert">{{ drillError }}</p>
            <p v-if="drilling" role="status">{{ label('drilling') }}</p>
            <div v-if="drillResult" role="status" class="p-3 text-sm break-all">
              <b>{{ label(drillResult.status) }} · {{ drillResult.name }}</b>
              <p>{{ drillResult.venue || '—' }} · {{ drillResult.version || '—' }} · {{ label('files') }} {{ drillResult.files }} · SQLite {{ drillResult.databases.length }}</p>
              <p v-for="(db,i) in drillResult.databases" :key="i" class="mono">{{ db }}</p>
              <p>{{ label('drillNote') }}</p>
            </div>
            <BaseEmpty v-if="!archives.length" :text="t('admin.backup.emptyArchives')" />

            <div v-else class="bk-rows">
              <article v-for="a in archives" :key="a.name" class="bk-row">
                <span class="icon-box"><Archive :size="14" /></span>

                <div class="bk-archive-main">
                  <span class="bk-archive-name mono truncate" :title="a.name">{{ a.name.split('/').pop() || a.name }}</span>
                  <span class="bk-archive-meta mono num">{{ fmtBytes(a.bytes) }} · {{ fmtTime(a.mtime) }}</span>
                </div>

                <div class="bk-archive-actions">
                  <button type="button" v-if="auth.isSuperadmin" class="btn btn-ghost btn-sm" :disabled="drilling || !!busy" @click="rehearse(a.name)">{{ label('drill') }}</button>
                  <button type="button"
                    class="btn btn-ghost btn-sm"
                    :disabled="downloadingArchive === (a.name.split('/').pop() || a.name)"
                    :title="t('admin.backup.downloadTitle')"
                    @click="downloadArchive(a.name)"
                  >
                    <Loader2 v-if="downloadingArchive === (a.name.split('/').pop() || a.name)" :size="13" class="animate-spin shrink-0" />
                    <Download v-else :size="13" />
                    <span>{{ t('admin.backup.downloadTitle') }}</span>
                  </button>
                  <button type="button"
                    v-if="auth.isSuperadmin"
                    class="btn btn-quiet btn-sm is-danger"
                    :disabled="busy === 'restore'"
                    :title="t('admin.backup.restoreTitle')"
                    @click="restoreArchive(a.name)"
                  >
                    <RotateCcw :size="13" />
                  </button>
                  <button type="button"
                    v-if="auth.isSuperadmin"
                    class="btn btn-quiet btn-sm is-danger"
                    :disabled="busy === 'delete'"
                    :title="t('admin.backup.deleteTitle')"
                    @click="deleteArchive(a.name)"
                  >
                    <Trash2 :size="13" />
                  </button>
                </div>
              </article>
            </div>

            <p class="bk-hint">{{ t('admin.backup.archiveHint') }}</p>
          </section>

          <FaultDrillPanel :can-run="auth.isSuperadmin" />
        </div>
      </template>
    </template>
    </div>

    <div v-else-if="activeTab === 'health'" id="bk-panel-health" role="tabpanel" aria-labelledby="bk-tab-health" tabindex="0" class="bk-panel">
      <HealthCenter />
    </div>

    <div v-else-if="activeTab === 'incidents'" id="bk-panel-incidents" role="tabpanel" aria-labelledby="bk-tab-incidents" tabindex="0" class="bk-panel">
      <RiskIncidents />
    </div>

    <div v-else-if="activeTab === 'policy'" id="bk-panel-policy" role="tabpanel" aria-labelledby="bk-tab-policy" tabindex="0" class="bk-panel">
      <PolicySnapshotPage embedded />
    </div>

    <div v-else-if="activeTab === 'adminsys'" id="bk-panel-adminsys" role="tabpanel" aria-labelledby="bk-tab-adminsys" tabindex="0" class="bk-panel">
      <AdminSysPage embedded />
    </div>

    <div v-else id="bk-panel-version" role="tabpanel" aria-labelledby="bk-tab-version" tabindex="0" class="bk-panel">
      <AboutPage embedded />
    </div>
  </div>
</template>

<style scoped>
.bk,
.bk-panel {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}

/* ══ 状态带 ══ */











/* ══ 配置 ══ */
.bk-switch {
  display: flex;
  align-items: center;
  gap: 8px;
}
.bk-switch-text {
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--ds-color-text-placeholder);
}
.bk-switch-text.is-on {
  color: var(--up);
}
.bk-legacy {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding:10px var(--ds-space-4);
  border-bottom: 1px solid var(--ds-color-border-default);
  background-color: var(--warn-bg);
  color: var(--warn);
  font-size: var(--text-xs);
  line-height: var(--leading-body);
}
.bk-legacy > svg {
  flex-shrink: 0;
  margin-top: 2px;
}

.bk-fields {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-4);
  padding: var(--ds-space-4);
}
@media (min-width: 700px) {
  .bk-fields {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (min-width: 1200px) {
  .bk-fields {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}

.bk-readonly {
  opacity: 0.7;
  cursor: not-allowed;
}

.bk-creds {
  padding: 0 var(--ds-space-4) var(--ds-space-4);
}
.bk-creds-head {
  padding-bottom: var(--ds-space-3);
}
.bk-creds-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3) 0 0;
  border-top: 1px solid var(--ds-color-border-subtle);
}
@media (min-width: 700px) {
  .bk-creds-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.bk-foot {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
  padding: var(--ds-space-3) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-default);
  background-color: var(--ds-color-bg-surface-inset);
}
.bk-readonly-note {
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
}

/* ══ 双栏 ══ */
.bk-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-4);
  align-items: start;
}
@media (min-width: 1000px) {
  .bk-grid {
    grid-template-columns: minmax(0, 0.85fr) minmax(0, 1.15fr);
  }
}

.bk-kv {
  display: flex;
  flex-direction: column;
}
.bk-kv-k {
  font-size: var(--text-base);
  color: var(--ds-color-text-description);
}
.bk-kv-v {
  font-size: var(--text-base);
  color: var(--ds-color-text-primary);
}
.bk-schedule {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: var(--ds-space-3) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-default);
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-placeholder);
}
.bk-schedule > svg {
  flex-shrink: 0;
  margin-top: 2px;
}

/* ══ 归档清单 ══ */
.bk-rows {
  display: flex;
  flex-direction: column;
}
.bk-row {
  display: grid;
  grid-template-columns: 26px minmax(0, 1fr) auto;
  align-items: center;
  gap: var(--ds-space-3);
  padding: 10px var(--ds-space-4);
  border-bottom: 1px solid var(--ds-color-border-default);
  transition: background-color var(--dur-fast);
}
.bk-row:last-child {
  border-bottom: 0;
}
.bk-row:hover {
  background-color: var(--ds-color-bg-hover);
}
.bk-archive-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.bk-archive-name {
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--ds-color-text-primary);
  min-width: 0;
}
.bk-archive-meta {
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
}
.bk-archive-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-shrink: 0;
}
.bk-hint {
  padding: var(--ds-space-3) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-default);
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
}

@media (max-width: 760px) {
  .bk-row {
    grid-template-columns: 26px minmax(0, 1fr);
  }
  .bk-archive-actions {
    grid-column: 2;
    justify-content: flex-end;
  }
}
</style>
