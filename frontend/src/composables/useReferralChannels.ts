/**
 * 交易所注册开户通道读取与模块级缓存（数据源为 GET /api/v1/referral-channels，取不到则静默隐藏）。
 */
import { ref, type Ref } from 'vue';
import { http } from '../api/http';
import { editionState } from '../config/edition';

export interface ReferralChannel {
  key: string;
  name: string;
  invite_url: string;
  /** Global official domain fallback URL returned by backend */
  global_url?: string;
  /** Rebate percentage badge returned by backend (e.g. '20%', '15%') */
  rebate?: string;
  /** Display referral code extracted by backend (empty if unavailable) */
  code: string;
}

export type MirrorRegion = 'cn' | 'global';

export function resolveChannelUrl(
  ch: ReferralChannel | null | undefined,
  mirror: MirrorRegion = 'cn',
): string {
  if (!ch) return '';
  if (mirror === 'global') {
    return (ch.global_url || ch.invite_url || '').trim();
  }
  return (ch.invite_url || ch.global_url || '').trim();
}

const channels: Ref<ReferralChannel[]> = ref([]);
const partnerChannels: Ref<ReferralChannel[]> = ref([]);
const loaded = ref(false);
let inflight: Promise<ReferralChannel[]> | null = null;

function matchesActiveVenue(c: ReferralChannel | null | undefined): boolean {
  if (!c) return false;
  const active = String(editionState.venue || 'okx').trim().toLowerCase();
  const key = String(c.key || '').trim().toLowerCase();
  const name = String(c.name || '').trim().toLowerCase();
  return key === active || name === active;
}

export function useReferralChannels() {
  async function load(): Promise<ReferralChannel[]> {
    if (loaded.value) return channels.value;
    if (inflight) return inflight;
    if (editionState.strict_promo_mode) {
      loaded.value = true;
      channels.value = [];
      partnerChannels.value = [];
      return channels.value;
    }
    inflight = http<{ channels?: ReferralChannel[]; partner_channels?: ReferralChannel[] }>('/api/v1/referral-channels')
      .then((res) => {
        if (editionState.strict_promo_mode) {
          channels.value = [];
          partnerChannels.value = [];
        } else {
          channels.value = (res?.channels || []).filter(
            (c) => !!(c?.invite_url || c?.global_url) && matchesActiveVenue(c),
          );
          partnerChannels.value =
            editionState.venue === 'okx'
              ? (res?.partner_channels || []).filter((c) => !!(c?.invite_url || c?.global_url))
              : [];
        }
        loaded.value = true;
        return channels.value;
      })
      .catch(() => {
        loaded.value = true;
        channels.value = [];
        partnerChannels.value = [];
        return channels.value;
      })
      .finally(() => {
        inflight = null;
      });
    return inflight;
  }

  return { channels, partnerChannels, loaded, load };
}
