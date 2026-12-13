<script setup lang="ts">
/** 管理员账号与权限配置页（embedded=true 时作为子页签渲染；非超管跳过用户列表拉取） */
const props = withDefaults(defineProps<{ embedded?: boolean }>(), { embedded: false })
import { fmtDateTime } from '../../utils/format';
import { useToast } from '../../composables/useToast'
import { useConfirm } from '../../composables/useConfirm'
const toast = useToast()
const { ask } = useConfirm()
import { ref, computed, onMounted } from 'vue'
import PageHeader from '../../components/admin/PageHeader.vue'
import BaseDialog from '../../components/base/BaseDialog.vue'
import BaseEmpty from '../../components/base/BaseEmpty.vue'
import { useI18n } from '../../composables/useI18n'
import { useTimezone } from '../../composables/useTimezone'
const { t } = useI18n()
const { activeTz } = useTimezone()
import { useApi } from '../../composables/useApi'
import { useAsyncAction } from '../../composables/useAsyncAction'
import { useAuthStore } from '../../stores/auth'
import { UserCog, KeyRound, Plus, Lock, Unlock, ShieldCheck, ShieldAlert,
  RefreshCw, Loader2, Users, UserCheck, UserX, AlertTriangle } from 'lucide-vue-next'

const { api } = useApi()
const auth = useAuthStore()

const users = ref<any[]>([])
const loadError = ref('')
const currentUserId = ref<number>(0)
// Password form
const pwdUserId = ref<number>(0)
const currentPassword = ref('')
const newPassword = ref('')
const changingPwd = ref(false)
const pwdReady = computed(() => !!currentPassword.value && newPassword.value.length >= 12)

// Create form
const createVisible = ref(false)
const newUsername = ref('')
const newRole = ref('admin')
const newPasswordForCreate = ref('')
const creating = ref(false)
const createError = ref('')
const createReady = computed(() => newUsername.value.trim().length >= 3 && newPasswordForCreate.value.length >= 12)

const { run: load, busy: loading } = useAsyncAction(async () => {
  if (!auth.isSuperadmin) return
  loadError.value = ''
  const res = await api<any>('/api/v1/admin/users')
  users.value = res.users || []
  currentUserId.value = res.current_user_id
  pwdUserId.value = res.current_user_id
}, { onError: (e) => { loadError.value = String(e?.message || e); toast.err(e.message) } })

async function changePassword() {
  if (newPassword.value.length < 12) {
    toast.err(t('admin.adminsys.msgs.pwdTooShort'))
    return
  }
  changingPwd.value = true
  try {
    await api(`/api/v1/admin/users/${pwdUserId.value}/password`, {
      method: 'PUT',
      body: JSON.stringify({ current_password: currentPassword.value, new_password: newPassword.value }),
    })
    toast.ok(t('admin.adminsys.msgs.pwdChanged'))
    currentPassword.value = ''
    newPassword.value = ''
  } catch (e: any) {
    toast.err(t('admin.adminsys.msgs.pwdFailed', undefined, { msg: e.message }))
  } finally {
    changingPwd.value = false
  }
}

async function createUser() {
  if (creating.value) return
  createError.value = ''
  if (newUsername.value.length < 3 || newPasswordForCreate.value.length < 12) {
    toast.err(t('admin.adminsys.msgs.createTooShort'))
    return
  }
  creating.value = true
  try {
    await api('/api/v1/admin/users', {
      method: 'POST',
      body: JSON.stringify({ username: newUsername.value, password: newPasswordForCreate.value, role: newRole.value }),
    })
    toast.ok(t('admin.adminsys.msgs.created', undefined, { name: newUsername.value }))
    createVisible.value = false
    newUsername.value = ''
    newPasswordForCreate.value = ''
    await load()
  } catch (e: any) {
    createError.value = e.message
    toast.err(t('admin.adminsys.msgs.createFailed', undefined, { msg: e.message }))
  } finally {
    creating.value = false
  }
}

async function toggleEnabled(u: any) {
  try {
    await api(`/api/v1/admin/users/${u.id}/enabled`, { method: 'PUT', body: JSON.stringify({ enabled: !u.enabled }) })
    await load()
  } catch (e: any) {
    toast.err(e.message)
  }
}

