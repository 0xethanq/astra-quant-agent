/**
 * 注册/返佣通道（2026-09）。
 *
 * ## 为什么要有这个 composable
 *
 * 这条 OKX 开户链接原先**硬编码在 `AboutModal.vue` 里**，与后端
 * `astra_backend/config.py` 的 `okx_invite_url` 是两份各说各话的字面量 —— 于是
 * "用环境变量把通道换成自己的"这个能力，**在用户唯一看得见的那一处完全失效**：
 * 后端改了，前端照旧显示旧链接。
 *
 * 现在后端 `GET /api/v1/referral-channels`（**公开只读、无需鉴权**）是唯一事实源，
 * 前端只负责渲染。取不到时**退化成"不显示这一块"**，绝不回落到写死的旧链接 ——
 * 那正是本次要消灭的东西。
 *
 * 系统已收敛为 **OKX 单交易所**，故这里只透出 OKX 通道；后端 payload 若仍夹带
 * 已下线交易所的旧条目，一律按白名单**静默过滤**而不是抛错 ——
 * 后端契约收敛期间前端必须容错。
 *
 * ⚠️ 与订单上的经纪商 `tag` 是两件事：`tag` 随每笔订单发出、负责把成交归属到
 * 经纪商（这才是返佣机制，与用户是否点过这里的链接无关）；本链接是给用户
 * **开户**用的入口（顺带可叠加节点返佣）。
 *
 * 模块级缓存：`AboutModal` 与 `FirstRunGuide` 会同时用到，避免重复请求。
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
