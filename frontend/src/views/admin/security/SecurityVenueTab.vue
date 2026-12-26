<script setup lang="ts">
import { RouterLink } from 'vue-router';
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  KeyRound,
  Loader2,
  Radar,
  RefreshCw,
  Save,
  ShieldCheck,
  TrendingUp,
  Zap,
} from 'lucide-vue-next';
import SettingsSection from '../../../components/admin/page-parts/SettingsSection.vue';
import BaseEmpty from '../../../components/base/BaseEmpty.vue';
import BaseSwitch from '../../../components/base/BaseSwitch.vue';
import { editionState } from '../../../config/edition';
import { useI18n } from '../../../composables/useI18n';
import { useSecurityCtx } from './useSecurityAdmin';

const { t } = useI18n();
const {
  brokerAttribution,
  channelOf,
  config,
  healthAllOk,
  healthUnknownTotal,
  isUnifiedLive,
  keys,
  loadMx,
  mxHealthChips,
  okxCredViewLive,
  okxEnvText,
  okxLinked,
  openExternal,
  orderMode,
  probeVenue,
  probingVenue,
  requestUnifiedEnvSwitch,
  saveBrokerAttribution,
  saveEnvironment,
  saveOrderMode,
  savingBrokerAttribution,
  savingOkx,
  savingOrderMode,
  savingScaleOut,
  savingUnifiedEnv,
  scaleOutEnabled,
  toggleScaleOut,
  venueLatencies,
} = useSecurityCtx();
</script>