async function unlockUser(u: any) {
  const _ok = await ask({
    title: t('admin.adminsys.msgs.unlockPrompt', undefined, { name: u.username, id: u.id }),
    danger: true,
    confirmPhrase: `UNLOCK ADMIN ${u.id}`,
    okText: t('common.unlock'),
  })
  if (!_ok) return
  try {
    await api(`/api/v1/admin/users/${u.id}/unlock`, { method: 'POST', body: JSON.stringify({ confirmation: `UNLOCK ADMIN ${u.id}` }) })
    toast.ok(t('admin.adminsys.msgs.unlocked', undefined, { name: u.username }))
    await load()
  } catch (e: any) {
    toast.err(e.message)
  }
}

/** 账号状态判定（与原实现的三元链逐字对应：locked_until → 已锁定；!enabled → 已停用；否则正常） */
function statusOf(u: any): { label: string; tone: string } {
  if (u.locked_until) return { label: t('admin.adminsys.users.statusLocked'), tone: 'badge-warn' }
  if (!u.enabled) return { label: t('admin.adminsys.users.statusDisabled'), tone: 'badge-down' }
  return { label: t('admin.adminsys.users.statusActive'), tone: 'badge-up' }
}

/** 账号状态带（4 项事实；非超管不展示，因为 `load()` 对非超管直接 return） */
const bandFacts = computed(() => [
  {
    icon: Users,
    label: t('admin.adminsys.bandTotal'),
    value: String(users.value.length),
    foot: auth.isSuperadmin ? auth.user?.username || '' : '',
    tone: '',
  },
  {
    icon: UserCheck,
    label: t('admin.adminsys.users.statusActive'),
    value: String(users.value.filter((u) => u.enabled && !u.locked_until).length),
    foot: '',
    tone: 'is-up',
  },
  {
    icon: UserX,
    label: t('admin.adminsys.users.statusDisabled'),
    value: String(users.value.filter((u) => !u.enabled).length),
    foot: '',
    tone: users.value.some((u) => !u.enabled) ? 'is-warn' : 'is-off',
  },
  {
    icon: Lock,
    label: t('admin.adminsys.users.statusLocked'),
    value: String(users.value.filter((u) => !!u.locked_until).length),
    foot: '',
    tone: users.value.some((u) => !!u.locked_until) ? 'is-warn' : 'is-off',
  },
])

function openCreate() {
  createError.value = ''
  createVisible.value = true
}

onMounted(load)
</script>

