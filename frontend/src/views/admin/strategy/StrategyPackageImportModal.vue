<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { ShieldCheck, Upload } from 'lucide-vue-next';
import { isNewerRelease, packageHistory, type WorkbenchPayload } from './workbenchLogic';
import BaseDialog from '../../../components/base/BaseDialog.vue';
import { useApi } from '../../../composables/useApi';
import { useI18n } from '../../../composables/useI18n';
import { useToast } from '../../../composables/useToast';
import {
  parsePackageJsonText,
  type PackageInspectionReport,
} from './strategyHubLogic';

const props = defineProps<{
  open: boolean;
  isSuperadmin: boolean;
  initialUrl?: string;
  initialJson?: string;
}>();

const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'imported', result: { kind: string; imported_id: string }): void;
}>();

const { api } = useApi();
const { t } = useI18n();
const toast = useToast();

const rawText = ref('');
const remoteUrl = ref('');
const origin = ref<'file' | 'paste' | 'community'>('paste');
const nameOverride = ref('');
const applyAdvisoryRisk = ref(false);
const localizeSymbols = ref(true);
const importEmbeddedPrompt = ref(true);
const importEmbeddedCouncil = ref(false);
const reuseExisting = ref(true);
const inspecting = ref(false);
const importing = ref(false);
const parseError = ref('');
const report = ref<PackageInspectionReport | null>(null);

const localVersions = ref<WorkbenchPayload['versions']>([]);
const strategyId = computed(() => report.value?.kind === 'strategy' ? report.value.package_id : undefined);
const history = computed(() => packageHistory(localVersions.value, strategyId.value));
const updateAvailable = computed(() => isNewerRelease(report.value?.version || '',
  history.value.map(v => v.source_meta?.package_version || '')));

watch(strategyId, async (id, _, onCleanup) => {
  localVersions.value = [];
  if (!id) return;
  let current = true;
  onCleanup(() => { current = false; });
  try {
    const data = await api<WorkbenchPayload>('/api/v1/admin/strategy-workbench');
    if (current) localVersions.value = data.versions;
  } catch (err) {
    if (current) toast.err(t('admin.strategy.actionFailed', undefined, { msg: String(err) }));
  }
});

// Consent belongs to the inspected package, including when switching files in the same dialog.
watch(rawText, () => {
  applyAdvisoryRisk.value = false;
  importEmbeddedCouncil.value = false;
}, { flush: 'sync' });

let inspectionId = 0;

watch(
  [() => props.open, () => props.initialUrl],
  ([isOpen]) => {
    inspectionId++;
    inspecting.value = false;
    if (isOpen) {
      rawText.value = '';
      origin.value = 'paste';
      parseError.value = '';
      report.value = null;
      nameOverride.value = '';
      applyAdvisoryRisk.value = false;
      localizeSymbols.value = true;
      importEmbeddedPrompt.value = true;
      importEmbeddedCouncil.value = false;
      remoteUrl.value = props.initialUrl || '';
      if (remoteUrl.value) {
        void inspectFromUrl();
      }
    }
  },
  { immediate: true },
);

const canImport = computed(
  () => Boolean(props.isSuperadmin && report.value?.ok && !parseError.value && !inspecting.value && !importing.value),
);

watch(() => report.value?.canonical_sha256, () => {
  reuseExisting.value = true;
});

watch(
  [() => props.open, () => props.initialJson],
  ([isOpen, jsonText]) => {
    if (isOpen && jsonText && !props.initialUrl) {
      rawText.value = jsonText;
      origin.value = 'paste';
      void inspect();
    }
  },
  { immediate: true },
);

async function inspectExample(slug: string) {
  const id = ++inspectionId;
  inspecting.value = true;
  report.value = null;
  parseError.value = '';
  try {
    const data = await api<{ examples: { package_id: string }[] }>('/api/v1/admin/strategy-hub/capabilities');
    if (id !== inspectionId) return;
    const sample = data.examples?.find(example => example.package_id === slug);
    if (!sample) throw new Error(t('admin.strategy.hubExampleMissing'));
    remoteUrl.value = '';
    rawText.value = JSON.stringify(sample, null, 2);
    origin.value = 'paste';
    await inspect();
  } catch (err) {
    if (id === inspectionId) parseError.value = String(err);
  } finally {
    if (id === inspectionId) inspecting.value = false;
  }
}