<template>
  <div class="sv-stack">
    <!-- Unified Environment Switch -->
    <SettingsSection :title="t('admin.security.unifiedEnvTitle')" :icon="ShieldCheck">
      <template #actions>
        <span class="badge mono" :class="isUnifiedLive ? 'badge-warn' : 'badge-accent'">
          {{ isUnifiedLive ? t('admin.security.envLive') : t('admin.security.optDemo') }}
        </span>
      </template>

      <div class="sc-group">
        <span class="form-label">{{ t('admin.security.unifiedEnvLabel') }}</span>
        <div class="seg seg-compact" role="group" :aria-label="t('admin.security.unifiedEnvLabel')">
          <button
            type="button"
            class="disabled:opacity-40 disabled:cursor-not-allowed"
            :aria-pressed="!isUnifiedLive"
            :class="{ 'seg-on': !isUnifiedLive }"
            :disabled="savingUnifiedEnv"
            @click="requestUnifiedEnvSwitch('demo')"
          >
            <Loader2 v-if="savingUnifiedEnv && !isUnifiedLive" :size="12" class="animate-spin shrink-0" />
            <span>{{ t('admin.security.optDemo') }} · {{ t('admin.security.envDemoOkx') }}</span>
          </button>
          <button
            type="button"
            class="disabled:opacity-40 disabled:cursor-not-allowed"
            :aria-pressed="isUnifiedLive"
            :class="{ 'seg-on': isUnifiedLive }"
            :disabled="savingUnifiedEnv"
            @click="requestUnifiedEnvSwitch('live')"
          >
            <Loader2 v-if="savingUnifiedEnv && isUnifiedLive" :size="12" class="animate-spin shrink-0" />
            <span>{{ t('admin.security.optLive') }} · {{ t('admin.security.envLive') }}</span>
          </button>
        </div>
        <p class="sc-hint">
          {{
            editionState.venue === 'okx'
              ? (isUnifiedLive ? t('admin.security.unifiedLiveHint') : t('admin.security.unifiedDemoHint'))
              : (isUnifiedLive
                  ? t('admin.security.unifiedLiveHintVenue', undefined, { venue: editionState.display_name })
                  : t('admin.security.unifiedDemoHintVenue', undefined, { venue: editionState.display_name }))
          }}
        </p>
      </div>
    </SettingsSection>

    <!-- Order Execution Mode -->
    <SettingsSection :title="t('admin.security.orderModeTitle')" :icon="Zap">
      <template #actions>
        <button type="button" class="btn btn-primary btn-sm" :disabled="savingOrderMode" @click="saveOrderMode">
          <Loader2 v-if="savingOrderMode" :size="13" class="animate-spin shrink-0" />
          <Save v-else :size="13" />
          <span>{{ savingOrderMode ? t('admin.security.saving') : t('admin.security.saveOrderMode') }}</span>
        </button>
      </template>

      <div class="sc-group">
        <span class="form-label">{{ t('admin.security.orderModeTitle') }}</span>
        <div class="seg seg-compact" role="group" :aria-label="t('admin.security.orderModeTitle')">
          <button
            type="button"
            :aria-pressed="orderMode === 'smart'"
            :class="{ 'seg-on': orderMode === 'smart' }"
            @click="orderMode = 'smart'"
          >
            <span>{{ t('admin.security.optSmart') }}</span>
          </button>
          <button
            type="button"
            :aria-pressed="orderMode === 'limit'"
            :class="{ 'seg-on': orderMode === 'limit' }"
            @click="orderMode = 'limit'"
          >
            <span>{{ t('admin.security.optLimit') }}</span>
          </button>
          <button
            type="button"
            :aria-pressed="orderMode === 'market'"
            :class="{ 'seg-on': orderMode === 'market' }"
            @click="orderMode = 'market'"
          >
            <span>{{ t('admin.security.optMarket') }}</span>
          </button>
        </div>
        <p class="sc-hint">
          {{ orderMode === 'smart' ? t('admin.security.orderModeSmartHint') : orderMode === 'market' ? t('admin.security.orderModeMarketHint') : t('admin.security.orderModeLimitHint') }}
        </p>
      </div>
    </SettingsSection>

    <!-- Scale-Out -->
    <SettingsSection :title="t('admin.security.scaleOutTitle')" :icon="TrendingUp">
      <template #actions>
        <span class="badge" :class="scaleOutEnabled ? 'badge-up' : 'badge-neutral'">
          {{ scaleOutEnabled ? t('admin.security.scaleOutEnabledTag') : t('admin.security.scaleOutDisabledTag') }}
        </span>
      </template>

      <div class="sc-group">
        <div class="wb-toggle-row">
          <div class="wb-setting-meta">
            <span class="wb-setting-title">{{ t('admin.security.scaleOutSwitchLabel') }}</span>
            <p class="wb-setting-desc">{{ t('admin.security.scaleOutHint') }}</p>
          </div>
          <div class="sv-switch-pack">
            <Loader2 v-if="savingScaleOut" :size="14" class="animate-spin shrink-0" />
            <BaseSwitch
              :model-value="scaleOutEnabled"
              :aria-label="t('admin.security.scaleOutSwitchLabel')"
              :disabled="savingScaleOut"
              @update:model-value="toggleScaleOut"
            />
          </div>
        </div>
        <div class="sv-link-bar">
          <span>
            {{ t('admin.security.scaleOutCurrentPreset') }}:
            {{ Math.round((config?.editable?.scale_out_ratio || 0.5) * 100) }}% ·
            {{ config?.editable?.scale_out_trigger_atr || 1.2 }}x ATR
          </span>
          <RouterLink to="/admin/strategy/risk" class="sv-link-accent">
            <span>{{ t('admin.security.scaleOutCustomizeInRisk') }}</span>
            <ArrowRight :size="13" />
          </RouterLink>
        </div>
      </div>
    </SettingsSection>

    <!-- Exchange Credentials -->
    <SettingsSection
      :title="editionState.venue === 'okx' ? t('admin.security.credsTitle') : t('admin.security.credsTitleVenue', undefined, { venue: editionState.display_name })"
      :icon="KeyRound"
    >
      <article class="sc-venue-card">
        <header class="sc-venue-head">
          <div class="sc-venue-id">
            <h3 class="sc-venue-name">{{ editionState.venue === 'okx' ? t('admin.security.okxName') : editionState.display_name }}</h3>
            <span class="sc-venue-api">{{ editionState.venue === 'okx' ? t('admin.security.okxApiLabel') : t('admin.security.venueApiTag', undefined, { venue: editionState.display_name, api: editionState.api_label }) }}</span>
          </div>
          <span class="badge" :class="okxLinked ? 'badge-up' : 'badge-down'">
            {{ okxLinked ? t('admin.security.okxReady') : t('admin.security.okxNotReady') }}
          </span>
        </header>

        <div class="kv-row">
          <span class="sc-venue-env-label">{{ t('admin.security.fundEnv') }}</span>
          <span class="sc-venue-env-value mono">{{ okxEnvText }}</span>
        </div>

        <div class="sc-venue-body">
          <div class="field-stack">
            <span class="form-label">{{ t('admin.security.endpointTier') }}</span>
            <div class="sc-env-indicator">
              <span class="badge mono" :class="isUnifiedLive ? 'badge-warn' : 'badge-accent'">
                {{ isUnifiedLive ? t('admin.security.envLive') : t('admin.security.envDemoOkx') }}
              </span>
              <span class="sc-env-hint">{{ t('admin.security.envFollowsUnified') }}</span>
            </div>
          </div>

          <div class="sc-creds">
            <div class="sc-creds-header">
              <span class="form-label">
                {{ okxCredViewLive ? t('admin.security.liveTrio') : t('admin.security.demoTrio') }}
              </span>
              <div class="seg seg-compact" role="group" :aria-label="t('admin.security.okxCredViewLabel')">
                <button
                  type="button"
                  :aria-pressed="!okxCredViewLive"
                  :class="{ 'seg-on': !okxCredViewLive }"
                  @click="okxCredViewLive = false"
                >
                  <span>{{ t('admin.security.viewDemoCred') }}</span>
                </button>
                <button
                  type="button"
                  :aria-pressed="okxCredViewLive"
                  :class="{ 'seg-on': okxCredViewLive }"
                  @click="okxCredViewLive = true"
                >
                  <span>{{ t('admin.security.viewLiveCred') }}</span>
                </button>
              </div>
            </div>

            <div v-show="!okxCredViewLive" class="sc-creds-group">
              <input v-model="keys.demo_key" type="password" :placeholder="t('admin.security.apiKeyKeep')" class="field" :aria-label="t('admin.security.demoKeyAria')" />
              <input v-model="keys.demo_secret" type="password" :placeholder="t('admin.security.phSecretKey')" class="field" :aria-label="t('admin.security.demoSecretAria')" />
              <input v-if="editionState.requires_passphrase" v-model="keys.demo_pass" type="password" :placeholder="t('admin.security.phPassphrase')" class="field" :aria-label="t('admin.security.demoPassAria')" />
            </div>
            <div v-show="okxCredViewLive" class="sc-creds-group">
              <input v-model="keys.live_key" type="password" :placeholder="t('admin.security.apiKeyKeep')" class="field" :aria-label="t('admin.security.liveKeyAria')" />
              <input v-model="keys.live_secret" type="password" :placeholder="t('admin.security.phSecretKey')" class="field" :aria-label="t('admin.security.liveSecretAria')" />
              <input v-if="editionState.requires_passphrase" v-model="keys.live_pass" type="password" :placeholder="t('admin.security.phPassphrase')" class="field" :aria-label="t('admin.security.livePassAria')" />
            </div>
          </div>

          <div v-if="channelOf(editionState.venue) && !editionState.strict_promo_mode" class="sc-channel-box">
            <button
              v-if="channelOf(editionState.venue)?.invite_url"
              type="button"
              class="sc-channel-btn"
              @click="openExternal(channelOf(editionState.venue)!.invite_url)"
            >
              <span>{{
                editionState.venue === 'okx'
                  ? t('admin.security.okxRegisterDiscount')
                  : t('admin.security.venueRegisterDiscount', undefined, {
                      venue: editionState.display_name,
                      rebate: channelOf(editionState.venue)?.rebate || '20%',
                    })
              }}</span>
            </button>
          </div>
          <p class="sc-hint"><AlertTriangle :size="12" />{{ t('admin.security.liveConfirmNote') }}</p>
        </div>

        <footer class="sc-venue-foot">
          <span v-if="venueLatencies[editionState.venue]" class="sc-latency mono num">
            <Radar :size="13" />
            <span>{{ venueLatencies[editionState.venue] }}ms</span>
          </span>
          <div class="sc-venue-actions">
            <button type="button" class="btn btn-quiet btn-sm" :disabled="probingVenue === editionState.venue" @click="probeVenue(editionState.venue)">
              <RefreshCw :size="14" :class="probingVenue === editionState.venue ? 'animate-spin shrink-0' : ''" />
              <span>{{ probingVenue === editionState.venue ? t('admin.security.probing') : t('admin.security.detect') }}</span>
            </button>
            <button type="button" class="btn btn-primary btn-sm" :disabled="savingOkx" @click="saveEnvironment">
              <Loader2 v-if="savingOkx" :size="13" class="animate-spin shrink-0" />
              <Save v-else :size="13" />
              <span>{{
                savingOkx
                  ? t('admin.security.saving')
                  : (editionState.venue === 'okx'
                      ? t('admin.security.saveOkx')
                      : t('admin.security.saveVenue', undefined, { venue: editionState.display_name }))
              }}</span>
            </button>
          </div>
        </footer>
      </article>
    </SettingsSection>

    <SettingsSection
      v-if="editionState.venue === 'okx' || (brokerAttribution && brokerAttribution.code_configured)"
      :title="editionState.venue === 'okx' ? t('admin.security.brokerTitle') : t('admin.security.brokerTitleVenue', undefined, { venue: editionState.display_name })"
      :icon="ShieldCheck"
    >
      <template v-if="brokerAttribution">
        <div class="wb-setting-row">
          <div>
            <span class="wb-setting-title">{{ t('admin.security.brokerSwitch') }}</span>
            <p class="wb-setting-desc">{{
              editionState.venue === 'okx'
                ? t('admin.security.brokerDescription')
                : t('admin.security.brokerDescriptionVenue', undefined, { venue: editionState.display_name })
            }}</p>
          </div>
          <BaseSwitch
            :model-value="brokerAttribution.enabled"
            :label="t('admin.security.brokerSwitch')"
            :disabled="!brokerAttribution.editable || !brokerAttribution.account_configured || brokerAttribution.code_configured === false || savingBrokerAttribution || savingUnifiedEnv || savingOkx"
            @update:model-value="saveBrokerAttribution"
          />
        </div>
        <div class="kv-row">
          <span>{{ t('admin.security.brokerBeneficiary') }}</span>
          <span class="mono">{{ brokerAttribution.beneficiary }} · {{ brokerAttribution.code }}</span>
        </div>
        <div class="kv-row">
          <span>{{ t('admin.security.brokerAccount') }}</span>
          <span class="mono">
            {{ brokerAttribution.environment.toUpperCase() }}<template v-if="brokerAttribution.account_configured"> · {{ brokerAttribution.fingerprint }}</template>
          </span>
        </div>
        <p v-if="brokerAttribution.read_error" class="sc-hint" role="status">
          {{ t('admin.security.brokerReadError') }}
        </p>
      </template>
      <p v-else class="sc-hint" role="status">{{ t('admin.security.brokerUnavailable') }}</p>
    </SettingsSection>

    <!-- Venue Market Health -->
    <SettingsSection
      :title="editionState.venue === 'okx' ? t('admin.security.healthTitle') : t('admin.security.healthTitleVenue', undefined, { venue: editionState.display_name })"
      :icon="Activity"
    >
      <template #actions>
        <span class="badge" :class="healthAllOk ? 'badge-up' : 'badge-warn'">
          {{ healthAllOk ? t('admin.security.healthOk') : t('admin.security.healthDegraded') }}
        </span>
        <button type="button" class="btn btn-quiet btn-sm" @click="loadMx()">
          <RefreshCw :size="14" />
          <span>{{ t('admin.security.recheck') }}</span>
        </button>
      </template>

      <BaseEmpty v-if="!mxHealthChips" :text="t('admin.security.noHealthData')" />

      <div v-else class="sc-health">
        <div
          v-for="h in mxHealthChips"
          :key="h.name"
          class="sc-health-row"
          :class="{ 'is-ok': h.allOk, 'is-unknown': h.unknown > 0 }"
        >
          <span class="sc-health-name">{{ h.name }}</span>
          <span class="sc-health-stat mono num">{{ h.ok }}/{{ h.total }} {{ t('admin.security.coinsUnit') }}</span>
          <span v-if="h.unknown" class="badge badge-warn">
            {{ t('admin.security.healthUnknownBadge', undefined, { count: h.unknown }) }}
          </span>
          <span v-if="h.avg_ms" class="sc-health-ms mono num">{{ h.avg_ms }}ms</span>
          <span v-if="h.testnet" class="badge">{{ t('admin.security.sandboxTag') }}</span>
        </div>
        <p v-if="healthUnknownTotal" class="sc-hint pad">{{ t('admin.security.healthUnknownNote') }}</p>
      </div>
    </SettingsSection>

  </div>