<template>
  <div class="as">
    <PageHeader :embedded="props.embedded" :title="t('admin.adminsys.title')">
      <template #actions>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="!auth.isSuperadmin" @click="load">
          <RefreshCw :size="14" />
          <span>{{ t('common.refresh') }}</span>
        </button>
      </template>
    </PageHeader>

    <!-- ══ 账号状态带（仅超管有意义） ══ -->
    <section v-if="auth.isSuperadmin" class="card band">
      <div v-for="f in bandFacts" :key="f.label" class="fact">
        <span class="fact-label"><component :is="f.icon" :size="12" />{{ f.label }}</span>
        <span class="fact-value" :class="f.tone">{{ f.value }}</span>
        <span class="fact-foot truncate">{{ f.foot }}</span>
      </div>
    </section>

    <!-- ══ 修改密码 ══ -->
    <section class="card">
      <header class="card-head">
        <div>
          <h2 class="card-title"><KeyRound :size="14" />{{ t('admin.adminsys.password.title') }}</h2>
          <p class="card-sub">
            {{ t('admin.adminsys.password.currentAccount', undefined, { name: auth.user?.username || '--' }) }}
          </p>
        </div>
      </header>

      <div class="as-pwd">
        <label class="field-stack">
          <span class="form-label">{{ t('admin.adminsys.password.currentPassword') }}</span>
          <input v-model="currentPassword" type="password" autocomplete="current-password" class="field" />
        </label>

        <label class="field-stack">
          <span class="form-label">{{ t('admin.adminsys.password.newPassword') }}</span>
          <input
            v-model="newPassword"
            type="password"
            autocomplete="new-password"
            class="field"
            :class="{ 'is-bad': !!newPassword && newPassword.length < 12 }"
            :aria-invalid="!!newPassword && newPassword.length < 12 ? 'true' : undefined"
            :placeholder="t('admin.adminsys.msgs.pwdTooShort')"
          />
        </label>

        <div class="as-pwd-submit">
          <button type="button" class="btn btn-primary btn-sm" :disabled="changingPwd || !pwdReady" @click="changePassword">
            <Loader2 v-if="changingPwd" :size="13" class="animate-spin shrink-0" />
            <KeyRound v-else :size="13" />
            <span>{{ changingPwd ? t('admin.adminsys.password.updating') : t('admin.adminsys.password.submit') }}</span>
          </button>
        </div>
      </div>

      <p v-if="auth.isSuperadmin" class="as-hint">{{ t('admin.adminsys.password.superadminHint') }}</p>
    </section>

    <!-- ══ 管理员账号 ══ -->
    <section class="card">
      <header class="card-head">
        <h2 class="card-title"><UserCog :size="14" />{{ t('admin.adminsys.users.title') }}</h2>
        <span v-if="auth.isSuperadmin" class="badge mono">{{ users.length }}</span>
        <button type="button" v-if="auth.isSuperadmin" class="btn btn-primary btn-sm" @click="openCreate">
          <Plus :size="14" />
          <span>{{ t('admin.adminsys.users.create') }}</span>
        </button>
      </header>

      <!-- 非超管：无权限视图 -->
      <BaseEmpty v-if="!auth.isSuperadmin" :text="t('admin.adminsys.users.superadminOnly')" :icon="ShieldAlert" />

      <div v-else-if="loadError" role="alert" class="state-block is-error">
        <span class="state-icon"><AlertTriangle :size="17" /></span>
        <p class="state-title">{{ t('common.loadFailed') }}</p>
        <p class="state-desc">{{ loadError }}</p>
        <button type="button" class="btn btn-ghost btn-sm mt-1" :disabled="loading" @click="load">
          <Loader2 v-if="loading" :size="14" class="animate-spin shrink-0" />
          <RefreshCw v-else :size="14" />
          <span>{{ t('common.retry') }}</span>
        </button>
      </div>

      <BaseEmpty v-else-if="!users.length" :text="t('admin.adminsys.noUsers')" />

      <div v-else class="as-rows">
        <div class="as-row as-row-head">
          <span>{{ t('admin.adminsys.users.colAccount') }}</span>
          <span>{{ t('admin.adminsys.users.colRole') }}</span>
          <span>{{ t('admin.adminsys.users.colStatus') }}</span>
          <span>{{ t('admin.adminsys.users.colLastLogin') }}</span>
          <span class="as-right">{{ t('admin.adminsys.users.colActions') }}</span>
        </div>

        <article v-for="u in users" :key="u.id" class="as-row" :class="{ 'is-off': !u.enabled }">
          <span class="as-account">
            <b class="as-name">{{ u.username }}</b>
            <span v-if="u.id === currentUserId" class="badge badge-accent">
              {{ t('admin.adminsys.users.currentSession') }}
            </span>
          </span>

          <span class="as-role">
            <span class="badge" :class="u.role === 'superadmin' ? 'badge-accent' : ''">
              <ShieldCheck v-if="u.role === 'superadmin'" :size="11" />
              {{ u.role === 'superadmin' ? t('admin.adminsys.users.roleSuperadmin') : t('admin.adminsys.users.roleAdmin') }}
            </span>
          </span>

          <span class="as-status">
            <span class="badge" :class="statusOf(u).tone">{{ statusOf(u).label }}</span>
          </span>

          <span class="as-login mono num">
            {{ u.last_login ? fmtDateTime(u.last_login, activeTz) : t('admin.adminsys.users.neverLoggedIn') }}
          </span>

          <span class="as-actions">
            <button type="button"
              v-if="u.id !== currentUserId"
              class="btn btn-ghost btn-sm"
              @click="toggleEnabled(u)"
            >
              <component :is="u.enabled ? Lock : Unlock" :size="12" />
              <span>{{ u.enabled ? t('admin.adminsys.users.disable') : t('admin.adminsys.users.enable') }}</span>
            </button>

            <button type="button"
              v-if="u.locked_until"
              class="btn btn-quiet btn-sm is-warn"
              @click="unlockUser(u)"
            >
              <Unlock :size="12" />
              <span>{{ t('admin.adminsys.users.unlock') }}</span>
            </button>
          </span>
        </article>
      </div>
    </section>

    <!-- ══ 新建管理员 ══ -->
    <BaseDialog
      :open="createVisible"
      :title="t('admin.adminsys.users.create')"
      size="md"
      @close="createVisible = false"
    >
      <div v-if="createError" class="as-dlg-error" role="alert">
        <ShieldAlert :size="13" />
        <span>{{ createError }}</span>
      </div>

      <form id="as-create-form" class="as-create" @submit.prevent="createUser">
        <label class="field-stack">
          <span class="form-label">{{ t('admin.adminsys.create.account') }}</span>
          <input
            v-model="newUsername"
            type="text"
            class="field mono"
            :class="{ 'is-bad': !!newUsername && newUsername.trim().length < 3 }"
            :aria-invalid="!!newUsername && newUsername.trim().length < 3 ? 'true' : undefined"
            autocomplete="off"
            placeholder="admin"
          />
        </label>

        <label class="field-stack">
          <span class="form-label">{{ t('admin.adminsys.create.role') }}</span>
          <select v-model="newRole" class="field" :aria-label="t('admin.adminsys.create.role')">
            <option value="admin">{{ t('admin.adminsys.create.roleAdmin') }}</option>
            <option value="superadmin">{{ t('admin.adminsys.create.roleSuperadmin') }}</option>
          </select>
        </label>

        <label class="field-stack">
          <span class="form-label">{{ t('admin.adminsys.create.password') }}</span>
          <input
            v-model="newPasswordForCreate"
            type="password"
            autocomplete="new-password"
            class="field"
            :class="{ 'is-bad': !!newPasswordForCreate && newPasswordForCreate.length < 12 }"
            :aria-invalid="!!newPasswordForCreate && newPasswordForCreate.length < 12 ? 'true' : undefined"
            :placeholder="t('admin.adminsys.msgs.pwdTooShort')"
          />
        </label>
      </form>

      <template #footer>
        <button type="button" class="btn btn-ghost btn-sm" @click="createVisible = false">
          {{ t('admin.adminsys.create.cancel') }}
        </button>
        <button class="btn btn-primary btn-sm" type="submit" form="as-create-form" :disabled="creating || !createReady">
          <Loader2 v-if="creating" :size="13" class="animate-spin shrink-0" />
          <Plus v-else :size="13" />
          <span>{{ t('admin.adminsys.create.submit') }}</span>
        </button>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