async function onFileSelected(event: Event) {
  const input = event.target as HTMLInputElement | null;
  const file = input?.files?.[0];
  if (!file) return;
  const id = ++inspectionId;
  inspecting.value = true;
  report.value = null;
  try {
    const content = await file.text();
    if (id !== inspectionId) return;
    rawText.value = content;
    origin.value = 'file';
    report.value = null;
    parseError.value = '';
    await inspect();
  } catch (err) {
    if (id !== inspectionId) return;
    parseError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (id === inspectionId) inspecting.value = false;
    if (input) input.value = '';
  }
}

function currentOptions(forImport = false) {
  return {
    name_override: nameOverride.value.trim(),
    apply_advisory_risk: applyAdvisoryRisk.value,
    localize_symbols: localizeSymbols.value,
    import_embedded_prompt: importEmbeddedPrompt.value,
    import_embedded_council: importEmbeddedCouncil.value,
    ...(forImport ? {
      reuse_existing: Boolean(report.value?.duplicate_match?.version_id && reuseExisting.value),
      expected_canonical_sha256: report.value?.canonical_sha256 || undefined,
    } : {}),
  };
}

async function inspectFromUrl() {
  applyAdvisoryRisk.value = false;
  importEmbeddedCouncil.value = false;
  const url = remoteUrl.value.trim();
  if (!url) return;
  const id = ++inspectionId;
  parseError.value = '';
  report.value = null;
  inspecting.value = true;
  try {
    const res = await api('/api/v1/admin/strategy-hub/inspect-url', {
      method: 'POST',
      body: JSON.stringify({
        url,
        options: currentOptions(),
      }),
    }) as { package: Record<string, unknown>; inspection: PackageInspectionReport };
    if (id !== inspectionId) return;
    rawText.value = JSON.stringify(res.package, null, 2);
    origin.value = 'community';
    report.value = res.inspection;
  } catch (err) {
    if (id !== inspectionId) return;
    parseError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (id === inspectionId) inspecting.value = false;
  }
}

async function inspect() {
  const id = ++inspectionId;
  parseError.value = '';
  // Keep the current form mounted while rechecking options. A failed check disables import.
  const parsed = parsePackageJsonText(rawText.value);
  if (!parsed.ok) {
    parseError.value = t('admin.strategy.hubImportInvalidJson', undefined, { msg: parsed.error });
    return;
  }
  inspecting.value = true;
  try {
    const result = await api('/api/v1/admin/strategy-hub/inspect', {
      method: 'POST',
      body: JSON.stringify({
        package: parsed.data,
        options: currentOptions(),
      }),
    }) as PackageInspectionReport;
    if (id === inspectionId) report.value = result;
  } catch (err) {
    if (id !== inspectionId) return;
    parseError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (id === inspectionId) inspecting.value = false;
  }
}

function warningText(message: string) {
  if (message.startsWith('No active LLM trading model')) return t('admin.strategy.hubModelMissing');
  if (message.startsWith('An identical strategy configuration')) return t('admin.strategy.hubDuplicateDetectedTitle');
  if (message.startsWith('Some suggested values exceed')) return t('admin.strategy.riskAboveLocal');
  if (message.startsWith('Council seat model bindings')) return t('admin.strategy.councilFollow');
  if (message.startsWith('Package lists venues')) return t('admin.strategy.hubVenueReview');
  if (message.startsWith('Package targets AstraQuant')) return t('admin.strategy.packageVersion', undefined, {
    required: report.value?.compatibility.min_client_version ?? '—',
    current: report.value?.compatibility.client_version ?? '—',
  });
  return message;
}

async function confirmImport() {
  if (!canImport.value) return;
  const parsed = parsePackageJsonText(rawText.value);
  if (!parsed.ok) {
    parseError.value = t('admin.strategy.hubImportInvalidJson', undefined, { msg: parsed.error });
    return;
  }
  importing.value = true;
  try {
    const res = await api('/api/v1/admin/strategy-hub/import', {
      method: 'POST',
      body: JSON.stringify({
        package: parsed.data,
        options: currentOptions(true),
        origin: origin.value,
      }),
    }) as { kind: string; imported_id: string; reused_existing?: boolean };
    toast.ok(t(res.reused_existing ? 'admin.strategy.hubImportReusedToast' : 'admin.strategy.hubImportSuccessToast'));
    emit('imported', res);
    emit('close');
  } catch (err) {
    toast.err(t('admin.strategy.actionFailed', undefined, { msg: err instanceof Error ? err.message : String(err) }));
  } finally {
    importing.value = false;
  }
}
</script>