</template>

<style scoped>
.sv-stack,
.sc-group {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
}
.sc-hint {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-3);
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: var(--ds-color-text-description);
}
.sc-hint > svg {
  flex-shrink: 0;
  margin-top: 2px;
}
.sc-hint.pad {
  margin-top: var(--ds-space-2);
  padding-top: var(--ds-space-3);
  border-top: 1px solid var(--ds-color-border-subtle);
}
.sv-switch-pack {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-shrink: 0;
}
.sv-link-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
  padding-top: var(--ds-space-3);
  border-top: 1px solid var(--ds-color-border-subtle);
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sv-link-accent {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  font-weight: 600;
  color: var(--ds-color-brand);
  text-decoration: none;
}
.sv-link-accent:hover {
  text-decoration: underline;
}
.sc-venue-card {
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--ds-color-border-subtle);
  padding-top: var(--ds-space-3);
}
.sc-venue-card:first-child {
  border-top: 0;
  padding-top: 0;
}
.sc-venue-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ds-space-3);
  padding: var(--sp-3) 0;
  border-bottom: 1px solid var(--ds-color-border-subtle);
}
.sc-venue-id {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  min-width: 0;
}
.sc-venue-name {
  margin: 0;
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--ds-color-text-primary);
}
.sc-venue-api {
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sc-venue-env-label {
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sc-venue-env-value {
  font-size: var(--text-base);
  color: var(--ds-color-text-primary);
}
.sc-venue-body {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-4);
  padding: var(--ds-space-4) 0;
}
.sc-env-indicator {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.sc-env-hint {
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sc-creds {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-2);
}
.sc-creds-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  flex-wrap: wrap;
}
.sc-creds-group {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--ds-space-2);
}
@media (min-width: 768px) {
  .sc-creds-group {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
.sc-channel-box {
  padding: var(--sp-2) var(--sp-3);
  border-left: 2px solid var(--ds-color-border-strong);
}
.sc-channel-btn {
  background: none;
  border: none;
  padding: 0;
  cursor: pointer;
  font-size: var(--text-base);
  color: var(--ds-color-brand);
  text-align: left;
}
.sc-channel-btn:hover {
  text-decoration: underline;
}
.sc-venue-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3) 0;
  border-top: 1px solid var(--ds-color-border-subtle);
}
.sc-latency {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.sc-venue-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  margin-left: auto;
}
.sc-health {
  display: flex;
  flex-direction: column;
  gap: 0;
}
.sc-health-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  padding: var(--ds-space-2) var(--ds-space-3);
  border-bottom: 1px solid var(--ds-color-border-subtle);
  font-size: var(--text-base);
}
.sc-health-row:last-child {
  border-bottom: 0;
}
.sc-health-name {
  font-weight: 600;
  color: var(--ds-color-text-primary);
  text-transform: uppercase;
}
.sc-health-row.is-ok {
  border-left: 2px solid var(--up);
  background-color: var(--up-bg);
}
.sc-health-row.is-unknown {
  border-left: 2px solid var(--warn);
  background-color: var(--warn-bg);
}
.sc-health-stat {
  color: var(--ds-color-text-secondary);
}
.sc-health-ms {
  color: var(--ds-color-text-description);
}
.seg-compact {
  width: fit-content;
  max-width: 100%;
}
.seg-compact button {
  padding-left: var(--sp-4);
  padding-right: var(--sp-4);
}
</style>