.as {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}

/* ══ 状态带 ══ */










/* ══ 改密 ══ */
.as-pwd {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-3);
  align-items: end;
  padding: var(--ds-space-4);
}
@media (min-width: 900px) {
  .as-pwd {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
  }
}

.as-pwd-submit {
  display: flex;
  padding-bottom: 1px;
}
.as-hint {
  padding: var(--ds-space-3) var(--ds-space-4);
  border-top: 1px solid var(--ds-color-border-default);
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-placeholder);
}

/* ══ 账号清单 ══ */
.as-rows {
  display: flex;
  flex-direction: column;
}
.as-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 150px 110px minmax(0, 1fr) auto;
  align-items: center;
  gap: var(--ds-space-3);
  padding:12px var(--ds-space-4);
  border-bottom: 1px solid var(--ds-color-border-default);
  transition: background-color var(--dur-fast);
}
.as-row:last-child {
  border-bottom: 0;
}
.as-row:not(.as-row-head):hover {
  background-color: var(--ds-color-bg-hover);
}
.as-row.is-off {
  opacity: 0.62;
}
.as-row-head {
  min-height: 30px;
  padding-top: 0;
  padding-bottom: 0;
  background-color: var(--ds-color-bg-surface-inset);
  font-size: var(--text-xs);
  font-weight: 500;
  letter-spacing: var(--track-label);
  text-transform: uppercase;
  color: var(--ds-color-text-placeholder);
}
.as-account {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  min-width: 0;
}
.as-name {
  font-size: var(--text-base);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.as-role,
.as-status {
  display: flex;
  min-width: 0;
}
.as-login {
  font-size: var(--text-xs);
  color: var(--ds-color-text-placeholder);
}
.as-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  justify-content: flex-end;
  flex-shrink: 0;
}
.as-right {
  text-align: right;
}

@media (max-width: 1000px) {
  .as-row {
    grid-template-columns: minmax(0, 1fr) auto;
  }
  .as-row-head {
    display: none;
  }
  .as-role,
  .as-status,
  .as-login {
    grid-column: 1;
  }
  .as-actions {
    grid-column: 2;
    grid-row: 1 / span 3;
  }
}

/* ══ 新建弹窗 ══ */
.as-create {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.as-dlg-error {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin-bottom: var(--ds-space-3);
  padding: 8px 10px;
  border-radius: var(--r-ctl);
  background-color: var(--down-bg);
  color: var(--down);
  font-size: var(--text-base);
  overflow-wrap: anywhere;
}
.as-dlg-error > svg {
  flex-shrink: 0;
  margin-top: 1px;
}
</style>