<template>
  <BaseDialog
    :open="open"
    :title="t('admin.strategy.hubImportTitle')"
    :desc="t('admin.strategy.hubImportDesc')"
    size="lg"
    @close="emit('close')"
  >
    <div class="hub-modal-body">
      <p v-if="!isSuperadmin" class="hub-alert is-warn">
        {{ t('admin.strategy.hubImportReadonly') }}
      </p>

      <details :open="!report" class="hub-source">
        <summary>{{ t('admin.strategy.packageSource') }}</summary>
        <div class="hub-modal-body">
          <div v-if="!rawText && !remoteUrl" class="hub-upload-row">
            <span>{{ t('admin.strategy.hubExamples') }}</span>
            <button v-for="slug in ['ema', 'rsi']" :key="slug" type="button" class="btn btn-ghost btn-sm"
              :disabled="inspecting || importing" @click="inspectExample('astra-examples/' + slug + '-4h')">
              {{ slug.toUpperCase() }} 4H
            </button>
          </div>
          <div class="hub-upload-row">
            <label class="btn btn-ghost btn-sm hub-file-btn">
              <Upload :size="14" />
              <span>{{ t('admin.strategy.hubImportFileLabel') }}</span>
              <input type="file" :disabled="inspecting || importing" accept=".astra,.json,application/json" class="sr-only" @change="onFileSelected" />
            </label>
            <button type="button" class="btn btn-primary btn-sm" :disabled="inspecting || !rawText.trim()" @click="inspect">
              <ShieldCheck :size="14" />
              <span>{{ t('admin.strategy.hubImportInspectBtn') }}</span>
            </button>
          </div>

          <div class="hub-url-row">
            <input
              v-model="remoteUrl"
              :disabled="inspecting || importing"
              @input="report = null"
              type="url"
              class="field mono"
              :aria-label="t('admin.strategy.hubImportUrlLabel')"
              :placeholder="t('admin.strategy.hubImportUrlPlaceholder')"
            />
            <button type="button" class="btn btn-ghost btn-sm" :disabled="inspecting || !remoteUrl.trim()" @click="inspectFromUrl">
              <span>{{ t('admin.strategy.hubImportUrlFetchBtn') }}</span>
            </button>
          </div>

          <label class="hub-field">
            <span class="hub-label">{{ t('admin.strategy.hubImportPasteLabel') }}</span>
            <textarea
              v-model="rawText"
              :disabled="inspecting || importing"
              class="field mono"
              rows="6"
              spellcheck="false"
              autocomplete="off"
              placeholder='{"format":"astra-package","spec_version":"1.0","kind":"strategy",...}'
              @input="origin = 'paste'; report = null"
            />
          </label>
        </div>
      </details>
      <p v-if="parseError" role="alert" class="hub-alert is-error">{{ parseError }}</p>

      <template v-if="report">
        <div v-if="report.compatibility?.edition" class="hub-alert is-info">
          <strong>{{ report.metadata?.name }} · {{ report.compatibility.edition.toUpperCase() }}</strong>
          <div>{{ t(report.compatibility.venue_compatible ? 'admin.strategy.hubVenueListed' : 'admin.strategy.hubVenueReview') }}</div>
          <div v-if="report.kind === 'strategy'">
            {{ report.metadata?.summary }}
            <div>{{ report.metadata?.timeframe }} · {{ t(`admin.strategy.suiteFilter.${report.metadata?.risk_tier}`) }}</div>
            <div v-if="report.compatibility.requires_council">{{ t('admin.strategy.suiteCouncilReview') }}</div>
          </div>
          <div v-if="report.compatibility.requires_llm">
            {{ t(report.compatibility.llm_ready ? 'admin.strategy.hubModelReady' : 'admin.strategy.hubModelMissing') }}
          </div>
        </div>
        <div v-if="report.ok" class="hub-options">
          <label class="hub-field">
            <span class="hub-label">{{ t('admin.strategy.hubImportNameOverride') }}</span>
            <input v-model="nameOverride" class="field" maxlength="80" :placeholder="report.metadata?.name || ''" />
          </label>
          <label class="hub-check">
            <input v-model="localizeSymbols" @change="inspect" type="checkbox" />
            <span>{{ t('admin.strategy.hubImportOptLocalize') }}</span>
          </label>
          <label v-if="report.kind === 'strategy' && (report.summary?.has_embedded_prompt || report.summary?.has_custom_instruction)" class="hub-check">
            <input v-model="importEmbeddedPrompt" @change="inspect" type="checkbox" />
            <span>{{ t('admin.strategy.hubImportOptPrompt') }}</span>
          </label>
          <label v-if="report.kind === 'strategy' && report.summary?.has_embedded_council" class="hub-check">
            <input v-model="importEmbeddedCouncil" @change="inspect" type="checkbox" />
            <span>{{ t('admin.strategy.hubImportOptCouncil') }}</span>
          </label>
          <label v-if="report.kind === 'strategy' && report.risk_diff.length" class="hub-check">
            <input v-model="applyAdvisoryRisk" @change="inspect" type="checkbox" />
            <span>{{ t('admin.strategy.hubImportOptApplyRisk') }}</span>
          </label>
        </div>

        <div v-if="report.signature_status" class="hub-alert" :class="report.signature_status === 'verified' ? 'is-info' : 'is-warn'">
          {{ report.package_id }} · {{ t(`admin.strategy.hubSignature.${report.signature_status}`) }}
        </div>
        <div v-if="report.summary?.has_custom_instruction || report.summary?.has_embedded_prompt || report.kind === 'prompt'" class="hub-alert is-warn">
          {{ t('admin.strategy.hubPromptReview') }}
        </div>

        <div v-if="report.symbol_localization?.replacements > 0" class="hub-alert is-info">
          <strong>{{ t('admin.strategy.hubImportMetaLocalized') }}:</strong>
          {{ t('admin.strategy.hubImportLocalizedCount', undefined, { count: report.symbol_localization.replacements }) }}
        </div>

        <div v-if="report.errors.length" role="alert" class="hub-alert is-error">
          <strong>{{ t('admin.strategy.hubImportErrorsTitle') }}</strong>
          <ul class="hub-list">
            <li v-for="(err, idx) in report.errors" :key="idx">{{ err }}</li>
          </ul>
        </div>

        <div v-if="report.duplicate_match?.version_id" role="status" class="hub-alert is-warn">
          <strong>{{ t('admin.strategy.hubDuplicateDetectedTitle') }}</strong>
          <div class="mono">
            {{ report.duplicate_match.name || report.duplicate_match.version_id }}
            ({{ String(report.duplicate_match.version_id || '').slice(0, 12) }})
          </div>
          <label class="hub-check hub-check-gap">
            <input v-model="reuseExisting" type="checkbox" />
            <span>{{ t('admin.strategy.hubDuplicateReuseOpt') }}</span>
          </label>
        </div>

        <details>
          <summary>{{ t('admin.strategy.packageCompatibility') }}</summary>
          <div class="hub-meta-grid">
            <div class="hub-meta-cell">
              <span class="hub-label">{{ t('admin.strategy.hubImportMetaKind') }}</span>
              <strong class="mono">
                {{ report.kind ? t(`admin.strategy.hubKind.${report.kind}`) : report.origin_format }}
              </strong>
            </div>
            <div class="hub-meta-cell">
              <span class="hub-label">{{ t('admin.strategy.hubImportMetaAuthor') }}</span>
              <span>{{ report.metadata?.author?.display_name || '—' }} · {{ report.version || '1.0.0' }}</span>
            </div>
            <div class="hub-meta-cell">
              <span class="hub-label">{{ t('admin.strategy.hubImportMetaVenues') }}</span>
              <span class="mono">{{ (report.compatibility?.venues || []).join(' / ') || '—' }}</span>
            </div>
            <div class="hub-meta-cell">
              <span class="hub-label">{{ t('admin.strategy.hubImportMetaHash') }}</span>
              <span class="mono">{{ report.canonical_sha256 ? report.canonical_sha256.slice(0, 16) : '—' }}</span>
            </div>
          </div>

          <details v-if="history.length">
            <summary>
              {{ t('admin.strategy.hubLocalHistory') }} ({{ history.length }})
              <span v-if="updateAvailable" class="badge badge-accent">{{ t('admin.strategy.hubNewerVersion') }}</span>
            </summary>
            <ul class="hub-list">
              <li v-for="entry in history" :key="entry.id" class="mono">
                {{ entry.source_meta?.package_version }} · {{ entry.name }} · {{ entry.id.slice(0, 8) }}
                <span v-if="entry.source_meta?.canonical_sha256 === report.canonical_sha256">{{ t('admin.strategy.hubSameContent') }}</span>
              </li>
            </ul>
          </details>
          <div v-if="report.compatibility?.features?.length" class="mono">
            {{ t('admin.strategy.hubFeatures') }} · {{ report.compatibility.features.join(', ') }}
          </div>
          <div v-if="report.compatibility?.playbooks?.length" class="mono">
            {{ t('admin.strategy.hubPlaybooks') }} · {{ report.compatibility.playbooks.join(', ') }}
          </div>
        </details>
        <details v-if="report.warnings.length" class="hub-alert is-warn">
          <summary>{{ t('admin.strategy.hubImportWarningsTitle') }} ({{ report.warnings.length }})</summary>
          <ul class="hub-list">
            <li v-for="(warn, idx) in report.warnings" :key="idx">{{ warningText(warn) }}</li>
          </ul>
        </details>

        <details v-if="report.risk_diff.length" class="hub-risk-box">
          <summary>{{ t('admin.strategy.hubImportRiskDiffTitle') }} ({{ report.risk_diff.length }})</summary>
          <table class="table" :aria-label="t('admin.strategy.hubImportRiskDiffTitle')">
            <thead>
              <tr>
                <th scope="col">{{ t('admin.strategy.hubImportRiskKey') }}</th>
                <th scope="col">{{ t('admin.strategy.hubImportRiskLocal') }}</th>
                <th scope="col">{{ t('admin.strategy.hubImportRiskPkg') }}</th>
                <th scope="col">{{ t('admin.strategy.hubImportRiskClamped') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in report.risk_diff" :key="row.key">
                <td class="mono">{{ row.key }}</td>
                <td class="mono num">{{ row.local_current ?? '—' }}</td>
                <td class="mono num">{{ row.package_advisory }}</td>
                <td class="mono num">
                  {{ row.clamped_value }}
                  <span v-if="row.exceeds_local_cap" class="badge badge-warn">
                    {{ t('admin.strategy.hubImportRiskCappedBadge') }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </details>

      </template>
    </div>

    <template #footer>
      <button type="button" class="btn btn-ghost btn-sm" @click="emit('close')">
        {{ t('common.close') }}
      </button>
      <button type="button" class="btn btn-primary btn-sm" :disabled="!canImport" @click="confirmImport">
        {{ t('admin.strategy.hubImportConfirmBtn') }}
      </button>
    </template>
  </BaseDialog>
</template>

<style scoped>
.hub-file-btn:has(.sr-only:disabled) { opacity: 0.55; cursor: not-allowed; }
.hub-modal-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  overflow-wrap: anywhere;
  gap: var(--ds-space-3);
}
.hub-modal-body summary { cursor:pointer; padding-block:var(--sp-1); font-size:var(--text-sm); }
.hub-modal-body details[open] > summary { margin-bottom:var(--sp-2); }
.hub-source:not([open]) summary { color:var(--ds-color-text-description); }
@media (max-width:760px) {
  .hub-check { min-height:40px; }
}
.hub-upload-row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
  align-items: center;
}
.hub-url-row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: var(--sp-2);
  align-items: center;
}
.hub-file-btn {
  cursor: pointer;
}
.hub-field {
  display: grid;
  gap: var(--sp-1);
}
.hub-label {
  font-size: var(--text-xs);
  color: var(--ds-color-text-description);
}
.hub-meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: var(--ds-space-2);
  padding: var(--ds-space-3);
  border-radius: var(--r-ctl);
  border: 1px solid var(--ds-color-border-subtle);
  background: var(--surface-2);
}
.hub-meta-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: var(--text-xs);
}
.hub-alert {
  padding: var(--sp-3) var(--ds-space-3);
  border-radius: var(--r-ctl);
  font-size: var(--text-xs);
  border: 1px solid var(--line-1);
}
.hub-alert.is-error {
  border-color: var(--down-line);
  background: var(--down-bg);
  color: var(--down);
}
.hub-alert.is-warn {
  border-color: var(--warn-line);
  background: var(--warn-bg);
  color: var(--warn);
}
.hub-alert.is-info {
  border-color: var(--accent-line, var(--line-1));
  background: var(--surface-2);
}
.hub-list {
  margin: var(--sp-1) 0 0;
  padding-left: var(--ds-space-4);
}
.hub-risk-box {
  overflow-x: auto;
}
.hub-options {
  display: grid;
  gap: var(--sp-2);
  padding-top: var(--sp-2);
  border-top: 1px solid var(--line-1);
}
.hub-check {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  font-size: var(--text-xs);
}
.hub-check-gap {
  margin-top: var(--sp-2);
}
</style>
